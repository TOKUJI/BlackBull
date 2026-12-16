"""Listener, accept-admission and lifespan ownership.

Count TLS handshakes from accept. Stop listeners before draining accepted
work. open_socket binds without serving for embedding and forked workers.
"""
import asyncio
import functools
import os
import resource
import errno
import json
import logging
import socket
import ssl
from dataclasses import replace
from functools import partial
from pathlib import Path
import time
import warnings

from .._cleanup import combine_cleanup_errors
from ..protocol.rsock import (
    create_configured_sockets, create_unix_socket,
    adopt_inherited_sockets, adopt_listening_fd, close_sockets,
    somaxconn, unix_accept_queue,
)
from .listener import HTTP, InheritedFd, Listener, Tcp, Unix
from .conn_id import new_connection_id
from .connection_actor import ConnectionActor
from .drain import Drain
from .connection_protocol import ConnectionProtocol
from .sender import AsyncioWriter, TLSWriter, build_response_headers
from .protocol_registry import _HTTP2_PREFACE
from ..protocol.frame import FrameFactory
from ..protocol.frame_types import DEFAULT_MAX_FRAME_SIZE, DataFrameFlags, FrameTypes
from ..protocol.http1 import IncompleteReadError
from ..request import ClientDisconnected
from .recipient import (_HTTP2_STREAM_QUEUE_DEPTH, _WS_READ_INLINE)
from .cap_log import CapHitCounter, log_cap_hit
from ..env import FD_RESERVE, DerivedCap, get_settings
from ..utils import _EAGER_TASKS, create_eager_task
logger = logging.getLogger(__name__)


def _tls_context(certfile, keyfile, alpn=()) -> ssl.SSLContext:
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    if alpn:
        context.set_alpn_protocols(list(alpn))
    context.load_cert_chain(certfile=certfile, keyfile=keyfile)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.options |= ssl.OP_NO_COMPRESSION
    # Resumption without a full handshake, worth ~1 RTT — to TLS 1.2 only.
    # TLS 1.3 tickets are independent of this flag.
    if hasattr(ssl, 'SESS_CACHE_SERVER'):
        context.set_session_cache_mode(ssl.SESS_CACHE_SERVER)  # type: ignore[attr-defined]
    return context


def _http_tls_context(certfile, keyfile) -> ssl.SSLContext:
    return _tls_context(certfile, keyfile, ('h2', 'http/1.1'))


def _listener_from_args(port, unix_path, inherited_fd, tls=None) -> Listener:
    """The old way of saying it — one port, one path, or one fd — as a listener."""
    if inherited_fd is not None:
        return Listener(InheritedFd(inherited_fd), tls=tls)
    if unix_path is not None:
        return Listener(Unix(unix_path), tls=tls)
    return Listener(Tcp(port), tls=tls)


def _address_of(sock) -> Tcp | Unix:
    sockname = sock.getsockname()
    if isinstance(sockname, (str, bytes)):
        return Unix(os.fsdecode(sockname))
    return Tcp(sockname[1])

_CLEANUP_TIMEOUT = 8.0
#: The end of a drain kept for cutting what is left (at most half of it).
_CUT_RESERVE = 0.5


class _AsyncCleanupBudget:
    """One lazy absolute deadline shared by every async cleanup owner."""

    def __init__(self, timeout: float = _CLEANUP_TIMEOUT):
        self._timeout = timeout
        self._deadline: float | None = None

    def start(self, timeout: float | None = None) -> None:
        if self._deadline is None:
            self._deadline = (asyncio.get_running_loop().time()
                              + (self._timeout if timeout is None else timeout))

    def remaining(self) -> float:
        self.start()
        return max(0.0, self._deadline - asyncio.get_running_loop().time())


async def _cancel_tasks(tasks, budget: _AsyncCleanupBudget) -> Exception | None:
    tasks = [task for task in tasks if task is not None]
    pending = [task for task in tasks if not task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.sleep(0)
        pending = [task for task in pending if not task.done()]
    if pending and budget.remaining() > 0:
        _done, pending = await asyncio.wait(pending, timeout=budget.remaining())
    errors = []
    for task in tasks:
        if not task.done() or task.cancelled():
            continue
        try:
            task_error = task.exception()
        except asyncio.CancelledError:
            continue
        except Exception as exc:
            task_error = exc
        if isinstance(task_error, Exception):
            errors.append(task_error)
    if pending:
        errors.append(TimeoutError(
            'async cleanup did not finish before the deadline'))
    return combine_cleanup_errors(*errors)


async def _wait_for_event_ignoring_cancellation(event: asyncio.Event) -> None:
    """Wait for a cleanup boundary even when the caller is cancelled again."""
    waiter = asyncio.create_task(event.wait())
    while not waiter.done():
        try:
            await asyncio.shield(waiter)
        except asyncio.CancelledError:
            logger.info('Server task cancelled during shutdown cleanup.')
    waiter.result()


def _close_servers(servers) -> Exception | None:
    errors = []
    for server in servers:
        try:
            server.close()
        except Exception as exc:
            errors.append(exc)
            logger.exception('Failed to close listener')
    return combine_cleanup_errors(*errors)


class _SigtermCapture:
    """Borrow ``SIGTERM`` for one serve so the shutdown runs, then restore it.

    ``signal.signal`` because only it returns the previous handler.  An
    application's handler is re-raised into after the drain; the default is not.
    """

    def __init__(self, server, drain_timeout: float):
        self._server = server
        self._drain_timeout = drain_timeout
        self._previous = None
        self._captured: list = []
        self._loop = None
        self.installed = False

    def __enter__(self) -> '_SigtermCapture':
        import signal  # noqa: PLC0415 - boot path only
        import threading  # noqa: PLC0415
        if threading.current_thread() is not threading.main_thread():
            return self
        try:
            self._loop = asyncio.get_running_loop()
            self._previous = signal.signal(signal.SIGTERM, self._handle)
        except (ValueError, RuntimeError, OSError):
            return self
        self.installed = True
        return self

    def _handle(self, signo, _frame) -> None:
        self._captured.append(signo)
        try:
            self._loop.call_soon_threadsafe(self._begin_stop)
        except RuntimeError:  # pragma: no cover - loop already closed
            pass

    def _begin_stop(self) -> None:
        if not self._server._stopping:
            self._loop.create_task(
                self._server.stop(drain_timeout=self._drain_timeout))

    def __exit__(self, exc_type, exc, traceback) -> bool:
        import signal  # noqa: PLC0415
        if not self.installed:
            return False
        # None: installed from C, and not accepted back.
        signal.signal(signal.SIGTERM,
                      signal.SIG_DFL if self._previous is None else self._previous)
        if self._captured and callable(self._previous):
            for signo in self._captured:
                signal.raise_signal(signo)
        return False


def _unix_address(name: str | bytes) -> str:
    """An AF_UNIX address for applications and logs: abstract names get ``@``."""
    if isinstance(name, bytes):
        if name[:1] == b'\0':
            return '@' + name[1:].decode('utf-8', 'backslashreplace')
        return name.decode('utf-8', 'backslashreplace')
    return name


def _warn_if_unix_queue_full(sock) -> None:
    """Must run before accepting opens: that re-``listen()``s, replacing an
    adopted fd's backlog, and starts draining the queue.  Never raises."""
    try:
        _report_full_unix_queue(sock)
    except Exception:
        logger.debug('AF_UNIX accept queue check failed', exc_info=True)


def _report_full_unix_queue(sock) -> None:
    queue = unix_accept_queue(sock)
    if queue is None:
        return
    waiting, backlog = queue
    if waiting <= backlog:
        return
    listener = _unix_address(sock.getsockname())
    cap = somaxconn()
    if cap is not None and backlog >= cap:
        raise_what = (f'net.core.somaxconn caps this backlog at {cap}: raise '
                      f'it, and the backlog if needed, above the startup burst.')
    else:
        raise_what = ('Raise the backlog above the startup burst: '
                      'BB_SOCKET_BACKLOG, or Backlog= where the socket is '
                      'created for an adopted fd.')
    log_cap_hit(
        'socket_backlog', waiting, backlog, scope_path=listener, protocol='transport',
        advice=(f'AF_UNIX listener {listener!r} was full when accepting '
                f'opened; clients beyond it may have been refused while '
                f'lifespan startup ran. {raise_what}'))


def _validate_unique_socket_fds(bound_listeners) -> None:
    """Reject aliases before ownership can move to multiple asyncio servers."""
    seen = set()
    for _listener, sockets in bound_listeners:
        for sock in sockets:
            fd = sock.fileno()
            if isinstance(fd, int) and fd >= 0:
                if fd in seen:
                    raise RuntimeError(
                        f'Duplicate listening fd {fd} cannot have multiple owners')
                seen.add(fd)


_REFUSAL_RESERVE = FD_RESERVE // 4
#: Refusals that may wait for the client's first bytes at once; the rest of the
#: reserve answers at once, so silent clients cannot pause accepting.
_REFUSAL_WAITERS = _REFUSAL_RESERVE // 2
#: Left for the application's own descriptors once the gate holds its limit.
_APPLICATION_SPARE = FD_RESERVE // 8
assert _REFUSAL_RESERVE + _APPLICATION_SPARE <= FD_RESERVE

_BUSY_BODY = b'Service is busy. Please retry shortly.\n'
#: What a connection past the service cap reads: a complete response a person
#: can read and a client can act on (retry on a new connection after 1 s).
_BUSY_REFUSAL = (b'HTTP/1.1 503 Service Unavailable\r\n'
                 b'retry-after: 1\r\n'
                 b'content-type: text/plain; charset=utf-8\r\n'
                 b'content-length: %d\r\n'
                 b'connection: close\r\n'
                 b'\r\n%s' % (len(_BUSY_BODY), _BUSY_BODY))

_H2_SETTINGS = FrameFactory().settings().save()


def _h2_busy_refusal(stream_id: int) -> bytes:
    """The HTTP/2 form of ``_BUSY_REFUSAL``, on the client's first stream."""
    factory = FrameFactory()
    return (build_response_headers(
                factory.encoder, stream_id, 503,
                [(b'retry-after', b'1'),
                 (b'content-type', b'text/plain; charset=utf-8'),
                 (b'content-length', b'%d' % len(_BUSY_BODY))],
                end_stream=False)
            + factory.create(FrameTypes.DATA, DataFrameFlags.END_STREAM, stream_id,
                             data=_BUSY_BODY).save()
            + factory.goaway(stream_id).save())


async def _speaks_h2(reader) -> bool:
    """Whether a cleartext client opens with the HTTP/2 preface."""
    seen = b''
    while _HTTP2_PREFACE.startswith(seen) and len(seen) < len(_HTTP2_PREFACE):
        if not await reader.fill(len(seen) + 1):
            return False
        seen = reader.peek(len(_HTTP2_PREFACE))
    return _HTTP2_PREFACE.startswith(seen)


async def _refuse_h2(reader, writer, budget: int) -> None:
    """Answer the first request with ``_h2_busy_refusal``.  Nothing is
    answered if *budget* bytes of other frames come first."""
    await writer.write(_H2_SETTINGS)
    if await reader.readexactly(len(_HTTP2_PREFACE)) != _HTTP2_PREFACE:
        return
    spent = 0
    while True:
        head = await reader.readexactly(9)
        stream_id = int.from_bytes(head[5:], 'big') & 0x7fffffff
        if head[3] == FrameTypes.HEADERS.value[0]:
            if stream_id % 2:
                await writer.write(_h2_busy_refusal(stream_id))
            return
        length = int.from_bytes(head[:3], 'big')
        spent += 9 + length
        if length > DEFAULT_MAX_FRAME_SIZE or (budget and spent > budget):
            return
        await reader.readexactly(length)


async def _refuse_busy(reader, writer, *, alpn: str | None, tls: bool,
                       may_wait: bool) -> None:
    """Tell a connection past the service cap to retry, in its own protocol.

    Cleartext HTTP/1.1 and h2c share a port, so the 503 waits for the
    client's first bytes, as long as a request head may take.  Unless it
    *may_wait*, ALPN h2 is closed and cleartext reads the HTTP/1.1 503.
    """
    settings = get_settings()
    try:
        async with asyncio.timeout(settings.header_timeout or None):
            if alpn == 'h2':
                if may_wait:
                    await _refuse_h2(reader, writer, settings.header_max_total)
            elif may_wait and not tls and await _speaks_h2(reader):
                await _refuse_h2(reader, writer, settings.header_max_total)
            else:
                await writer.write(_BUSY_REFUSAL)
    except (TimeoutError, IncompleteReadError, ClientDisconnected, OSError):
        logger.debug('busy refusal not delivered', exc_info=True)


_ACCEPT_RETRY_DELAY = asyncio.constants.ACCEPT_RETRY_DELAY
_ACCEPT_RESOURCE_ERRNOS = frozenset(
    {errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM})


class _Admission:
    """One accepted descriptor's place in the gate's count, released once.

    Released by whichever comes first: the connect failing, or the protocol's
    ``connection_lost``.  Either may come alone, or both.
    """

    __slots__ = ('_gate', 'transport', 'state')

    def __init__(self, gate) -> None:
        self._gate = gate
        #: The transport the gate made for this descriptor, once it exists.
        self.transport = None
        gate._hold(self)

    def release(self) -> None:
        gate, self._gate = self._gate, None
        if gate is not None:
            gate._release(self)


class _Listening:
    """One listening socket accepting through the public loop API.

    ``Server.stop`` closes it as it would an ``asyncio.Server``.
    """

    def __init__(self, gate, sock, factory, ssl_context, backlog: int, *, deferred=False) -> None:
        self._gate = gate
        self._sock = sock
        #: Accepts per readable wakeup: one full queue, so a burst that
        #: fills it is never left to overflow while it drains.
        self._backlog = backlog
        self._fd = sock.fileno()
        self._factory = factory
        self._tls = ssl_context
        self._reading = False
        self._stopped = False
        self._deferred = deferred
        self._retry: asyncio.TimerHandle | None = None

    def is_serving(self) -> bool:
        return not self._stopped

    def start_reading(self) -> None:
        if self._reading or self._stopped or self._deferred or self._retry is not None:
            return
        self._gate._loop.add_reader(self._fd, self._on_readable)
        self._reading = True

    def stop_reading(self) -> None:
        if self._reading:
            self._reading = False
            self._gate._loop.remove_reader(self._fd)

    def activate(self) -> None:
        if self._deferred:
            self._deferred = False
            if not self._gate._paused:
                self.start_reading()

    def stop(self) -> None:
        self._stopped = True
        if self._retry is not None:
            self._retry.cancel()
            self._retry = None
        self.stop_reading()

    def close(self) -> None:
        # The reader goes first: left on a closed descriptor, it fires on
        # whatever socket reuses the number next.
        try:
            self.stop()
        finally:
            self._sock.close()

    def _on_readable(self) -> None:
        for _ in range(self._backlog):
            if not self._reading:
                return
            try:
                conn, _address = self._sock.accept()
            except ConnectionAbortedError:
                continue
            except (BlockingIOError, InterruptedError):
                return
            except OSError as exc:
                if exc.errno not in _ACCEPT_RESOURCE_ERRNOS:
                    raise
                loop = self._gate._loop
                loop.call_exception_handler({
                    'message': 'socket.accept() out of system resource',
                    'exception': exc,
                    'socket': self._sock,
                })
                self.stop_reading()
                self._retry = loop.call_later(_ACCEPT_RETRY_DELAY, self._retried)
                return
            self._gate.connect(conn, self._factory, self._tls)

    def _retried(self) -> None:
        self._retry = None
        if not self._gate._paused:
            self.start_reading()


class _AcceptGate:
    """Accept for every listener, counting each descriptor from ``accept()``
    until it is closed, and pause accepting while the count is at its limit.

    Public loop API only, so the bound holds on every event loop.
    """

    def __init__(self, serving: set | None = None):
        self._listening: list[_Listening] = []
        self._loop = None
        #: Accept tasks that went on to serve: drained on stop, not cancelled.
        self._serving: set = set() if serving is None else serving
        self._limit = 0
        self._service_limit = 0
        self._active = 0
        #: Not reset by close(): transport releases arrive after it.
        self._held: set[_Admission] = set()
        self.refusals_waiting = 0
        self._closing: dict[_Admission, float] = {}
        self._close_timer: asyncio.TimerHandle | None = None
        self._watch_closures = False
        self._closing_timeout = _CLEANUP_TIMEOUT
        self._all_released: asyncio.Future | None = None
        self._paused = False
        self._connecting: set[asyncio.Task] = set()
        self._handshake_timeout: float | None = None
        self._cap_hits = CapHitCounter(flush_interval=0)

    def arm(self, entries, max_connections: int, backlog: int,
            handshake_timeout: float | None = None, *,
            closing_timeout: float = _CLEANUP_TIMEOUT,
            preserve_listener: bool = False, deferred=()) -> list[_Listening]:
        """Start accepting on each ``((factory, ssl_context), sock)``.

        Raises what failed when some listener cannot be armed, leaving none
        registered.
        """
        self.close()
        self._loop = asyncio.get_running_loop()
        self._handshake_timeout = handshake_timeout
        self._closing_timeout = closing_timeout
        self._watch_closures = True
        self._service_limit = max_connections
        self._limit = (max_connections + _REFUSAL_RESERVE
                       if max_connections else 0)
        self._paused = bool(self._limit) and self.held >= self._limit
        self._schedule_closures()
        listening: list[_Listening] = []
        try:
            for (factory, ssl_context), sock in entries:
                if not preserve_listener:
                    sock.listen(backlog)
                sock.setblocking(False)
                entry = _Listening(self, sock, factory, ssl_context, backlog,
                                   deferred=sock in deferred)
                listening.append(entry)
                if not self._paused:
                    entry.start_reading()
        except BaseException:
            for entry in listening:
                entry.stop()
            self._limit = 0
            self._service_limit = 0
            self._paused = False
            raise
        self._listening = listening
        return list(listening)

    def connect(self, conn, factory, ssl_context) -> None:
        """Hand one accepted socket to the loop, counted until it closes."""
        admission = _Admission(self)
        try:
            protocol = factory()
            protocol.admission = admission
        except BaseException:
            conn.close()
            admission.release()
            raise
        loop = self._loop or asyncio.get_running_loop()
        if _EAGER_TASKS:
            task = create_eager_task(
                self._connected(loop, conn, protocol, ssl_context, admission),
                loop=loop)
        else:
            started: list = []
            task = loop.create_task(self._connected(
                loop, conn, protocol, ssl_context, admission, started))
            # Cancelled before its first step, the coroutine never runs its
            # own cleanup.
            task.add_done_callback(
                lambda done: self._never_started(done, conn, admission, started))
        if not task.done():
            self._connecting.add(task)

    def _never_started(self, task, conn, admission: _Admission,
                       started: list) -> None:
        if task.cancelled() and not started:
            self._abandon(task, conn, admission)

    def _abandon(self, task, conn, admission: _Admission) -> None:
        self._connecting.discard(task)
        # A transport closes the socket it was given; this one never got one.
        conn.close()
        admission.release()

    async def _connected(self, loop, conn, protocol, ssl_context,
                         admission: _Admission, started: list | None = None) -> None:
        if started is not None:
            started.append(True)
        task = asyncio.current_task()
        try:
            admission.transport, _ = await loop.connect_accepted_socket(
                lambda: protocol, conn, ssl=ssl_context,
                ssl_handshake_timeout=(self._handshake_timeout
                                       if ssl_context is not None else None),
                ssl_shutdown_timeout=(self._closing_timeout
                                      if ssl_context is not None else None))
        except Exception as exc:
            self._abandon(task, conn, admission)
            # Swallowed, as the loop's own accept does: a raise here would
            # surface as "Task exception was never retrieved".
            if loop.get_debug():
                loop.call_exception_handler({
                    'message': 'Error on transport creation for incoming '
                               'connection',
                    'exception': exc,
                })
            return
        except BaseException:
            self._abandon(task, conn, admission)
            raise
        # The transport exists: stop() now drains this task, it no longer
        # cancels it.
        self._connecting.discard(task)
        serving = self._serving
        serving.add(task)
        try:
            await protocol.serve()
        except Exception:
            logger.exception('connection task failed')
        finally:
            serving.discard(task)

    @property
    def held(self) -> int:
        return len(self._held)

    @property
    def active(self) -> int:
        return self._active

    @property
    def service_limit(self) -> int:
        return self._service_limit

    @property
    def held_limit(self) -> int:
        return self._limit

    def admit(self, admission: _Admission, peer=None) -> bool:
        if admission._gate is None:
            return False
        if admission.state != 'preparing':
            return admission.state == 'serving'
        if self._service_limit and self._active >= self._service_limit:
            admission.state = 'finished'
            self.watch_close(admission)
            log_cap_hit('max_connections', requested=self._active + 1,
                        limit=self._service_limit, peer=peer, protocol='tcp')
            return False
        admission.state = 'serving'
        self._active += 1
        return True

    def finish(self, admission: _Admission) -> None:
        if admission.state == 'serving':
            self._active -= 1
            admission.state = 'finished'

    def watch_close(self, admission: _Admission) -> None:
        if (not self._watch_closures
                or admission._gate is None
                or admission.state == 'serving'
                or admission in self._closing):
            return
        admission.state = 'finished'
        self._closing[admission] = self._loop.time() + self._closing_timeout
        self._schedule_closures()

    def _schedule_closures(self) -> None:
        if self._closing and self._close_timer is None:
            delay = max(0, min(self._closing.values()) - self._loop.time())
            self._close_timer = self._loop.call_later(delay, self._expire_closures)

    def _expire_closures(self) -> None:
        self._close_timer = None
        now = self._loop.time()
        for admission, deadline in list(self._closing.items()):
            if deadline <= now:
                del self._closing[admission]
                if admission.transport is not None:
                    admission.transport.abort()
        self._schedule_closures()

    def _hold(self, admission: _Admission) -> None:
        admission.state = 'preparing'
        self._held.add(admission)
        if self._limit and not self._paused and len(self._held) >= self._limit:
            self._pause()

    def _release(self, admission: _Admission) -> None:
        if self._closing:
            self._closing.pop(admission, None)
        held = self._held
        held.discard(admission)
        if self._paused and len(held) < self._limit:
            self._resume()
        if not held and self._all_released is not None:
            self._all_released.set_result(None)
            self._all_released = None

    async def released(self, timeout: float) -> bool:
        """Whether every held descriptor is closed within *timeout* seconds."""
        if self._held:
            if self._all_released is None:
                self._all_released = asyncio.get_running_loop().create_future()
            await asyncio.wait([self._all_released], timeout=timeout)
        return not self._held

    def abort(self) -> None:
        """Close every held descriptor now, discarding what it has not sent."""
        for admission in list(self._held):
            if admission.transport is not None:
                admission.transport.abort()

    def close(self) -> list[asyncio.Task]:
        """Stop accepting and cancel the connects still in progress.

        Returns those connects; each closes its socket as it unwinds.
        """
        for entry in self._listening:
            entry.stop()
        self._listening = []
        self._limit = 0
        self._service_limit = 0
        self._paused = False
        self._watch_closures = False
        if self._close_timer is not None:
            self._close_timer.cancel()
            self._close_timer = None
        self._cap_hits.flush(protocol='tcp')
        connecting = [task for task in self._connecting if not task.done()]
        for task in connecting:
            task.cancel()
        return connecting

    def _pause(self) -> None:
        self._paused = True
        log_cap_hit('max_held_connections',
                    requested=self.held + 1, limit=self._limit,
                    counter=self._cap_hits, protocol='tcp')
        for entry in self._listening:
            entry.stop_reading()

    def _resume(self) -> None:
        self._paused = False
        for entry in self._listening:
            entry.start_reading()


class _StartupAbandoned(Exception):
    """A stop arrived before the application answered startup.  Not a failure."""


def _lifespan_owner(app):
    """What runs *app*'s startup and shutdown: *app* or what it wraps, else None."""
    while app is not None:
        if hasattr(app, '_lifespan_startup'):
            return app
        app = getattr(app, '__wrapped__', None)
    return None


class LifespanManager:
    """Run the app's native startup and shutdown hooks; a failure raises RuntimeError.

    Startup and shutdown may be called separately.  An app without hooks (also
    through ``__wrapped__``) has no lifespan.
    """

    def __init__(self, app, cleanup_budget=None, *, cleanup_timeout=_CLEANUP_TIMEOUT,
                 abandon_on: asyncio.Event | None = None):
        self._owner = _lifespan_owner(app)
        self._abandon_on = abandon_on
        self._started = False
        self._cleanup_budget = (cleanup_budget
                                or _AsyncCleanupBudget(cleanup_timeout))

    async def __aenter__(self):
        if self._owner is None:
            return self
        startup = asyncio.ensure_future(self._owner._lifespan_startup())
        abandoned = (asyncio.ensure_future(self._abandon_on.wait())
                     if self._abandon_on is not None else None)
        waiters = {startup} if abandoned is None else {startup, abandoned}
        try:
            try:
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            finally:
                if abandoned is not None and not abandoned.done():
                    abandoned.cancel()
                    await asyncio.gather(abandoned, return_exceptions=True)
            # An answer wins over a simultaneous stop.
            if startup.done():
                failure = startup.exception()
                if failure is not None:
                    raise RuntimeError(f'Lifespan startup failed: {failure}') from failure
                self._started = True
                return self
            raise _StartupAbandoned(
                'stop requested before the application answered lifespan.startup')
        except BaseException as exc:
            if not startup.done():
                cleanup_error = await _cancel_tasks([startup], self._cleanup_budget)
                if cleanup_error is not None:
                    logger.error('Lifespan startup rollback failed: %s', cleanup_error)
            # Startup may have succeeded just as the caller cancelled entry.
            if startup.done() and not startup.cancelled() and startup.exception() is None:
                self._started = True
                await self.__aexit__(type(exc), exc, exc.__traceback__)
            raise

    async def __aexit__(self, exc_type, exc, traceback):
        if not self._started:
            return False
        self._started = False
        shutdown = asyncio.ensure_future(self._owner._lifespan_shutdown())
        try:
            done, _pending = await asyncio.wait(
                {shutdown}, timeout=self._cleanup_budget.remaining())
        except BaseException:
            # The caller is cancelled: leave at once, the hook reclaims its own.
            shutdown.cancel()
            raise
        if done:
            if shutdown.cancelled() and exc_type is not None:
                logger.error('Lifespan shutdown cancelled during cleanup')
                return False
            failure = shutdown.exception()
            error = None
            if failure is not None:
                # Logged too: raised, it reaches the operator only as an exit status.
                logger.error('Lifespan shutdown failed: %s', failure)
                error = RuntimeError(f'Lifespan shutdown failed: {failure}')
                error.__cause__ = failure
        else:
            error = combine_cleanup_errors(
                TimeoutError('lifespan shutdown did not finish before the deadline'),
                await _cancel_tasks([shutdown], self._cleanup_budget))
        if error is not None:
            if exc_type is None:
                raise error
            logger.error('Lifespan cleanup failed: %s', error)
        return False


def _max_connections_report(resolved: int) -> tuple[str, str]:
    """Report the effective cap and distinguish operator selection from the automatic FD budget.
    """
    if not resolved:
        return 'uncapped', 'no cap in force — relying on the OS descriptor limit'
    if isinstance(resolved, DerivedCap):
        return str(resolved), 'derived from RLIMIT_NOFILE (BB_MAX_CONNECTIONS=auto)'
    return str(resolved), 'set explicitly via BB_MAX_CONNECTIONS'


def _fit_to_open_descriptors(cap: int) -> int:
    """*cap*, lowered so the descriptors already open leave the gate its reserve."""
    try:
        soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        open_now = len(os.listdir('/dev/fd'))
    except OSError:
        return cap
    return max(1, min(cap, soft - open_now - _REFUSAL_RESERVE - _APPLICATION_SPARE))


class _ServedConnection(ConnectionProtocol):
    """The protocol a ``Server`` accepts with; ``served`` is (server, binding, write timeout)."""

    async def serve(self):
        server, bound_binding, write_timeout = self.served
        try:
            await server._serve_connection(
                self.reader,
                (TLSWriter if self.tls else AsyncioWriter)(
                    self, write_timeout=write_timeout),
                self.transport,
                admission=self.admission,
                bound_binding=bound_binding,
            )
        finally:
            try:
                # A bare close would RST away the response a peer that is
                # still sending has not read yet.
                if not self._linger_decided:
                    await self.linger_close()
            finally:
                try:
                    if not self.tls and self.transport.get_write_buffer_size():
                        server._accept_gate.watch_close(self.admission)
                finally:
                    self._end()

    def connection_lost(self, exc):
        try:
            super().connection_lost(exc)
        finally:
            self.admission.release()
            self._end()


class Server:
    """An asyncio socket server that dispatches each connection through the
    app's [`ProtocolRegistry`][blackbull.server.protocol_registry.ProtocolRegistry].

    The shared HTTP listener detects HTTP/1.1 vs HTTP/2 (and upgrades to
    WebSocket); port-bound non-ASGI protocols registered via
    [`BlackBull.raw_handler`][BlackBull.raw_handler] get their own listening socket.
    When ssl_context or certfile is set, the HTTP listener runs as HTTPS.

    *asgi* (or ``BB_FORCE_ASGI_SCOPE=1``) serves a foreign ASGI 3.0 app
    through [`ASGIApp`][blackbull.ASGIApp]; without it the app is called as a
    native ``(conn, receive, send)`` callable.

    ``ASGIServer`` is an alias of this class.
    """
    def __init__(self, app, *,
                 asgi: bool | None = None,
                 ssl_context=None, certfile=None, keyfile=None, password=None,
                 max_connections: int = 0,
                 stream_queue_depth: int = _HTTP2_STREAM_QUEUE_DEPTH,
                 ws_queue_depth: int = _WS_READ_INLINE,
                 protocol_registry=None,
                 listeners=None):
        if get_settings().force_asgi_scope:
            if asgi is False:
                from ..router import ConfigurationError  # noqa: PLC0415
                raise ConfigurationError(
                    'Server(asgi=False) contradicts BB_FORCE_ASGI_SCOPE=1; '
                    'unset one of them')
            asgi = True
        from ..asgi_app import ASGIApp  # noqa: PLC0415
        self.app = ASGIApp(app) if asgi and not isinstance(app, ASGIApp) else app
        if _lifespan_owner(self.app) is None:
            warnings.warn(
                f'No lifespan hook on {app!r}: its startup and shutdown will not run. '
                'Serve a BlackBull app (on_startup/on_shutdown, app.use, app.on, '
                'app.intercept), wrap a foreign ASGI app in ASGIApp, or set '
                '__wrapped__ to the BlackBull app it wraps.', UserWarning, stacklevel=2)
        # ``None`` = the caller said it the old way; ``open_socket`` builds
        # the one listener that stands for it.
        self._listeners = list(listeners) if listeners else None
        #: ``[(Listener, [socket, ...]), ...]`` — what is actually bound.
        self.bound_listeners: list = []
        self._max_connections = max_connections
        logger.info('max_connections=%s (%s)', *_max_connections_report(max_connections))
        self._lifespan_cm: LifespanManager | None = None
        self._stream_queue_depth = stream_queue_depth
        self._ws_queue_depth = ws_queue_depth

        # An app carries a registry only once a raw_handler is registered.
        from .protocol_registry import ProtocolRegistry as _PR  # noqa: PLC0415
        self._protocol_registry = (protocol_registry
                                   or getattr(app, '_protocol_registry', None)
                                   or _PR())
        self.protocol_ports: dict[str, int] = {}
        self._connection_tasks: set = set()
        self._accept_gate = _AcceptGate(serving=self._connection_tasks)
        self._stopping = False
        # Begun when the server stops: every connection it serves is retired.
        self._retirement = Drain()
        self._connection_actor = functools.partial(
            ConnectionActor, drain=self._retirement, registry=self._protocol_registry)
        self._drain_timeout = None
        self._stopped_event = asyncio.Event()
        self._stop_done_event = asyncio.Event()
        self._stop_error: BaseException | None = None
        # Process-wide singletons: looked up once, not once per accept.
        from ..event_aggregator import EventAggregator as _EA  # noqa: PLC0415
        self._cached_dispatcher = getattr(self.app, '_dispatcher', None)
        self._cached_aggregator = (_EA(self._cached_dispatcher)
                                    if self._cached_dispatcher is not None
                                    else None)

        if ssl_context and (certfile or keyfile):
            raise TypeError('SSLContext and certfile (or keyfile) must not be set at the same time')
        if bool(certfile) != bool(keyfile):
            raise TypeError('certfile and keyfile go together; pass both or neither.')

        self._ssl_context = ssl_context
        self.keyfile = keyfile
        self.certfile = certfile
        self.make_ssl_context()
        if certfile:
            for listener in self._listeners or ():
                if listener.speaks == HTTP and listener.tls is None:
                    warnings.warn(
                        f'{listener!r} serves plaintext: certfile reaches only the listeners '
                        'the server builds; give this one tls= for HTTPS',
                        UserWarning, stacklevel=2)
        self.socket = None
        self.raw_sockets: list = []
        self.port = None
        self.unix_path: str | None = None

    @property
    def ssl_context(self):
        """The context a listener built from ``certfile``/``keyfile`` uses.

        Assigning it re-points every bound listener that was carrying the
        previous one — which is what makes configuring mTLS after
        ``open_socket()`` work, and what keeps ``bound_listeners`` honest about
        what is actually being served.  A listener the caller stated carries
        its own context and is left alone, because identity is the difference
        between "the server's" and "its own".
        """
        return self._ssl_context

    @ssl_context.setter
    def ssl_context(self, value):
        previous = getattr(self, '_ssl_context', None)
        self._ssl_context = value
        for index, (listener, socks) in enumerate(getattr(self, 'bound_listeners', ())):
            if listener.tls is previous:
                self.bound_listeners[index] = (replace(listener, tls=value), socks)

    @property
    def keyfile(self):
        """The TLS private-key path, or ``None``.

        Assigning a path that is not a file raises ``FileNotFoundError`` there
        and then, rather than at handshake time.
        """
        return self._keyfile if hasattr(self, '_keyfile') else None

    @keyfile.setter
    def keyfile(self, value):
        if value and not Path(value).is_file():
            raise FileNotFoundError(f'keyfile not found: {value}')
        self._keyfile = value


    @property
    def certfile(self):
        """The TLS certificate path, or ``None``.

        Assigning a path that is not a file raises ``FileNotFoundError`` there
        and then, rather than at handshake time.
        """
        return self._certfile if hasattr(self, '_certfile') else None

    @certfile.setter
    def certfile(self, value):
        if value and not Path(value).is_file():
            raise FileNotFoundError(f'certfile not found: {value}')
        self._certfile = value


    def make_ssl_context(self):
        logger.debug(self.certfile)
        logger.debug(self.keyfile)
        if not self.certfile or not self.keyfile:
            # ``__init__`` calls this before both properties are set; defer
            # rather than raise, so the half-configured state is not an error.
            return
        self.ssl_context = _http_tls_context(self.certfile, self.keyfile)

    def configure_mtls(self, ca_cert: str) -> None:
        """Require a client certificate signed by *ca_cert*.

        TLS must already be configured; on a plaintext server this raises
        ``RuntimeError`` rather than silently serving without mTLS.
        """
        if self.ssl_context is None:
            raise RuntimeError('configure_mtls() requires TLS to be configured first.')
        self.ssl_context.verify_mode = ssl.CERT_REQUIRED
        self.ssl_context.load_verify_locations(cafile=ca_cert)

    @property
    def active_connections(self) -> int:
        return self._accept_gate.active

    @property
    def held_connections(self) -> int:
        return self._accept_gate.held

    def connection_protocol_factory(self, bound_binding=None):
        """One buffered protocol per accept; ``_AcceptGate`` serves it."""
        return partial(_ServedConnection,
                       (self, bound_binding, get_settings().write_timeout))

    def _raw_tls_context(self):
        """TLS context for ``tls=True`` raw bindings.

        When cert/key paths are available a dedicated context is built without
        the HTTP listener's ``h2``/``http/1.1`` ALPN list — a raw-protocol
        client offering its own ALPN token (e.g. ``mqtt``) must not fail the
        handshake on no-overlap.  A caller-supplied ``ssl_context`` is reused
        as-is (there is nothing to rebuild it from).
        """
        if not (self.certfile and self.keyfile):
            return self.ssl_context
        return _tls_context(self.certfile, self.keyfile)

    async def _serve_connection(self, reader, writer, transport, *,
                                admission: _Admission,
                                bound_binding=None):
        """Run one ``ConnectionActor``.

        *bound_binding* is set for port-bound non-ASGI protocols: the
        connection skips HTTP detection and goes straight to the raw handler.
        """
        peername = transport.get_extra_info('peername')
        sockname = transport.get_extra_info('sockname')
        # Actors and ASGI require (host, port), including UNIX and IPv6.
        if isinstance(sockname, tuple):
            sockname = sockname[:2]
        elif isinstance(sockname, str):
            sockname = (sockname, None)
        elif isinstance(sockname, bytes):
            sockname = (_unix_address(sockname), None)
        if isinstance(peername, tuple):
            peername = peername[:2]
        elif isinstance(peername, str):
            peername = (peername, None)
        elif isinstance(peername, bytes):
            peername = (_unix_address(peername), None)
        ssl_object = transport.get_extra_info('ssl_object')
        ssl_flag = ssl_object is not None
        alpn = ssl_object.selected_alpn_protocol() if ssl_object else None

        # No setsockopt on this path, by design: SO_SNDBUF / SO_RCVBUF /
        # TCP_USER_TIMEOUT are set once on the listening socket and inherited,
        # and idle keep-alive ghosts are HTTP1Actor's timer to evict.

        aggregator = self._cached_aggregator

        if not self._accept_gate.admit(admission, peername):
            gate = self._accept_gate
            may_wait = gate.refusals_waiting < _REFUSAL_WAITERS
            gate.refusals_waiting += may_wait
            try:
                if bound_binding is None:
                    await _refuse_busy(reader, writer, alpn=alpn, tls=ssl_flag,
                                       may_wait=may_wait)
            finally:
                gate.refusals_waiting -= may_wait
                await writer.close()
            return

        try:
            actor = self._connection_actor(
                reader, writer, self.app, aggregator,
                peername=peername, sockname=sockname, ssl=ssl_flag,
                alpn=alpn,
                stream_queue_depth=self._stream_queue_depth,
                ws_queue_depth=self._ws_queue_depth,
                bound_binding=bound_binding,
                connection_id=new_connection_id(),
            )
            await actor.run()
        finally:
            self._accept_gate.finish(admission)

    def open_socket(self, port=0, unix_path: str | None = None,
                    inherited_fd: int | None = None):
        from .reload_generation import CONTROL_ENV, LAYOUT_ENV, listener_layout  # noqa: PLC0415

        _cfg = get_settings()
        if self.bound_listeners:
            self._publish_socket_view()
            return

        acquired: list[tuple[Listener, list]] = []
        protocol_ports: dict[str, int] = {}
        listeners = self._listeners
        replacement = CONTROL_ENV in os.environ
        try:
            if replacement:
                inherited = adopt_inherited_sockets()
                if not inherited:
                    raise RuntimeError('reload candidate has no inherited listeners')
                implicit = _listener_from_args(port, unix_path, inherited_fd,
                                               self.ssl_context)
                acquired.append((implicit, inherited))
                layout = json.loads(os.environ.pop(LAYOUT_ENV))
                updated = (listeners or [implicit]) + list(self._protocol_listeners())
                if (len(updated) != len(layout)
                        or any(size < 1 for size, _ in layout)
                        or sum(size for size, _ in layout) != len(inherited)
                        or any(listener.speaks != HTTP and listener.speaks not in self._protocol_registry.raw_bindings
                               for listener in updated)):
                    raise RuntimeError('reload cannot change the listener layout')
                groups = []
                offset = 0
                for listener, (size, expected) in zip(updated, layout):
                    if listener_layout(listener) != expected:
                        raise RuntimeError('reload cannot change the inherited listener configuration')
                    sockets = inherited[offset:offset + size]
                    groups.append((listener, sockets))
                    if isinstance(listener.where, Tcp) and listener.speaks != HTTP:
                        protocol_ports[listener.speaks] = sockets[0].getsockname()[1]
                    offset += size
                acquired = groups
            elif listeners is None:
                inherited = adopt_inherited_sockets()
                if inherited:
                    acquired.append((
                        Listener(_address_of(inherited[0]), tls=self.ssl_context),
                        inherited,
                    ))
                    listeners = None
                else:
                    listeners = [
                        _listener_from_args(port, unix_path, inherited_fd,
                                            self.ssl_context)]

            if not acquired:
                for listener in listeners:
                    acquired.append((listener, self._bind_listener(listener, _cfg)))

            if not replacement:
                self._bind_protocol_sockets(
                    _cfg, acquired=acquired, protocol_ports=protocol_ports)
            _validate_unique_socket_fds(acquired)
            raw_sockets, resolved_port, resolved_unix = self._socket_view(acquired)
        except BaseException:
            close_sockets(
                sock for _listener, socks in acquired for sock in socks)
            raise

        self._listeners = listeners
        self.bound_listeners = acquired
        self.raw_sockets = raw_sockets
        self.port = resolved_port
        self.unix_path = resolved_unix
        self.protocol_ports = protocol_ports

    def _bind_listener(self, listener, _cfg) -> list:
        """Bind one listener and return its sockets."""
        where = listener.where

        if isinstance(where, InheritedFd):
            return [adopt_listening_fd(where.fd)]

        if isinstance(where, Unix):
            sock = create_unix_socket(
                where.path,
                backlog=_cfg.socket_backlog,
                sndbuf=_cfg.socket_sndbuf,
                rcvbuf=_cfg.socket_rcvbuf,
            )
            if sock is None:
                raise RuntimeError(
                    f'Failed to bind AF_UNIX socket on {where.path!r}.')
            return [sock]

        socks = create_configured_sockets(
            where.port, _cfg, reuseport=_cfg.socket_reuseport is True, host=where.host)
        if not socks:
            logger.error(f'Failed to bind port {where.port}. Try another port.')
            raise RuntimeError(
                f'Failed to bind port {where.port} (see log for the OS error, '
                f'e.g. address already in use). Try another port.')
        return socks

    def _publish_socket_view(self) -> None:
        """Expose the bound listeners the way the rest of the server reads them.

        ``raw_sockets`` is every HTTP socket — what the multi-worker master
        hands each worker.  ``port`` / ``unix_path`` describe the first one.
        """
        self.raw_sockets, self.port, self.unix_path = self._socket_view(
            self.bound_listeners)

    @staticmethod
    def _socket_view(bound_listeners):
        raw_sockets = [sock for listener, socks in bound_listeners
                       for sock in socks if listener.speaks == HTTP]
        first = raw_sockets[0] if raw_sockets else None
        sockname = first.getsockname() if first is not None else None
        if isinstance(sockname, (str, bytes)):
            return raw_sockets, None, os.fsdecode(sockname)
        elif sockname is not None:
            return raw_sockets, sockname[1], None
        return raw_sockets, None, None

    def _protocol_listeners(self):
        # Iterate the bindings, not a port-keyed view of them: several may ask
        # for port=0, which a port key would collapse into one listener.
        for binding in self._protocol_registry.raw_bindings.values():
            if binding.port is None:
                continue
            if binding.tls and self.ssl_context is None:
                raise RuntimeError(
                    f'Raw protocol binding {binding.name!r} requires TLS '
                    f'(tls=True) but the server has no certificate configured '
                    f'— pass certfile/keyfile or an ssl_context.')
            tls_context = self._raw_tls_context() if binding.tls else None
            yield Listener(Tcp(binding.port), speaks=binding.name, tls=tls_context)

    def _bind_protocol_sockets(self, _cfg, *, acquired, protocol_ports):
        """Bind each port-bound protocol without SO_REUSEPORT."""
        for listener in self._protocol_listeners():
            port = listener.where.port
            socks = create_configured_sockets(port, _cfg, reuseport=False)
            if not socks:
                raise RuntimeError(
                    f'Failed to bind {listener.speaks!r} on port {port}.')
            # Track the sockets before asking them for metadata: even an
            # unusual getsockname failure must unwind through open_socket's
            # transaction rather than strand the descriptors.
            acquired.append((listener, socks))
            bound_port = socks[0].getsockname()[1]
            protocol_ports[listener.speaks] = bound_port
            logger.info('Protocol %r listening on port %d', listener.speaks, bound_port)

    def close_socket(self):
        cleanup_error = self._close_socket()
        if cleanup_error is not None:
            raise cleanup_error

    def _close_socket(self):
        fallback = list(self.raw_sockets)
        listeners = self._take_bound_listeners()
        sockets = [sock for _listener, group in listeners for sock in group]
        if not sockets:
            sockets = fallback
        return close_sockets(sockets)

    def _take_bound_listeners(self):
        listeners = self.bound_listeners
        self.bound_listeners = []
        self.raw_sockets = []
        self.port = None
        self.unix_path = None
        self.protocol_ports = {}
        return listeners

    async def startup(self):
        """Run the app's lifespan startup; raise ``RuntimeError`` if it fails."""
        self._lifespan_cm = LifespanManager(self.app)
        await self._lifespan_cm.__aenter__()

    async def shutdown(self):
        """Run the app's lifespan shutdown; raise ``RuntimeError`` if it fails.

        Also raises ``RuntimeError`` if ``startup()`` was never called.  After a
        failed ``startup()`` it cleans up quietly, so ``try``/``finally`` is safe.
        """
        if self._lifespan_cm is None:
            raise RuntimeError(
                'Server.shutdown() called without Server.startup(); there is '
                'no lifespan to shut down.')
        await self._lifespan_cm.__aexit__(None, None, None)

    async def run(self, port=80):
        """Run an asyncio socket server with the setting in this object."""
        from .reload_generation import CONTROL_ENV  # noqa: PLC0415

        budget = _AsyncCleanupBudget()
        self._cleanup_budget = budget
        startup_committed = False
        primary = None
        cleanup_error = None
        try:
            if CONTROL_ENV in os.environ:
                raise RuntimeError('reload candidate must run under the reload supervisor')
            if not self.bound_listeners:
                if self.raw_sockets:
                    self.bound_listeners = [
                        (Listener(_address_of(sock), tls=self.ssl_context), [sock])
                        for sock in self.raw_sockets]
                else:
                    self.open_socket(port)

            _validate_unique_socket_fds(self.bound_listeners)

            listening = []
            for listener, socks in self.bound_listeners:
                binding = (None if listener.speaks == HTTP else
                           self._protocol_registry.raw_bindings.get(listener.speaks))
                factory = self.connection_protocol_factory(binding)
                listening += [((factory, listener.tls), sock) for sock in socks]
            for _spec, sock in listening:
                if sock.type != socket.SOCK_STREAM:
                    raise ValueError(f'A Stream Socket was expected, got {sock!r}')

            self._running_servers = []
            logger.info(
                'Bound %d listener(s); accepting when lifespan startup '
                'completes', len(listening))
            try:
                async with LifespanManager(self.app, budget,
                                           abandon_on=self._stopped_event):
                    stage = getattr(self, '_reload_stage', None)
                    if stage is not None:
                        readiness, worker_id = stage
                        await readiness.wait(worker_id, self._stopped_event)
                        if readiness.initial:
                            stage = None
                    if stage is None:
                        self._open_accepting(listening)
                    else:
                        deferred = {sock for listener, socks in self.bound_listeners
                                    if readiness.defers(listener) for sock in socks}
                        self._open_accepting(listening, preserve_listener=True, deferred=deferred)
                        if not self._stopping:
                            readiness.armed(worker_id)
                    startup_committed = True
                    if stage is not None and readiness.has_exclusive:
                        await readiness.wait_exclusive(self._stopped_event)
                        if not self._stopping:
                            for entry in self._running_servers:
                                entry.activate()
                            readiness.armed(worker_id, exclusive=True)
                    try:
                        await self._stopped_event.wait()
                    except KeyboardInterrupt:
                        logger.info('KeyboardInterrupt received — shutting down.')
                    except asyncio.CancelledError:
                        # Cancellation after accepting starts retains the public
                        # run() contract: unwind cleanly instead of propagating.
                        logger.info('Server task cancelled.')
                    except Exception as exc:
                        logger.error('Server error: %s', exc)

                    if self._stopping:
                        await _wait_for_event_ignoring_cancellation(
                            self._stop_done_event)
                        if self._stop_error is not None:
                            raise self._stop_error
            except _StartupAbandoned as abandoned:
                logger.info('%s — leaving without one', abandoned)
                if self._stopping:
                    await _wait_for_event_ignoring_cancellation(
                        self._stop_done_event)
                    if self._stop_error is not None:
                        raise self._stop_error
        except BaseException as exc:
            primary = exc
            if not startup_committed:
                cleanup_error = await self._cancel_connection_tasks(budget)
            raise
        finally:
            try:
                accept_error = await _cancel_tasks(self._accept_gate.close(), budget)
            finally:
                socket_error = self._close_socket()
            cleanup_error = combine_cleanup_errors(
                cleanup_error, accept_error, socket_error)
            if cleanup_error is not None:
                if primary is None:
                    raise cleanup_error
                logger.error('Server cleanup failed: %s', cleanup_error)

        logger.info('Server has been stopped.')

    def _open_accepting(self, listening, backlog: int | None = None, *,
                        preserve_listener: bool = False, deferred=()) -> None:
        if self._stopping:
            return
        af_unix = getattr(socket, 'AF_UNIX', None)
        for _spec, sock in listening:
            if af_unix is not None and sock.family == af_unix:
                _warn_if_unix_queue_full(sock)
        if self._max_connections and isinstance(self._max_connections, DerivedCap):
            fitted = _fit_to_open_descriptors(self._max_connections)
            if fitted < self._max_connections:
                logger.warning(
                    'max_connections lowered from %d to %d: the descriptors '
                    'already open when accepting opens leave no more room',
                    self._max_connections, fitted)
                self._max_connections = fitted
        settings = get_settings()
        self._running_servers = self._accept_gate.arm(
            listening, self._max_connections, backlog or settings.socket_backlog,
            settings.header_deadline,
            closing_timeout=settings.write_timeout or _CLEANUP_TIMEOUT,
            preserve_listener=preserve_listener, deferred=deferred)
        logger.info('connection_limits: service=%d held=%d reserve=%d',
                    self._accept_gate.service_limit, self._accept_gate.held_limit,
                    _REFUSAL_RESERVE if self._max_connections else 0)

    async def stop(self, drain_timeout: float = 8.0) -> None:
        """Stop accepting, then let the connections already being served finish.

        Nothing in flight is cancelled until *drain_timeout* less
        ``min(0.5, drain_timeout / 2)``; then every connection left is aborted,
        its unsent output discarded, and its task cancelled, within the
        deadline.  Keep the budget inside
        ``MultiWorkerServer.shutdown_timeout`` so the drain ends here and not
        in a SIGKILL.
        """
        if self._stopping:
            await self._stop_done_event.wait()
            if self._stop_error is not None:
                raise self._stop_error
            return
        self._stopping = True
        self._drain_timeout = drain_timeout
        budget = getattr(self, '_cleanup_budget', None)
        if budget is None:
            budget = self._cleanup_budget = _AsyncCleanupBudget(drain_timeout)
        budget.start(drain_timeout)

        # Close every listener first, so the drain is over a set that only
        # shrinks.  A failed close must not strand the remaining listeners.
        running_servers = list(getattr(self, '_running_servers', ()))
        connecting = self._accept_gate.close()
        errors = [_close_servers(running_servers)]
        self._stopped_event.set()

        try:
            # A connection still in its TLS handshake has no request to
            # finish; the drain is for the ones being served.
            errors.append(await _cancel_tasks(connecting, budget))
            await self._drain(drain_timeout)
        except asyncio.CancelledError:
            # Listener-close failures were already logged by _close_servers.
            for exc in errors[1:]:
                if exc is not None:
                    logger.error('Server cleanup failed during cancellation',
                                 exc_info=exc)
            raise
        except Exception as exc:
            errors.append(exc)
            logger.exception('Failed to drain connections during shutdown')
        except (KeyboardInterrupt, SystemExit) as exc:
            errors.append(exc)
            raise
        finally:
            cleanup_error = combine_cleanup_errors(*errors)
            self._stop_error = cleanup_error
            self._stop_done_event.set()
        if cleanup_error is not None:
            raise cleanup_error

    async def _drain(self, drain_timeout: float) -> None:
        """Let the connections already being served finish, then cut the rest."""
        pending = [t for t in self._connection_tasks if not t.done()]
        gate = self._accept_gate
        if not pending and not gate._held:
            return
        self._retirement.begin()
        logger.info('Draining %d connection(s), up to %.1fs',
                    gate.held, drain_timeout)
        budget = self._cleanup_budget
        loop = asyncio.get_running_loop()
        graceful_end = loop.time() + max(
            0.0, budget.remaining() - min(_CUT_RESERVE, drain_timeout / 2))
        still = ()
        if pending:
            _done, still = await asyncio.wait(
                pending, timeout=max(0.0, graceful_end - loop.time()))
        # A closed transport keeps its descriptor until its buffer is sent.
        if not still and await gate.released(max(0.0, graceful_end - loop.time())):
            return
        logger.warning(
            '%d connection(s) did not finish within %.1fs — aborting',
            gate.held, drain_timeout)
        gate.abort()
        errors = [await _cancel_tasks(still, budget)]
        if not await gate.released(budget.remaining()):
            errors.append(TimeoutError(
                'aborted connections did not close before the deadline'))
        cleanup_error = combine_cleanup_errors(*errors)
        if cleanup_error is not None:
            raise cleanup_error

    async def _cancel_connection_tasks(self, budget) -> Exception | None:
        return await _cancel_tasks(
            [task for task in self._connection_tasks if not task.done()], budget)

    def wait_for_port(self, timeout: float = 10.0, poll_interval: float = 0.1):
        if self.port is None:
            raise RuntimeError("Server port is not set")

        # A request, not just a connect: the listen socket exists in the parent
        # from before the fork, so only a served response proves that a child's
        # event loop is running.
        import http.client
        deadline = time.time() + timeout
        while True:
            try:
                conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=1)
                conn.request('GET', '/_healthz')
                conn.getresponse()
                conn.close()
                return True
            except http.client.RemoteDisconnected:
                # A TLS listener hanging up on our cleartext request is still
                # a live loop answering.
                return True
            except OSError:
                if time.time() >= deadline:
                    raise TimeoutError(
                        f"Port {self.port} on 127.0.0.1 did not open within {timeout} seconds"
                    )
                time.sleep(poll_interval)

    def close(self):
        logger.info('Server.close() is called.')
        logger.info(self.__dict__)
        self.close_socket()


ASGIServer = Server
