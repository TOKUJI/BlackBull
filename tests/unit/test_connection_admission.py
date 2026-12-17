"""Connection admission holds each accepted descriptor until release.

The count starts at ``accept()`` and ends when the descriptor is closed,
whichever of a failed connect or ``connection_lost`` says so first.
"""
from __future__ import annotations

import asyncio
import errno
import logging
import os
import socket
import ssl
import sys

import pytest

from blackbull.server import server as server_mod
from blackbull.server.server import _ConnectionAdmission


class _Quiet(asyncio.Protocol):
    admission = None
    made = 0
    lost = 0

    async def serve(self):
        pass

    def connection_made(self, transport):
        type(self).made += 1

    def connection_lost(self, exc):
        type(self).lost += 1
        if self.admission is not None:
            self.admission.release(self)


@pytest.fixture
def listener():
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('127.0.0.1', 0))
    sock.listen()
    yield sock
    sock.close()


def _closing(admission: _ConnectionAdmission) -> _Quiet:
    """A descriptor whose service has ended and whose close is still pending."""
    protocol = admission.hold(_Quiet())
    assert admission.admit(protocol)
    admission.finish(protocol)
    return protocol


def _recording(protocols: list):
    """A protocol factory that keeps every protocol it makes."""
    def factory():
        protocol = _Quiet()
        protocols.append(protocol)
        return protocol
    return factory


async def _settle(admission: _ConnectionAdmission) -> None:
    for _ in range(50):
        if not admission._connecting:
            return
        await asyncio.sleep(0.01)


def test_an_admission_releases_once():
    admission = _ConnectionAdmission()
    protocol = admission.hold(_Quiet())
    assert admission.held == 1
    admission.release(protocol)
    admission.release(protocol)
    assert admission.held == 0


@pytest.mark.asyncio
async def test_connection_loss_and_service_end_release_once(listener):
    admission = _ConnectionAdmission()
    protocols = []
    admission.arm([((_recording(protocols), None), listener)], 1, 16)
    protocol = admission.hold(_Quiet())
    try:
        assert admission.admit(protocol)
        assert admission.admit(protocol)
        assert admission.active == 1
        admission.release(protocol)
        assert (admission.active, admission.held) == (1, 0)
        with socket.create_connection(listener.getsockname(), timeout=2):
            await asyncio.sleep(0.05)
            assert not protocols
            admission.finish(protocol)
            admission.finish(protocol)
            async with asyncio.timeout(2):
                while not protocols:
                    await asyncio.sleep(0.01)
        async with asyncio.timeout(2):
            while admission.held:
                await asyncio.sleep(0.01)
        admission.release(protocol)
        assert not admission.admit(protocol)
        assert (admission.active, admission.held) == (0, 0)
    finally:
        admission.close()


def test_a_failed_preparation_cannot_be_admitted_or_watched():
    admission = _ConnectionAdmission()
    protocol = admission.hold(_Quiet())
    admission.release(protocol)
    assert not admission.admit(protocol)
    admission.finish(protocol)
    admission.watch_close(protocol)
    assert (admission.active, admission.held) == (0, 0)


@pytest.mark.asyncio
async def test_stalled_closure_is_aborted_without_releasing_early():
    admission = _ConnectionAdmission()
    admission.arm([], 1, 16, closing_timeout=0.01)
    protocol = admission.hold(_Quiet())
    aborted = asyncio.Event()

    class Transport:
        def abort(self):
            aborted.set()

    protocol.transport = Transport()
    try:
        assert admission.admit(protocol)
        admission.finish(protocol)
        admission.watch_close(protocol)
        assert (admission.active, admission.held) == (0, 1)
        await asyncio.wait_for(aborted.wait(), 1)
        assert admission.held == 1
        admission.release(protocol)
        assert admission.held == 0
    finally:
        admission.release(protocol)
        admission.close()


@pytest.mark.asyncio
async def test_service_finishing_during_stop_does_not_restart_close_watch():
    admission = _ConnectionAdmission()
    admission.arm([], 1, 16, closing_timeout=0.01)
    protocol = admission.hold(_Quiet())
    aborted = asyncio.Event()

    class Transport:
        def abort(self):
            aborted.set()

    protocol.transport = Transport()
    try:
        assert admission.admit(protocol)
        admission.close()
        admission.finish(protocol)
        admission.watch_close(protocol)
        await asyncio.sleep(0.03)
        assert not aborted.is_set()
        admission.abort()
        assert aborted.is_set()
    finally:
        admission.release(protocol)
        admission.close()


@pytest.mark.asyncio
async def test_the_service_pause_logs_one_max_connections_cap_hit(caplog):
    admission = _ConnectionAdmission()
    admission.arm([], 1, 16)

    with caplog.at_level(logging.WARNING, logger='blackbull.caps'):
        first = admission.hold(_Quiet())
        admission.release(first)
        admission.release(admission.hold(_Quiet()))

    records = [record for record in caplog.records
               if record.name == 'blackbull.caps'
               and getattr(record, 'cap', None) == 'max_connections']
    admission.close()
    assert len(records) == 1, [record.getMessage() for record in records]
    assert (records[0].limit, records[0].requested) == (1, 2)


@pytest.mark.asyncio
async def test_the_admission_pause_logs_one_held_connections_cap_hit(caplog):
    admission = _ConnectionAdmission()
    admission.arm([], 1, 16)
    limit = admission.held_limit
    closing = [_closing(admission) for _ in range(limit - 1)]

    with caplog.at_level(logging.WARNING, logger='blackbull.caps'):
        first = admission.hold(_Quiet())
        admission.release(first)
        admission.release(admission.hold(_Quiet()))

    records = [record for record in caplog.records
               if record.name == 'blackbull.caps'
               and getattr(record, 'cap', None) == 'max_held_connections']
    admission.close()
    for protocol in closing:
        admission.release(protocol)
    assert len(records) == 1, [record.getMessage() for record in records]
    # The arrival that exceeded, as at every other cap site.
    assert (records[0].limit, records[0].requested) == (limit, limit + 1)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_accepting_pauses_at_the_service_cap_and_resumes_when_service_ends(listener):
    """Preparation counts against the service cap; a closing descriptor does not."""
    protocols = []
    admission = _ConnectionAdmission()
    accepting = admission.arm([((_recording(protocols), None), listener)], 2, 16)
    port = listener.getsockname()[1]
    clients = []

    async def arrive(expected_held: int, message: str) -> None:
        clients.append(socket.create_connection(('127.0.0.1', port)))
        await asyncio.sleep(0.2)
        assert admission.held == expected_held, message

    try:
        await arrive(1, 'the first arrival')
        await arrive(2, 'the second arrival')
        await arrive(2, 'accepted past the service cap')
        first, second = protocols
        assert admission.admit(first)
        await asyncio.sleep(0.2)
        assert admission.held == 2, 'admission moved a slot but freed one'

        admission.release(second)
        await asyncio.sleep(0.2)
        assert admission.held == 2, 'a failed preparation did not free its slot'

        admission.finish(first)
        await arrive(3, 'did not resume while the finished one still closes')
        await arrive(3, 'the closing descriptor took a service slot')
    finally:
        for client in clients:
            client.close()
        admission.close()
        for entry in accepting:
            entry.close()
        await _settle(admission)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_accepting_pauses_at_the_held_limit_and_resumes_below_it(listener):
    admission = _ConnectionAdmission()
    limit = 2 + server_mod._CLOSING_RESERVE
    held = [_closing(admission) for _ in range(limit - 1)]
    accepting = admission.arm([((_Quiet, None), listener)], 2, 16)
    port = listener.getsockname()[1]
    clients = []
    try:
        clients.append(socket.create_connection(('127.0.0.1', port)))
        await asyncio.sleep(0.2)
        assert admission.held == limit, 'the arrival up to the limit'
        assert admission._paused

        clients.append(socket.create_connection(('127.0.0.1', port)))
        await asyncio.sleep(0.2)
        assert admission.held == limit, 'accepted while paused'

        admission.release(held.pop())
        await asyncio.sleep(0.2)
        assert admission.held == limit, 'did not resume below the limit'
    finally:
        for client in clients:
            client.close()
        admission.close()
        for entry in accepting:
            entry.close()
        for protocol in held:
            admission.release(protocol)
        await _settle(admission)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_service_ending_does_not_restart_acceptance(listener):
    protocols = []
    admission = _ConnectionAdmission()
    accepting = admission.arm([((_recording(protocols), None), listener)], 1, 16)
    port = listener.getsockname()[1]
    clients = [socket.create_connection(('127.0.0.1', port))]
    try:
        await asyncio.sleep(0.2)
        (first,) = protocols
        assert admission.admit(first)
        admission.close()
        clients.append(socket.create_connection(('127.0.0.1', port)))
        admission.finish(first)
        await asyncio.sleep(0.2)
        assert admission.held == 1, 'accepted after close'
    finally:
        for client in clients:
            client.close()
        for entry in accepting:
            entry.close()
        await _settle(admission)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_cleartext_connect_cancelled_after_connection_made_releases_once(
        listener):
    admission = _ConnectionAdmission()
    _Quiet.made = _Quiet.lost = 0
    client = socket.create_connection(listener.getsockname())
    conn, _ = listener.accept()
    try:
        admission.connect(conn, _Quiet, None)
        [task] = admission._connecting
        await asyncio.sleep(0)
        task.cancel()
        await _settle(admission)
        await asyncio.sleep(0.05)
        assert admission.held == 0
        assert conn.fileno() == -1
        # Cancellation propagates: stop() and callers can tell it from success.
        assert task.cancelled()
        assert not admission._connecting
    finally:
        client.close()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_failed_tls_handshake_releases_without_connection_lost(
        listener, monkeypatch):
    admission = _ConnectionAdmission()
    admission._handshake_timeout = 0.2
    _Quiet.made = _Quiet.lost = 0
    client = socket.create_connection(listener.getsockname())
    conn, _ = listener.accept()
    try:
        admission.connect(conn, _Quiet, ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER))
        assert admission.held == 1
        await asyncio.sleep(0.5)
        await _settle(admission)
        assert admission.held == 0
        assert (_Quiet.made, _Quiet.lost) == (0, 0)
        assert conn.fileno() == -1
        assert not admission._connecting, 'a finished connect is still tracked'
    finally:
        client.close()


class _FlakySocket:
    """A listening socket whose ``accept()`` fails as told, then works."""

    def __init__(self, real: socket.socket, failures: list):
        self._real = real
        self._failures = failures
        self.family = real.family

    def fileno(self):
        return self._real.fileno()

    def accept(self):
        if self._failures:
            raise self._failures.pop(0)
        return self._real.accept()

    def listen(self, backlog):
        self._real.listen(backlog)

    def setblocking(self, flag):
        self._real.setblocking(flag)

    def getsockname(self):
        return self._real.getsockname()

    def close(self):
        self._real.close()


async def _accept_through(listener, failures, monkeypatch):
    """Arm on a socket that fails *failures* first; return what the loop's
    exception handler saw and whether the client was accepted."""
    monkeypatch.setattr(server_mod, '_ACCEPT_RETRY_DELAY', 0.2)
    loop = asyncio.get_running_loop()
    seen = []
    loop.set_exception_handler(lambda _loop, context: seen.append(context))
    admission = _ConnectionAdmission()
    accepting = admission.arm([((_Quiet, None), _FlakySocket(listener, failures))],
                         64, 16)
    client = socket.create_connection(listener.getsockname())
    try:
        for _ in range(100):
            if admission.held:
                break
            await asyncio.sleep(0.01)
        return seen, admission.held
    finally:
        client.close()
        admission.close()
        for entry in accepting:
            entry.close()
        await _settle(admission)
        loop.set_exception_handler(None)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_accept_out_of_descriptors_is_reported_and_retried(
        listener, monkeypatch):
    seen, held = await _accept_through(
        listener, [OSError(errno.EMFILE, 'Too many open files')], monkeypatch)

    assert [c['message'] for c in seen] == [
        'socket.accept() out of system resource']
    assert seen[0]['exception'].errno == errno.EMFILE
    assert held == 1, 'accepting never resumed after the retry delay'


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_an_aborted_accept_moves_on_to_the_next(listener, monkeypatch):
    seen, held = await _accept_through(
        listener, [ConnectionAbortedError()], monkeypatch)

    assert seen == []
    assert held == 1


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_an_unexpected_accept_error_reaches_the_loop(listener, monkeypatch):
    seen, _held = await _accept_through(
        listener, [OSError(errno.EPERM, 'not permitted')], monkeypatch)

    assert [c.get('exception').errno for c in seen] == [errno.EPERM], seen


# ---------------------------------------------------------------------------
# Readers: none left behind, on either loop
# ---------------------------------------------------------------------------

def _listeners(n: int) -> list[socket.socket]:
    socks = []
    for _ in range(n):
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        socks.append(sock)
    return socks


def _registered(loop, fds) -> list[bool]:
    """Whether each descriptor still has a reader, as ``remove_reader``
    reports it — on the default loop; uvloop's returns ``None``."""
    return [loop.remove_reader(fd) for fd in fds]


@pytest.mark.timeout(30)
@pytest.mark.parametrize('how', ['admission_close', 'listener_close'])
def test_closing_removes_every_reader(how):
    async def main():
        running = asyncio.get_running_loop()
        socks = _listeners(3)
        fds = [sock.fileno() for sock in socks]
        admission = _ConnectionAdmission()
        accepting = admission.arm([((_Quiet, None), sock) for sock in socks], 64, 16)
        try:
            if how == 'admission_close':
                admission.close()
            else:
                for entry in accepting:
                    entry.close()
            assert _registered(running, fds) == [False] * 3
        finally:
            admission.close()
            for sock in socks:
                sock.close()
    asyncio.run(main())


@pytest.mark.timeout(30)
def test_a_failed_arm_leaves_no_reader():
    async def main():
        running = asyncio.get_running_loop()
        socks = _listeners(3)
        fds = [sock.fileno() for sock in socks]
        real_add_reader = running.add_reader
        calls = []

        def _refuse_second(fd, *args):
            calls.append(fd)
            if len(calls) == 2:
                raise OSError('no reader for you')
            return real_add_reader(fd, *args)

        running.add_reader = _refuse_second
        admission = _ConnectionAdmission()
        try:
            with pytest.raises(OSError, match='no reader for you'):
                admission.arm([((_Quiet, None), s) for s in socks], 64, 16)
            assert len(calls) == 2
            assert _registered(running, fds) == [False] * 3
        finally:
            del running.add_reader
            for sock in socks:
                sock.close()
    asyncio.run(main())


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('cap', ['service', 'held'])
async def test_one_accept_tick_stops_at_the_limit(listener, cap):
    """Connections already queued when a tick crosses a limit stay queued."""
    port = listener.getsockname()[1]
    clients = [socket.create_connection(('127.0.0.1', port)) for _ in range(5)]
    admission = _ConnectionAdmission()
    service = 3 if cap == 'service' else 5
    held = [] if cap == 'service' else [
        _closing(admission) for _ in range(server_mod._CLOSING_RESERVE + 2)]
    accepting = []
    try:
        accepting = admission.arm([((_Quiet, None), listener)], service, 16)
        await asyncio.sleep(0.2)
        assert admission.held == len(held) + 3
    finally:
        for client in clients:
            client.close()
        admission.close()
        for entry in accepting:
            entry.close()
        for protocol in held:
            admission.release(protocol)
        await _settle(admission)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_one_accept_tick_drains_a_full_backlog(listener):
    """A burst that fills the accept queue is taken in one readable wakeup."""
    backlog = 64
    port = listener.getsockname()[1]
    clients = [socket.create_connection(('127.0.0.1', port)) for _ in range(backlog)]
    admission = _ConnectionAdmission()
    accepting = []
    try:
        accepting = admission.arm([((_Quiet, None), listener)], 0, backlog)
        # The reader runs once per loop iteration; two yields cover exactly one.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert admission.held == backlog
    finally:
        for client in clients:
            client.close()
        admission.close()
        for entry in accepting:
            entry.close()
        await _settle(admission)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_connect_that_fails_before_a_transport_closes_the_socket(
        listener, monkeypatch):
    async def refuse(*_args, **_kwargs):
        raise ValueError('no transport')

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, 'connect_accepted_socket', refuse)
    admission = _ConnectionAdmission()
    client = socket.create_connection(listener.getsockname())
    conn, _ = listener.accept()
    try:
        admission.connect(conn, _Quiet, None)
        await _settle(admission)
        assert conn.fileno() == -1
        assert admission.held == 0
    finally:
        client.close()


# ---------------------------------------------------------------------------
# A back-off after EMFILE and a pause, on two listeners
# ---------------------------------------------------------------------------

class _Idle(asyncio.Protocol):
    """Holds its admission for the connection's life, like a served client."""

    admission = None

    async def serve(self):
        pass


@pytest.fixture
def two_listeners():
    socks = []
    for _ in range(2):
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        socks.append(sock)
    yield socks
    for sock in socks:
        sock.close()


async def _backed_off_then_paused(two_listeners, monkeypatch):
    """Listener A backs off after EMFILE with its client still queued; then
    listener B's accept brings the count to the limit and pauses acceptance."""
    monkeypatch.setattr(server_mod, '_ACCEPT_RETRY_DELAY', 0.5)
    real_a, real_b = two_listeners
    admission = _ConnectionAdmission()
    limit = 2 + server_mod._CLOSING_RESERVE
    held = [_closing(admission) for _ in range(limit - 1)]
    flaky = _FlakySocket(real_a, [OSError(errno.EMFILE, 'Too many open files')])
    asyncio.get_running_loop().set_exception_handler(lambda *_: None)
    accepting = admission.arm([((_Idle, None), flaky), ((_Idle, None), real_b)], 2, 16)
    clients = [socket.create_connection(real_a.getsockname())]
    await asyncio.sleep(0.05)
    assert admission.held == limit - 1, 'A accepted through EMFILE'
    clients.append(socket.create_connection(real_b.getsockname()))
    await asyncio.sleep(0.05)
    assert admission.held == limit and admission._paused
    return admission, accepting, held, clients


async def _teardown(admission, accepting, clients):
    for client in clients:
        client.close()
    admission.close()
    for entry in accepting:
        entry.close()
    await _settle(admission)
    asyncio.get_running_loop().set_exception_handler(None)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_retry_after_emfile_does_not_read_while_paused(
        two_listeners, monkeypatch):
    admission, accepting, _held, clients = await _backed_off_then_paused(
        two_listeners, monkeypatch)
    try:
        await asyncio.sleep(0.8)          # past A's retry, still paused
        assert admission.held == admission._limit, (
            "A's retry accepted past the limit")
    finally:
        await _teardown(admission, accepting, clients)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_resume_during_the_back_off_waits_for_the_retry(
        two_listeners, monkeypatch):
    admission, accepting, held, clients = await _backed_off_then_paused(
        two_listeners, monkeypatch)
    try:
        admission.release(held.pop())              # resume, inside A's back-off
        await asyncio.sleep(0.1)
        assert admission.held == admission._limit - 1, (
            "A read again before its back-off ended")
        await asyncio.sleep(0.8)
        assert admission.held == admission._limit, 'A never retried'
    finally:
        await _teardown(admission, accepting, clients)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_protocol_factory_that_raises_releases_its_admission(listener):
    def broken():
        raise RuntimeError('factory failed')

    admission = _ConnectionAdmission()
    client = socket.create_connection(listener.getsockname())
    conn, _ = listener.accept()
    try:
        with pytest.raises(RuntimeError, match='factory failed'):
            admission.connect(conn, broken, None)
        assert admission.held == 0
        assert conn.fileno() == -1
    finally:
        client.close()


class _Unlistenable(_FlakySocket):
    def listen(self, backlog):
        raise OSError(errno.EOPNOTSUPP, 'not a listening socket')


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('failing', ['listen', 'add_reader'])
async def test_a_listener_that_cannot_be_armed_raises_its_cause(
        listener, monkeypatch, failing):
    sock = listener
    if failing == 'listen':
        sock = _Unlistenable(listener, [])
        expected = OSError
    else:
        def _refuse(*_args):
            raise NotImplementedError('no readers on this loop')
        monkeypatch.setattr(asyncio.get_running_loop(), 'add_reader', _refuse)
        expected = NotImplementedError
    with pytest.raises(expected):
        _ConnectionAdmission().arm([((_Quiet, None), sock)], 64, 16)


# ---------------------------------------------------------------------------
# A failed connect is reported the way the loop reports its own
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('debug', [False, True])
async def test_a_failed_connect_is_reported_only_in_debug_and_never_as_unretrieved(
        listener, monkeypatch, debug):
    import gc

    async def refuse(*_args, **_kwargs):
        await asyncio.sleep(0)
        raise ConnectionResetError('peer went away')

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, 'connect_accepted_socket', refuse)
    seen = []
    loop.set_exception_handler(lambda _loop, context: seen.append(context['message']))
    loop.set_debug(debug)
    admission = _ConnectionAdmission()
    client = socket.create_connection(listener.getsockname())
    conn, _ = listener.accept()
    try:
        admission.connect(conn, _Quiet, None)
        await _settle(admission)
        await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)
        assert admission.held == 0
        expected = (['Error on transport creation for incoming connection']
                    if debug else [])
        assert seen == expected
    finally:
        loop.set_debug(False)
        loop.set_exception_handler(None)
        client.close()


# ---------------------------------------------------------------------------
# The connect task's first step: eager where the loop allows it
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_connect_cancelled_before_its_first_step_releases(
        listener, monkeypatch):
    """Without eager start (3.11), stop() can cancel a connect whose coroutine
    never ran: its cleanup must still run."""
    monkeypatch.setattr(server_mod, '_EAGER_TASKS', False)
    admission = _ConnectionAdmission()
    client = socket.create_connection(listener.getsockname())
    conn, _ = listener.accept()
    try:
        admission.connect(conn, _Quiet, None)
        cancelled = admission.close()
        assert len(cancelled) == 1
        await _settle(admission)
        await asyncio.sleep(0.05)
        assert admission.held == 0
        assert conn.fileno() == -1
        assert not admission._connecting
    finally:
        client.close()


needs_eager = pytest.mark.skipif(
    sys.version_info < (3, 12), reason='eager task start is 3.12+')


@needs_eager
@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_the_connect_runs_its_first_step_inside_the_accept(listener):
    """The transport is being built before ``connect()`` returns."""
    admission = _ConnectionAdmission()
    client = socket.create_connection(listener.getsockname())
    conn, _ = listener.accept()
    assert os.get_blocking(conn.fileno())
    try:
        admission.connect(conn, _Quiet, None)
        assert not os.get_blocking(conn.fileno())
    finally:
        admission.close()
        await _settle(admission)
        client.close()


@needs_eager
@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_connect_finished_in_its_first_step_is_not_tracked(
        listener, monkeypatch):
    async def refuse(*_args, **_kwargs):
        raise ValueError('no transport')

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, 'connect_accepted_socket', refuse)
    admission = _ConnectionAdmission()
    client = socket.create_connection(listener.getsockname())
    conn, _ = listener.accept()
    try:
        for _ in range(3):
            admission.connect(conn, _Quiet, None)
        assert not admission._connecting
        assert admission.held == 0
    finally:
        client.close()


class _Slotted(asyncio.Protocol):
    """A protocol that cannot carry an admission."""

    __slots__ = ()


class _ReadOnlyAdmission(asyncio.Protocol):
    @property
    def admission(self):
        return None


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('factory', [_Slotted, _ReadOnlyAdmission],
                         ids=['slots', 'read_only_property'])
async def test_a_protocol_that_cannot_carry_an_admission_fails_at_accept(
        listener, factory):
    """Served without its admission, the connection would hold a count that
    nothing releases, and enough of them would pause accepting for good."""
    admission = _ConnectionAdmission()
    client = socket.create_connection(listener.getsockname())
    conn, _ = listener.accept()
    try:
        with pytest.raises(AttributeError):
            admission.connect(conn, factory, None)
        assert admission.held == 0
        assert conn.fileno() == -1
        assert not admission._connecting
    finally:
        client.close()


# ---------------------------------------------------------------------------
# One task per connection: the accept task goes on to serve
# ---------------------------------------------------------------------------

class _Serving(asyncio.Protocol):
    """Records the task its ``serve()`` runs in, and whether admission still
    counts that task as connecting."""

    admission = None
    seen: list = []
    fail = False

    def connection_made(self, transport):
        self.transport = transport

    def connection_lost(self, exc):
        if self.admission is not None:
            self.admission.release(self)

    async def serve(self):
        task = asyncio.current_task()
        type(self).seen.append((task, task in self.admission._connecting,
                                task in self.admission._serving))
        await asyncio.sleep(0)
        self.transport.close()
        if type(self).fail:
            raise RuntimeError('serve blew up')


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('eager', [True, False], ids=['eager', 'queued'])
async def test_the_accept_task_serves_the_connection(listener, monkeypatch, eager):
    if eager and not server_mod._EAGER_TASKS:
        pytest.skip('eager task start is 3.12+')
    monkeypatch.setattr(server_mod, '_EAGER_TASKS', eager)
    admission = _ConnectionAdmission()
    _Serving.seen, _Serving.fail = [], False
    client = socket.create_connection(listener.getsockname())
    conn, _ = listener.accept()

    try:
        admission.connect(conn, _Serving, None)
        [accept_task] = admission._connecting
        await _settle(admission)
        for _ in range(50):
            if accept_task.done():
                break
            await asyncio.sleep(0.01)
        # Served in the task that accepted, after it stopped counting as a
        # connect that stop() cancels and started counting as one it drains.
        assert _Serving.seen == [(accept_task, False, True)]
        assert not admission._serving
        await asyncio.sleep(0.05)
        assert admission.held == 0
    finally:
        client.close()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_serve_failure_in_the_accept_task_is_logged_once(
        listener, caplog):
    import gc

    loop = asyncio.get_running_loop()
    unhandled = []
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    admission = _ConnectionAdmission()
    _Serving.seen, _Serving.fail = [], True
    client = socket.create_connection(listener.getsockname())
    conn, _ = listener.accept()

    try:
        with caplog.at_level(logging.ERROR, logger='blackbull.server.server'):
            admission.connect(conn, _Serving, None)
            [accept_task] = admission._connecting
            for _ in range(50):
                if accept_task.done():
                    break
                await asyncio.sleep(0.01)
            gc.collect()
            await asyncio.sleep(0.05)
        assert caplog.text.count('connection task failed') == 1
        assert unhandled == [], [c.get('message') for c in unhandled]
        # Reported once, and not left in the task for asyncio to report again
        # at collection ("Task exception was never retrieved").
        assert accept_task.done() and accept_task.exception() is None
        assert admission.held == 0
    finally:
        _Serving.fail = False
        loop.set_exception_handler(None)
        client.close()



class _ParkedServe(asyncio.Protocol):
    admission = None

    def connection_made(self, transport):
        self.transport = transport

    def connection_lost(self, exc):
        if self.admission is not None:
            self.admission.release(self)

    async def serve(self):
        await asyncio.Event().wait()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_cancel_during_serve_leaves_the_socket_to_its_transport(
        listener, monkeypatch):
    """Without eager start, the cleanup for a connect cancelled before its
    first step must not also run for a cancel that lands while serving: the
    transport still owns the socket then."""
    monkeypatch.setattr(server_mod, '_EAGER_TASKS', False)
    admission = _ConnectionAdmission()
    protocols = []

    def factory():
        protocols.append(_ParkedServe())
        return protocols[-1]

    client = socket.create_connection(listener.getsockname())
    conn, _ = listener.accept()
    try:
        admission.connect(conn, factory, None)
        [task] = admission._connecting
        for _ in range(100):
            if task in admission._serving:
                break
            await asyncio.sleep(0.01)
        assert task in admission._serving
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0.05)
        transport = protocols[0].transport
        assert not transport.is_closing()
        assert conn.fileno() != -1, 'closed under a live transport'
        assert admission.held == 1
        transport.close()
        await asyncio.sleep(0.05)
        assert admission.held == 0
    finally:
        client.close()
