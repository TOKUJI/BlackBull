"""What may reach an app before its lifespan startup has completed: nothing.

A 200 from an app whose startup hook is still parked is worse than a refused
connection — the client cannot tell it apart from a healthy answer, so it
caches and acts on state the app has not finished building.  These tests pin
the ordering from outside the server: bytes on the wire, and the app's own
handler count.  How the ordering is implemented is deliberately not visible
here, so any mechanism that keeps a client from being served early passes.

The window's other half is the burst that outnumbers the cap: it waits in the
accept queue and is served in turn.  Those tests are at the end of the file,
under their own heading.

``tests/architecture/test_shutdown_observable.py`` is the same shape for the
other end of the lifecycle.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections import Counter
from contextlib import asynccontextmanager
from functools import partial
from http import HTTPMethod
from pathlib import Path

import pytest

from blackbull import BlackBull
from blackbull.env import get_settings, reset_settings_cache
from blackbull.server.server import Server

REQUEST = b'GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n'
BODY = b'ordered'

#: What a client may observe while startup is incomplete: the connection is
#: refused, or it is established and stays silent for the read deadline.
SILENT = ('refused', 'no-bytes')


def _app_with_startup(started: asyncio.Event, release: asyncio.Event,
                      calls: list, *, fail: bool = False):
    """A BlackBull app whose startup hook parks until *release* is set."""
    app = BlackBull()

    @app.on_startup
    async def _startup():
        started.set()
        await release.wait()
        if fail:
            raise RuntimeError('startup blew up')

    @app.route(path='/', methods=[HTTPMethod.GET])
    async def _index():
        calls.append(1)
        return BODY

    return app


def _tcp_connector(port: int):
    return partial(asyncio.open_connection, '127.0.0.1', port)


def _unix_connector(path: Path):
    return partial(asyncio.open_unix_connection, str(path))


async def _probe(connect, *, read_timeout: float = 0.5) -> tuple[str, bytes]:
    """One client's view: connect, send a GET, read inside the deadline."""
    try:
        reader, writer = await asyncio.wait_for(connect(), timeout=read_timeout)
    except asyncio.TimeoutError:
        return 'connect-timeout', b''
    except OSError as exc:
        return 'refused', f'{type(exc).__name__}: {exc}'.encode()
    try:
        writer.write(REQUEST)
        with contextlib.suppress(OSError):
            await writer.drain()
        try:
            return 'read', await asyncio.wait_for(reader.read(4096),
                                                  timeout=read_timeout)
        except asyncio.TimeoutError:
            return 'no-bytes', b''
        except OSError as exc:
            return f'read-failed({type(exc).__name__})', b''
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), timeout=2)


async def _await_served(connect, *, timeout: float = 5.0) -> bytes:
    """Retry until the app answers 200, rather than sleeping a fixed guess."""
    deadline = time.monotonic() + timeout
    while True:
        outcome, data = await _probe(connect, read_timeout=0.5)
        if b'HTTP/1.1 200' in data:
            return data
        if time.monotonic() >= deadline:
            raise AssertionError(
                f'no 200 within {timeout}s; last observation: {outcome}')
        await asyncio.sleep(0.05)


async def _await_path(path: Path, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f'{path} never appeared within {timeout}s')


@asynccontextmanager
async def _serving(server: Server):
    """``run()`` as a task, with the stop/settle/close sequence guaranteed.

    ``close_socket()`` runs only after the body has finished, so a body that
    observes the port as unreachable is evidence about what ``run()`` and
    ``stop()`` did: closing it here first would make that observation true
    however they behaved.
    """
    runner = asyncio.create_task(server.run())
    try:
        yield runner
    finally:
        await asyncio.wait_for(server.stop(drain_timeout=1.0), timeout=5)
        # Settle rather than await: a startup failure surfaces here, and the
        # test that expects it has already asserted on the exception.
        await asyncio.wait({runner}, timeout=5)
        server.close_socket()


def _listening_server(app, tmp_path: Path | None = None):
    """A bound server plus the connector that reaches it."""
    server = Server(app)
    if tmp_path is None:
        server.open_socket(0)
        return server, _tcp_connector(server.port)
    path = tmp_path / 'accept-ordering.sock'
    server.open_socket(unix_path=str(path))
    return server, _unix_connector(path)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize('transport', ['tcp', 'af_unix'])
async def test_a_request_before_startup_completes_is_not_served(
        transport, tmp_path):
    """The window before ``startup`` completes answers nothing.

    Also the positive control for the other three assertions in this file:
    once the release event fires, a *fresh* connection must be answered, so
    "serve nothing, ever" cannot pass this test.
    """
    started, release, calls = asyncio.Event(), asyncio.Event(), []
    app = _app_with_startup(started, release, calls)
    server, connect = _listening_server(
        app, tmp_path if transport == 'af_unix' else None)

    async with _serving(server):
        await asyncio.wait_for(started.wait(), timeout=5)

        window = await _probe(connect, read_timeout=0.5)
        assert window[0] in SILENT, (
            f'observation during the startup window: {window!r}')
        assert b'HTTP/1.1' not in window[1], (
            f'the startup window answered: {window[1][:64]!r}')

        # Wire silence is not enough: a handler that starts work and only
        # writes later is still a request processed before startup finished.
        assert calls == [], (
            f'{len(calls)} request(s) entered the app before startup completed')

        release.set()
        body = await _await_served(connect)
        assert BODY in body, body


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_lifespan_ignoring_asgi_callable_is_still_served(monkeypatch):
    """An app that never acks startup means "lifespan unsupported", not "wait".

    A raw ASGI callable returns from the lifespan scope without sending
    ``lifespan.startup.complete``; ``LifespanManager`` treats that as an app
    with no lifespan and serves it.  An implementation that waits for the ack
    itself, rather than for the manager, stops here forever.
    """
    monkeypatch.setenv('BB_FORCE_ASGI_SCOPE', '1')
    reset_settings_cache()

    async def raw_app(scope, receive, send):
        if scope['type'] != 'http':
            return
        await send({'type': 'http.response.start', 'status': 200,
                    'headers': [(b'content-length', str(len(BODY)).encode())]})
        await send({'type': 'http.response.body', 'body': BODY})

    server = Server(raw_app)
    server.open_socket(0)

    async with _serving(server):
        body = await _await_served(_tcp_connector(server.port))
        assert BODY in body, body


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_failed_startup_serves_no_request():
    """Startup that raises must serve zero requests, during and after."""
    started, release, calls = asyncio.Event(), asyncio.Event(), []
    app = _app_with_startup(started, release, calls, fail=True)
    server, connect = _listening_server(app)

    async with _serving(server) as runner:
        await asyncio.wait_for(started.wait(), timeout=5)
        window = await _probe(connect, read_timeout=0.5)
        release.set()
        with pytest.raises(RuntimeError, match='startup blew up'):
            await asyncio.wait_for(runner, timeout=5)

        # ``run()`` has returned and nothing here has closed the listener, so
        # the socket being gone is what ``run()`` did on its way out.  The
        # window may be either observation; after the failure it must refuse.
        after = await _probe(connect, read_timeout=0.5)

    assert window[0] in SILENT, f'during failed startup: {window!r}'
    assert after[0] == 'refused', f'after failed startup: {after!r}'
    assert b'HTTP/1.1' not in window[1] + after[1]
    assert calls == [], f'{len(calls)} request(s) served by a failed app'


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_stop_during_startup_ends_run_without_error():
    """``stop()`` arriving before startup completes must wind down cleanly."""
    started, release, calls = asyncio.Event(), asyncio.Event(), []
    app = _app_with_startup(started, release, calls)
    server, connect = _listening_server(app)

    async with _serving(server) as runner:
        await asyncio.wait_for(started.wait(), timeout=5)
        stopper = asyncio.create_task(server.stop(drain_timeout=1.0))
        release.set()
        await asyncio.wait_for(runner, timeout=5)
        await asyncio.wait_for(stopper, timeout=5)

        after = await _probe(connect, read_timeout=0.5)

    assert after[0] == 'refused', f'still reachable after run(): {after!r}'


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_run_does_not_return_before_on_shutdown_completes(tmp_path):
    """The other end of the ordering: ``run()`` outlives its shutdown hook."""
    release = asyncio.Event()
    sentinel = tmp_path / 'shutdown-entered'

    app = BlackBull()

    @app.on_shutdown
    async def _stop():
        sentinel.write_text('entered')
        await release.wait()

    @app.route(path='/', methods=[HTTPMethod.GET])
    async def _index():
        return BODY

    server, connect = _listening_server(app)

    async with _serving(server) as runner:
        await _await_served(connect)
        stopper = asyncio.create_task(server.stop(drain_timeout=1.0))
        await _await_path(sentinel)
        # ``asyncio.wait``, not ``wait_for``: an expired ``wait_for`` would
        # cancel the runner whose completion is the thing being asserted.
        await asyncio.wait({runner}, timeout=0.3)
        assert not runner.done(), (
            'run() returned while on_shutdown was still parked')

        release.set()
        await asyncio.wait_for(runner, timeout=5)
        await asyncio.wait_for(stopper, timeout=5)

        after = await _probe(connect, read_timeout=0.5)

    assert sentinel.exists(), 'on_shutdown never ran'
    assert after[0] == 'refused', f'still reachable after run(): {after!r}'


# --- the cap: a burst past it waits in the accept queue --------------------
#
# These tests hold every handler slot open, which is what makes "how many were
# accepted" a property of the cap rather than of how fast accepting runs: no
# slot can free up, so no later connection can be taken.

#: Unambiguously past a cap of 2, small enough to keep the suite's socket
#: churn modest.
WINDOW_BURST = 32

#: Completed requests in the served-close test.
SERVED_BURST = 20

#: Clients on the raw port, which shares the cap.
RAW_BURST = 8

#: Descriptors a burst may add beyond the clients' own ends.
FD_SLACK = 4

#: Long enough for an accept that should not happen to have happened.
QUIET = 0.3

PROC_FD = Path('/proc/self/fd')


def _held_handler_app(started, release, slots_filled, handlers, calls,
                      *, free_calls: int = 0, raw: bool = False):
    """Startup parks until *release*; the handler parks until *handlers*.

    Holding the handlers is what makes the served count a property of the cap
    rather than of timing: with no slot free, no later connection can be
    admitted however long the sweep takes.  ``slots_filled`` fires once two
    handlers are parked, which is that saturated state.  *free_calls* handler
    calls answer immediately instead — how a test establishes that the server
    is serving without spending a slot on the question.  *raw* adds a
    port-bound protocol, which shares the cap.
    """
    app = BlackBull()
    parked = 0

    @app.on_startup
    async def _startup():
        started.set()
        await release.wait()

    @app.route(path='/', methods=[HTTPMethod.GET])
    async def _index():
        nonlocal parked
        calls.append(1)
        if len(calls) <= free_calls:
            return BODY
        parked += 1
        if parked == 2:
            slots_filled.set()
        await handlers.wait()
        parked -= 1
        return BODY

    if raw:
        @app.raw_handler('sink', port=0)
        async def _sink(reader, writer, ctx):
            calls.append('raw')
            while await reader.read(4096):
                pass

    return app


def _capped_server(app) -> Server:
    server = Server(app, max_connections=2)
    server.open_socket(0)
    return server


async def _open_client(connect):
    """One client, connected with its request already written."""
    reader, writer = await connect()
    writer.write(REQUEST)
    with contextlib.suppress(OSError):
        await writer.drain()
    return reader, writer


async def _open_burst(connect, n: int) -> list:
    return await asyncio.gather(*(_open_client(connect) for _ in range(n)))


async def _open_parked(connect, n: int):
    """*n* clients, each parked in ``read()`` as soon as it has written.

    The order a refusal is decided in is not the order the test connects in,
    so a client whose read has not started yet is a different observation
    from one already waiting — these are the waiting kind.
    """
    async def one():
        reader, writer = await _open_client(connect)
        return (reader, writer), asyncio.create_task(_read_response_head(reader))

    pairs = await asyncio.gather(*(one() for _ in range(n)))
    return [pair[0] for pair in pairs], [pair[1] for pair in pairs]


async def _close_burst(clients) -> None:
    for _reader, writer in clients:
        writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), timeout=2)


async def _read_response_head(reader, *, timeout: float = 15.0) -> str:
    try:
        head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), timeout=timeout)
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as exc:
        return type(exc).__name__
    return '200' if head.startswith(b'HTTP/1.1 200 ') else f'other:{head[:24]!r}'


def _fd_count() -> int:
    return len(os.listdir(PROC_FD))


async def _await_stable_fd_count(*, stable_for: float = 0.2,
                                 timeout: float = 10.0) -> int:
    """The descriptor count once it has stopped moving.

    A refusal's linger keeps the server's half alive for its whole window, so
    a count taken while one is still expiring is not the idle state the
    residency below is measured from.
    """
    deadline = time.monotonic() + timeout
    last, since = _fd_count(), time.monotonic()
    while time.monotonic() < deadline:
        await asyncio.sleep(0.02)
        count = _fd_count()
        if count != last:
            last, since = count, time.monotonic()
        elif time.monotonic() - since >= stable_for:
            break
    return last


async def _read_to_eof(reader, *, timeout: float = 15.0):
    """Everything the server sent, read to EOF, plus the count at that EOF."""
    try:
        data = await asyncio.wait_for(reader.read(), timeout=timeout)
    except ConnectionResetError:
        return 'reset', b'', _fd_count()
    except asyncio.TimeoutError:
        return 'timeout', b'', _fd_count()
    return 'eof', data, _fd_count()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.skipif(not PROC_FD.is_dir(),
                    reason='observes the descriptor count through /proc')
@pytest.mark.parametrize('when', ['startup', 'serving'])
async def test_a_burst_past_the_cap_waits_unaccepted_and_is_served_in_turn(when):
    """Parked through the startup window or sent to a serving server alike, the
    excess is neither answered nor accepted while the cap is full."""
    free_calls = 1 if when == 'serving' else 0
    started, release = asyncio.Event(), asyncio.Event()
    slots_filled, handlers, calls = asyncio.Event(), asyncio.Event(), []
    app = _held_handler_app(started, release, slots_filled, handlers, calls,
                            free_calls=free_calls)
    server = _capped_server(app)
    connect = _tcp_connector(server.port)
    clients = []
    try:
        async with _serving(server):
            await asyncio.wait_for(started.wait(), timeout=5)
            if when == 'serving':
                release.set()
                await _await_served(connect)
            idle_fds = await _await_stable_fd_count()

            clients, reads = await _open_parked(connect, WINDOW_BURST)
            if when == 'startup':
                assert calls == [], (
                    f'{len(calls)} request(s) entered the app during the window')
                release.set()
            await asyncio.wait_for(slots_filled.wait(), timeout=15)
            await asyncio.sleep(QUIET)
            waiting_fds = _fd_count()
            assert (len(calls), server.held_connections) == (free_calls + 2, 2)
            assert not any(read.done() for read in reads), 'answered past the cap'

            handlers.set()
            observed = await asyncio.gather(*reads)
    finally:
        await _close_burst(clients)

    assert observed == ['200'] * WINDOW_BURST, Counter(observed)
    # The clients' own ends, plus the server's two accepted ones.
    assert waiting_fds <= idle_fds + WINDOW_BURST + 2 + FD_SLACK, (
        f'{waiting_fds} descriptors against idle {idle_fds}: the server took '
        f'connections past the cap')


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.skipif(not PROC_FD.is_dir(),
                    reason='observes the descriptor count through /proc')
async def test_a_completed_request_is_closed_without_a_linger():
    """A request that was read and answered has nothing left to protect.

    The client reads its 200 and then EOF, and the server's descriptor is
    already back when that EOF arrives: a linger would have sent the same FIN
    first and kept the descriptor for its window afterwards, so the count at
    the moment of EOF is what tells the two apart.
    """
    app = BlackBull()

    @app.route(path='/', methods=[HTTPMethod.GET])
    async def _index():
        return BODY

    server = Server(app)
    server.open_socket(0)
    connect = _tcp_connector(server.port)

    clients: list = []
    seen: list = []
    try:
        async with _serving(server):
            idle_fds = await _await_stable_fd_count()
            pairs = await asyncio.gather(*(connect()
                                           for _ in range(SERVED_BURST)))
            clients.extend(pairs)
            for _, writer in pairs:
                writer.write(REQUEST)
                with contextlib.suppress(OSError):
                    await writer.drain()
            seen = await asyncio.gather(*(
                _read_to_eof(reader) for reader, _ in pairs))
    finally:
        await _close_burst(clients)

    assert [kind for kind, _, _ in seen] == ['eof'] * SERVED_BURST, seen
    assert all(data.startswith(b'HTTP/1.1 200 ') for _, data, _ in seen), seen
    held = max(count for _, _, count in seen)
    assert held <= idle_fds + SERVED_BURST + FD_SLACK, (
        f'{held} descriptors against idle {idle_fds}: the server still held '
        f'its half of a completed request')


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_raw_binding_past_the_cap_waits_like_http():
    started, release = asyncio.Event(), asyncio.Event()
    slots_filled, handlers, calls = asyncio.Event(), asyncio.Event(), []
    app = _held_handler_app(started, release, slots_filled, handlers, calls,
                            raw=True)
    server = _capped_server(app)
    connect = _tcp_connector(server.port)
    raw_connect = _tcp_connector(server.protocol_ports['sink'])

    clients: list = []
    try:
        async with _serving(server):
            await asyncio.wait_for(started.wait(), timeout=5)
            release.set()
            clients.extend(await _open_burst(connect, 2))
            await asyncio.wait_for(slots_filled.wait(), timeout=15)

            clients.extend(await asyncio.gather(*(raw_connect()
                                                  for _ in range(RAW_BURST))))
            await asyncio.sleep(QUIET)
            assert 'raw' not in calls and server.held_connections == 2

            handlers.set()
            async with asyncio.timeout(5):
                while 'raw' not in calls:
                    await asyncio.sleep(0.01)
    finally:
        await _close_burst(clients)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_run_cancelled_while_serving_still_returns_normally():
    app = BlackBull()

    @app.route(path='/', methods=[HTTPMethod.GET])
    async def index():
        return BODY.decode()

    server = Server(app)
    server.open_socket(0)
    runner = asyncio.create_task(server.run())
    try:
        # Serving first, so "absorbed" cannot mean "never started".
        assert BODY in await _await_served(_tcp_connector(server.port))
        runner.cancel()
        await asyncio.wait({runner}, timeout=10)
        assert runner.done(), 'run() never returned after the cancel'
        assert not runner.cancelled(), (
            'run() propagated a cancellation it contracts to absorb')
        assert runner.exception() is None, repr(runner.exception())
    finally:
        if not runner.done():
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
        server.close_socket()


WINDOW_CLIENTS = 40
# Must outlast the park: a shorter patience reads a delayed client as refused.
WINDOW_PATIENCE = 5.0
STARTUP_PARK_SECONDS = 0.4


async def _window_client(connect, patience: float = WINDOW_PATIENCE) -> str:
    try:
        reader, writer = await asyncio.wait_for(connect(), patience)
    except (OSError, asyncio.TimeoutError) as exc:
        return f'connect:{type(exc).__name__}'
    try:
        writer.write(REQUEST)
        await asyncio.wait_for(writer.drain(), patience)
    except (OSError, asyncio.TimeoutError) as exc:
        return f'send:{type(exc).__name__}'
    try:
        line = await asyncio.wait_for(reader.readline(), patience)
    except (OSError, asyncio.TimeoutError) as exc:
        return f'read:{type(exc).__name__}'
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), timeout=2)
    return 'served' if line.startswith(b'HTTP/1.1 200') else f'other:{line[:24]!r}'


async def _burst_during_parked_startup(server, connect, release, started, *,
                                      n: int = WINDOW_CLIENTS,
                                      stop_inside: bool = False) -> Counter:
    async with _serving(server):
        await asyncio.wait_for(started.wait(), timeout=5)
        clients = [asyncio.ensure_future(_window_client(connect))
                   for _ in range(n)]
        await asyncio.sleep(STARTUP_PARK_SECONDS)
        stopper = (asyncio.create_task(server.stop(drain_timeout=1.0))
                   if stop_inside else None)
        release.set()
        results = await asyncio.gather(*clients)
        if stopper is not None:
            await asyncio.wait_for(stopper, timeout=10)
    return Counter(results)


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_beyond_the_backlog_af_unix_refuses_and_tcp_serves_late(
        tmp_path, monkeypatch):
    """Pins docs/deployment/unix-and-fd.md §What a client beyond the backlog observes."""
    monkeypatch.setenv('BB_SOCKET_BACKLOG', '8')
    reset_settings_cache()
    try:
        assert get_settings().socket_backlog == 8

        started, release, calls = asyncio.Event(), asyncio.Event(), []
        app = _app_with_startup(started, release, calls)
        server, connect = _listening_server(app, tmp_path)
        unix = await _burst_during_parked_startup(server, connect, release, started)

        started, release, calls = asyncio.Event(), asyncio.Event(), []
        app = _app_with_startup(started, release, calls)
        server, connect = _listening_server(app)
        tcp = await _burst_during_parked_startup(server, connect, release, started)
    finally:
        reset_settings_cache()

    assert sum(tcp.values()) == sum(unix.values()) == WINDOW_CLIENTS
    assert tcp['served'] == WINDOW_CLIENTS, (
        f'TCP no longer absorbs the window in the kernel: {dict(tcp)}')
    assert unix['served'] < WINDOW_CLIENTS, (
        f'AF_UNIX absorbed the whole burst; the documented split is gone: '
        f'{dict(unix)}')
    assert 0 < unix['served'] <= 8 + 1, (
        f'AF_UNIX served a count the backlog does not explain: {dict(unix)}')
    refused = sum(count for outcome, count in unix.items()
                  if outcome.startswith(('connect:', 'send:', 'read:')))
    assert unix['served'] + refused == WINDOW_CLIENTS, (
        f'an AF_UNIX client neither served nor refused: {dict(unix)}')


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_stop_during_the_startup_window_refuses_both_families_alike(
        tmp_path, monkeypatch):
    monkeypatch.setenv('BB_SOCKET_BACKLOG', '1024')
    reset_settings_cache()
    try:
        started, release, calls = asyncio.Event(), asyncio.Event(), []
        app = _app_with_startup(started, release, calls)
        server, connect = _listening_server(app, tmp_path)
        unix = await _burst_during_parked_startup(server, connect, release, started,
                                   stop_inside=True)

        started, release, calls = asyncio.Event(), asyncio.Event(), []
        app = _app_with_startup(started, release, calls)
        server, connect = _listening_server(app)
        tcp = await _burst_during_parked_startup(server, connect, release, started,
                                  stop_inside=True)
    finally:
        reset_settings_cache()

    assert unix['served'] == 0 and tcp['served'] == 0, (
        f'a client was served after stop(): unix={dict(unix)} tcp={dict(tcp)}')
    assert sum(unix.values()) == sum(tcp.values()) == WINDOW_CLIENTS
