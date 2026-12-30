"""Host a foreign ASGI 3.0 application on BlackBull's server.

[`ASGIApp`][] is the one place the server's native ``Connection`` and send
become an ASGI scope and ASGI event dicts.
"""
import asyncio
import logging
from http import HTTPStatus

from .asgi import _ASGIAppAdapter
from .connection import Connection, disconnected
from .event import EventDispatcher, EventHooks
from .errors import ends_the_task
from .event_aggregator import (emit_scope_end, handler_event, report_failure,
                               request_received_event, told_by_client)
from .headers import _as_response_fields
from .native import NativeResponse, NativeWSMessage, _native_from_asgi, raw_receive
from .request import ClientDisconnected
from .router import _HandledResponseError, _RequestBodyError

logger = logging.getLogger(__name__)
_ERROR_HEADERS = _as_response_fields([(b'content-type', b'text/plain; charset=utf-8')])


class SendAfterDisconnect(OSError):
    """``send()`` after the client went away; ending there is an ordinary close."""


def _blackbull_in(app):
    """The BlackBull app *app* is, or wraps through ``__wrapped__``; else None."""
    from .app import BlackBull  # noqa: PLC0415 — app imports the server
    while app is not None:
        if isinstance(app, BlackBull):
            return app
        app = getattr(app, '__wrapped__', None)
    return None


# _REFUSED: the transport refused a message, so it alone judges what may follow.
_START, _BODY, _TRAILERS, _DONE, _REFUSED = range(5)


class _Exchange:
    """One HTTP request's ASGI channels; ``send`` supervises a foreign app."""

    __slots__ = ('conn', 'scope', '_receive', '_send', '_state', '_trailers', '_gone',
                 '_body_done', '_settled')

    def __init__(self, conn, receive, send) -> None:
        self.conn = conn
        self.scope = conn.to_asgi_scope(force_asgi=True)
        # So ``conn.disconnected`` reads the transport's own peer state.
        if conn._receive is None:
            conn._receive = receive
        self._receive = receive
        self._send = send
        self._state = _START
        self._trailers = False
        self._gone = False
        self._body_done = False
        self._settled: asyncio.Event | None = None

    @property
    def _head_fallback(self) -> bool:
        return getattr(raw_receive(self._receive), '_head_fallback', False) is True

    async def receive(self):
        """After the body, ``http.disconnect`` once the client is gone or
        the response is complete."""
        if self._body_done:
            if self._settled is None:
                self._settled = asyncio.Event()
                if self._gone or self._state == _DONE:
                    self._settled.set()
                else:
                    self._watch_client(self._client_gone)
            await self._settled.wait()
            return {'type': 'http.disconnect'}
        event = await self()
        if event.get('type') == 'http.request' and not event.get('more_body', False):
            self._body_done = True
        return event

    async def __call__(self):
        """The receive channel as relayed, for a BlackBull app as well."""
        event = await self._receive()
        if event.get('type') == 'http.disconnect':
            self._gone = True
        return event

    @property
    def peer_gone(self) -> bool:
        """The transport saw the peer leave; a BlackBull app given this
        channel reads it as ``conn.disconnected``."""
        return getattr(self._receive, 'peer_gone', False) is True

    @property
    def has_body(self) -> bool | None:
        return getattr(self._receive, 'has_body', None)

    @property
    def watch_loss(self):
        return getattr(self._receive, 'watch_loss', None)

    @property
    def _watch_disconnect(self):
        return getattr(self._receive, '_watch_disconnect', None)

    def _watch_client(self, callback):
        channel = self.conn._receive
        watch = getattr(channel, '_watch_disconnect', None) or getattr(channel, 'watch_loss', None)
        if watch is not None:
            watch(callback)

    def _client_gone(self):
        self._gone = True
        self._settle()

    async def relay(self, event):
        """Convert only: a BlackBull app answers for itself, as when served natively."""
        await self._send(_native_from_asgi(event))

    async def send(self, event):
        if self._gone:
            raise SendAfterDisconnect('the client disconnected')
        state = self._next_state(event)
        try:
            await self._send(_native_from_asgi(event))
        except ClientDisconnected:
            self._gone = True
            self._settle()
            raise SendAfterDisconnect('the client disconnected') from None
        except Exception:
            self._state = _REFUSED
            raise
        self._state = state
        if state == _DONE:
            self._settle()

    def _settle(self):
        if self._settled is not None:
            # A client leaving after its whole response has not disconnected.
            self._watch_client(None)
            self._settled.set()

    def _next_state(self, event):
        kind = event.get('type')
        state = self._state
        if state == _REFUSED:
            return state
        if state == _START and kind == 'http.response.start':
            self._trailers = bool(event.get('trailers', False))
            return _BODY
        if state == _BODY and kind == 'http.response.body':
            if event.get('more_body', False):
                return _BODY
            return _TRAILERS if self._trailers else _DONE
        if state == _BODY and kind == 'http.response.pathsend':
            return _TRAILERS if self._trailers else _DONE
        if state == _BODY and kind == 'http.response.push':
            return _BODY
        # Declared trailers may also end the body directly (gRPC trailers-only).
        if (state in (_BODY, _TRAILERS) and self._trailers
                and kind == 'http.response.trailers'):
            return _TRAILERS if event.get('more_trailers', False) else _DONE
        raise RuntimeError(f'unexpected ASGI message {kind!r} at this point '
                           'of the response')

    async def run(self, call, dispatcher):
        """Supervise the app until its response completes.

        An exception that was answered for is raised as a
        ``_HandledResponseError``.  One raised after the response started, or a
        return before it completed, propagates: the transport then ends the
        exchange.
        """
        try:
            await call()
        except BaseException as exc:
            if ends_the_task(exc):
                raise
            if told_by_client(self.conn, exc) or self._gone and isinstance(exc, SendAfterDisconnect):
                return
            if isinstance(exc, _RequestBodyError):
                status = exc.status
            else:
                status = HTTPStatus.INTERNAL_SERVER_ERROR
                await report_failure(dispatcher, self.conn, exc, logger)
            if self._state == _START and not self._gone:
                await self._error_response(status)
            if self._state == _DONE or self._gone:
                raise _HandledResponseError(exc) from exc
            raise
        finally:
            # Even unwaited: a receive() outliving the app must not hang.
            if self._settled is None:
                self._settled = asyncio.Event()
                self._settled.set()
            elif not self._settled.is_set():
                self._settle()
        if self._gone or self._state in (_DONE, _REFUSED):
            return
        try:
            raise RuntimeError('the ASGI application returned without '
                               + ('starting a response' if self._state == _START
                                  else 'completing the response'))
        except RuntimeError as exc:
            await report_failure(dispatcher, self.conn, exc, logger)
            if self._state != _START:
                raise
        await self._error_response(HTTPStatus.INTERNAL_SERVER_ERROR)

    async def _error_response(self, status: HTTPStatus):
        self._state = _DONE
        await self._send(NativeResponse.complete(
            int(status), _ERROR_HEADERS.copy(), status.phrase.encode('ascii')))


class _WebSocketExchange:
    """Translate the ASGI WebSocket channel at the server boundary."""

    def __init__(self, conn, receive, send, state):
        self.scope = conn.to_asgi_scope(force_asgi=True)
        self.scope.pop('method', None)
        self.scope['state'] = state
        self.scope['subprotocols'] = conn.subprotocols
        self.scope['extensions'] = {'websocket.http.response': {}}
        self._receive = receive
        self._send = send
        self._disconnect = None

    async def receive(self):
        if self._disconnect is not None:
            return self._disconnect
        event = await self._receive()
        if event['type'] == 'websocket.disconnect':
            self._disconnect = event
        return event

    async def send(self, event):
        if self._disconnect is not None:
            raise SendAfterDisconnect('the WebSocket exchange has ended')
        kind = event.get('type')
        if kind == 'websocket.accept':
            native = NativeWSMessage.accept(event.get('subprotocol'), event.get('headers'))
        elif kind == 'websocket.send':
            text, data = event.get('text'), event.get('bytes')
            if (text is None) == (data is None):
                raise ValueError('websocket.send requires exactly one of text and bytes')
            native = (NativeWSMessage.text_message(text) if text is not None
                      else NativeWSMessage.binary_message(data))
        elif kind == 'websocket.close':
            native = NativeWSMessage.close(event.get('code', 1000), event.get('reason', ''))
        elif kind in ('websocket.http.response.start', 'websocket.http.response.body'):
            native = _native_from_asgi({**event, 'type': kind.removeprefix('websocket.')})
        else:
            raise RuntimeError(f'unexpected ASGI WebSocket message {kind!r}')
        try:
            await self._send(native)
        except ClientDisconnected:
            self._disconnect = {'type': 'websocket.disconnect', 'code': 1006}
            raise SendAfterDisconnect('the client disconnected') from None
        if kind == 'websocket.close' or (kind == 'websocket.http.response.body'
                                         and not native.more_body):
            self._disconnect = {'type': 'websocket.disconnect', 'code': 1005}


async def _ask(task, inbox, outbox, phase):
    """Send ``lifespan.<phase>``; the app's answer, or None once *task* ended without one."""
    inbox.put_nowait({'type': f'lifespan.{phase}'})
    getter = asyncio.ensure_future(outbox.get())
    try:
        await asyncio.wait({getter, task}, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        task.cancel()
        raise
    finally:
        if not getter.done():
            getter.cancel()
    return getter.result() if getter.done() and not getter.cancelled() else None


def _refusal(answer, phase) -> RuntimeError | None:
    """The failure *answer* to ``lifespan.<phase>`` reports; None for ``.complete``."""
    kind = answer.get('type')
    if kind == f'lifespan.{phase}.complete':
        return None
    if kind == f'lifespan.{phase}.failed':
        return RuntimeError(answer.get('message') or 'no message')
    return RuntimeError(f'unexpected {kind!r} answering lifespan.{phase}')


async def _reclaim(task) -> None:
    from .server.server import _CLEANUP_TIMEOUT  # noqa: PLC0415 — server imports us
    if not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=_CLEANUP_TIMEOUT)
        if not task.done():
            logger.error('ASGI lifespan task ignored cancellation; leaving it running')


class ASGIApp(EventHooks, _ASGIAppAdapter):
    """Serve the ASGI 3.0 application *app* as a native BlackBull callable.

    Construct it directly to register listeners with ``on``/``intercept``.
    Around a BlackBull app (also via ``__wrapped__``) it only converts; that
    app fires its own events and errors as when served natively.

    The server runs *app*'s lifespan unless ``lifespan=False``.  An app that
    ends without answering ``lifespan.startup``, or raises before its first
    ``receive()``, is served without one.  Each request's ``scope['state']``
    is a shallow copy of the lifespan state.

    ``mounted=True`` reserves the adapter for ``BlackBull.mount``; that host
    owns its events and lifespan. Placement cannot change after construction.

    """

    def __new__(cls, app, *, lifespan: bool = True, mounted: bool = False):
        if cls is ASGIApp and mounted:
            return super().__new__(_MountedASGIApp)
        return super().__new__(cls)

    @property
    def available_ws_protocols(self) -> list[bytes]:
        """The wrapped BlackBull app's WebSocket subprotocols, else none."""
        return self._inner.available_ws_protocols if self._inner is not None else []

    def __init__(self, app, *, lifespan: bool = True, mounted: bool = False) -> None:
        self.app = app
        self._mounted = mounted
        self._mount_owner = None
        self._lifespan = lifespan
        self._lifespan_state: dict = {}
        self._lifespan_task: asyncio.Task | None = None
        inner = _blackbull_in(app)
        if mounted and inner is not None:
            raise TypeError('a mounted ASGIApp requires a foreign ASGI application')
        self._inner = inner
        self._dispatcher = inner._dispatcher if inner is not None else EventDispatcher()

    def _mount_handler(self, prefix):
        async def mounted(conn, receive, send):
            if conn.type == 'websocket':
                await send(NativeWSMessage.close())
                return
            exchange = _Exchange(conn, raw_receive(receive), send)
            exchange.scope['root_path'] = conn.root_path.rstrip('/') + prefix
            exchange.scope['method'] = conn.state.get('_original_method', conn.method)
            exchange.scope['state'] = self._lifespan_state.copy()
            try:
                await exchange.run(
                    lambda: self.app(exchange.scope, exchange.receive, exchange.send),
                    self._mount_owner._dispatcher)
            except BaseException as exc:
                if ends_the_task(exc) or isinstance(exc, _HandledResponseError):
                    raise
                raise _HandledResponseError(exc, abort=True) from exc
            self._mount_owner._forget_failure(conn)     # a return without a response
        return mounted

    async def _lifespan_startup(self) -> None:
        if not self._lifespan or self._lifespan_task is not None:
            return
        if self._inner is self.app:
            # A BlackBull app runs its own lifespan, as when served natively.
            await self.app._lifespan_startup()
            return
        state: dict = {}
        inbox: asyncio.Queue = asyncio.Queue()
        outbox: asyncio.Queue = asyncio.Queue()
        read = False

        async def receive():
            nonlocal read
            read = True
            return await inbox.get()

        scope = {'type': 'lifespan', 'asgi': {'version': '3.0', 'spec_version': '2.0'},
                 'state': state}
        task = asyncio.ensure_future(self.app(scope, receive, outbox.put))
        answer = await _ask(task, inbox, outbox, 'startup')
        if answer is None:
            failure = None if task.cancelled() else task.exception()
            if read and task.cancelled():
                raise RuntimeError('the lifespan task was cancelled during startup')
            if read and failure is not None:
                raise failure
            logger.info('ASGI lifespan protocol appears unsupported by %r; '
                        'serving without it', self.app)
            return
        error = _refusal(answer, 'startup')
        if error is not None:
            await _reclaim(task)
            raise error
        self._lifespan_state = state
        self._lifespan_task = task
        self._lifespan_queues = inbox, outbox
        task.add_done_callback(self._lifespan_ended)

    def _lifespan_ended(self, task) -> None:
        # Report lifespan death while serving, not only at shutdown.
        if (task is self._lifespan_task and not task.cancelled()
                and task.exception() is not None):
            logger.error('Lifespan task failed after startup: %r',
                         task.exception(), exc_info=task.exception())

    async def _lifespan_shutdown(self) -> None:
        if self._lifespan and self._inner is self.app:
            await self.app._lifespan_shutdown()
            return
        task = self._lifespan_task
        if task is None:
            return
        self._lifespan_task = None
        answer = None if task.done() else await _ask(task, *self._lifespan_queues, 'shutdown')
        await _reclaim(task)
        if answer is not None and (error := _refusal(answer, 'shutdown')) is not None:
            raise error
        if task.done() and not task.cancelled() and task.exception() is not None:
            raise task.exception()

    async def __call__(self, conn, receive, send):
        if not isinstance(conn, Connection):
            raise TypeError('ASGIApp is a native callable: serve it with blackbull.Server, '
                            'not from an ASGI host')
        if conn.type == 'websocket':
            await self._serve_websocket(conn, receive, send)
            return
        exchange = _Exchange(conn, receive, send)
        if self._inner is not None:
            await self.app(exchange.scope, exchange, exchange.relay)
            return
        await self._serve(conn, exchange)

    async def _serve_websocket(self, conn, receive, send):
        state = self._lifespan_state.copy() if self._inner is None else conn.state
        exchange = _WebSocketExchange(conn, receive, send, state)
        try:
            await self.app(exchange.scope, exchange.receive, exchange.send)
        except SendAfterDisconnect:
            pass
        except BaseException as exc:
            if self._inner is None:
                await emit_scope_end(self._dispatcher, conn, exc, completed=False)
            raise
        if self._inner is None:
            await emit_scope_end(self._dispatcher, conn, None, completed=False)

    async def _serve(self, conn, exchange):
        dispatcher = self._dispatcher
        app = self.app
        called = False
        exchange.scope['method'] = conn.state.get('_original_method', conn.method)
        exchange.scope['state'] = self._lifespan_state.copy()

        async def call():
            nonlocal called
            if dispatcher.has_listeners('request_received'):
                await dispatcher.emit(request_received_event(conn))
            if dispatcher.has_listeners('before_handler'):
                await dispatcher.emit(handler_event('before_handler', conn, app))
            called = True
            await app(exchange.scope, exchange.receive, exchange.send)

        # A failure is held only by its except clause: its traceback holds this frame.
        try:
            await exchange.run(call, dispatcher)
        except _HandledResponseError as handled:
            await self._ended(conn, called, handled.error)
        except BaseException as exc:
            await self._ended(conn, called, exc)
            raise
        else:
            try:
                if called and dispatcher.has_listeners('after_handler'):
                    await dispatcher.emit(handler_event('after_handler', conn, app, None))
            finally:
                await emit_scope_end(dispatcher, conn, None, completed=True,
                                     disconnected=disconnected(conn))
        conn.state.pop('error_exception', None)

    async def _ended(self, conn, called: bool, exc: BaseException | None) -> None:
        """Tell that the request is over; the app was *called*, and *exc* came out."""
        dispatcher = self._dispatcher
        try:
            if called and dispatcher.has_listeners('after_handler'):
                await dispatcher.emit(handler_event('after_handler', conn, self.app, exc))
        finally:
            await emit_scope_end(dispatcher, conn, exc, completed=True,
                                 disconnected=disconnected(conn))


class _MountedASGIApp(ASGIApp):
    async def __call__(self, conn, receive, send):
        raise TypeError('a mounted ASGIApp must be registered with BlackBull.mount')

    async def _lifespan_startup(self) -> None:
        if self._mount_owner is None:
            raise RuntimeError('a mounted ASGIApp requires a host via BlackBull.mount')
        await super()._lifespan_startup()
