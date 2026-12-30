"""BlackBull application object — the user-facing ASGI 3.0 entry point.

``RouteGroup`` and the default error handler live here rather than in the
modules they belong to: importing them from there would close an import cycle
back to this one.
"""
import functools
import json
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, NoReturn
from http import HTTPStatus, HTTPMethod
from pathlib import Path
import asyncio
import re
import traceback

import logging
from .event import Event, EventDispatcher, EventHooks
from .errors import ends_the_task
from .event_aggregator import (client_given_up, cut_of, emit_error, emit_scope_end, handler_event, report_failure,
                               request_received_event, told_by_client)
from .utils import Scheme, is_client_error, is_server_error
from .env import Environment, get_settings
from .validation import ValidationError
from .router import HEAD_OR_GET, Router, RouteInfo, ErrorRouter, MethodNotApplicable, PathNotRegistered, ConfigurationError, HTTPException, has_middleware_param, _AllMethods, _HandledResponseError, _RequestBodyError
from .request import ClientDisconnected, OneReader
from .connection import (Connection, bind_receive_channel, disconnected, refuse_scope,
                         CONNECTION_STASH_KEY)
from .protocol.field_grammar import FieldError, media_type
from .native import (ASGISend, DictReceive, NativeSend, ReceiveChannel, _inject_response_headers,
                     asgi_send_boundary)
from .response import _emit_response, wrap_native_send
from .asgi import ASGIEvent, ASGISendCallable, _ASGIAppAdapter
from .config import AppConfig
from .logger import debug_gate  # noqa: E402
from .server.protocol_registry import RawBinding
from .websocket import WebSocketDisconnect

logger = logging.getLogger(__name__)
_DEBUG = debug_gate(logger)

#: Value-to-member lookups without ``Enum.__call__``'s two Python frames; see
#: ``_PSEUDO_BY_BYTES`` in ``blackbull/protocol/frame_types.py``.
_METHOD_BY_VALUE: dict[str, HTTPMethod] = {m.value: m for m in HTTPMethod}
_IMPLICIT_HEAD = (HTTPMethod.HEAD,)

#: The events that end a request, and those plus the one that ends any scope.
_REQUEST_END_EVENTS = frozenset({'request_completed', 'request_disconnected'})
_SCOPE_END_EVENTS = _REQUEST_END_EVENTS | {'scope_completed'}

#: The handler-boundary adapter, the innermost wrap of every HTTP send.
_wrap_send_native = wrap_native_send


def _raise_failure(exc: BaseException) -> NoReturn:
    """Raise *exc*, but not as if the caller had been cancelled when only a task
    that a hook awaited was."""
    if isinstance(exc, asyncio.CancelledError) and not ends_the_task(exc):
        raise RuntimeError('a hook awaited a cancelled task') from exc
    raise exc


def _convert_sends(chain, conn, receive, send):
    """Let a global middleware send what a handler may, a ``Response`` included."""
    return chain(conn, receive, _wrap_send_native(send, conn) if conn.type == 'http' else send)


class _WarmBody:
    """``warm_request``'s receive channel: *body* once, as a native chunk or,
    to a deprecated ``receive()`` reader, as one ``http.request``; then the
    client has left."""

    __slots__ = ('_body', '_read', 'has_body')

    def __init__(self, body: bytes) -> None:
        self._body: bytes | None = body or None
        self._read = False
        self.has_body = bool(body)

    async def next_chunk(self) -> bytes | None:
        body, self._body, self._read = self._body, None, True
        return body

    async def __call__(self) -> dict:
        if self._read:
            return {'type': 'http.disconnect'}
        return {'type': 'http.request', 'body': await self.next_chunk() or b'',
                'more_body': False}


class _MountedConnection(Connection):
    """Route locally but pass the host's full path to nested ASGI apps."""

    __slots__ = ('_host_path',)

    @classmethod
    def from_scope(cls, scope, receive=None):
        root = scope['root_path'].rstrip('/')
        path = scope.get('path', '')
        if not root or (path != root and not path.startswith(root + '/')):
            return Connection.from_scope(scope, receive)
        conn = super().from_scope(scope, receive)
        conn._host_path = path
        conn.path = path[len(root):] or '/'
        return conn

    def as_scope(self):
        scope = super().as_scope()
        scope['path'] = self._host_path
        return scope


class _HostBody(OneReader):
    """An external host's ASGI ``receive`` as a native body channel.

    A deprecated ``receive()`` reader still gets the host's dicts.  An
    ``http.disconnect`` before the body ends is the client leaving; after it,
    the spec also sends one once the response is out, so it is not.
    """

    def __init__(self, receive, send: ASGISend) -> None:
        self._receive = receive
        self._send = send
        self._done = False
        self._left = False

    @property
    def peer_gone(self) -> bool:
        # A relayed native channel (BB_FORCE_ASGI_SCOPE) knows more than its dicts say.
        return (self._left or self._send.peer_gone
                or getattr(self._receive, 'peer_gone', False) is True)

    @property
    def has_body(self) -> bool | None:
        return getattr(self._receive, 'has_body', None)

    @property
    def watch_loss(self):
        return getattr(self._receive, 'watch_loss', None)

    @property
    def _watch_disconnect(self):
        return getattr(self._receive, '_watch_disconnect', None)

    @property
    def _head_fallback(self) -> bool:
        return getattr(self._receive, '_head_fallback', False) is True

    async def next_chunk(self) -> bytes | None:
        while True:
            if self._done:
                return None
            if self._left:
                raise ClientDisconnected()
            if not self._reading:
                break
            await self._next_turn()
        self._reading = True
        try:
            event = await self._receive()
        finally:
            self._reading = False
            self._pass_turn()
        if event.get('type') == ASGIEvent.HTTP_DISCONNECT:
            self._left = True
            raise ClientDisconnected()
        body = event.get('body', b'')
        if event.get('more_body', False):
            return body
        self._done = True
        return body or None

    async def __call__(self):
        if self._left:
            return {'type': ASGIEvent.HTTP_DISCONNECT}
        event = await self._receive()
        kind = event.get('type')
        if kind == ASGIEvent.HTTP_DISCONNECT:
            if not self._done:
                self._left = True
        elif kind == ASGIEvent.HTTP_REQUEST and not event.get('more_body', False):
            self._done = True
        return event


def _wants_html(conn) -> bool:
    """True when the request's Accept lists an HTML media range."""
    accept = conn.headers.get_combined(b'accept') or b''
    return any(media_type(r) in (b'text/html', b'application/xhtml+xml')
               for r in accept.split(b','))


def _local_peer(conn) -> bool:
    """True when the transport peer is loopback and relays for nobody.

    The host is the canonical text ``getpeername`` gives; ``'testclient'`` is
    the in-process test clients' synthesised peer, which no socket reports.
    """
    if not conn.client or b'forwarded' in conn.headers or b'x-forwarded-for' in conn.headers:
        return False
    host = conn.client[0]
    return host in ('::1', 'testclient') or host.startswith(('127.', '::ffff:127.'))


def _render_error_html(status, exc, tb_text: str | None, conn) -> bytes:
    """Build the DEV-mode HTML error page.  Traceback only when exc is set."""
    from html import escape
    method = escape(conn.method or '')
    path = escape(conn.path or '')
    title = f"{int(status)} {status.phrase}"
    tb_block = (
        f"<pre>{escape(tb_text)}</pre>" if tb_text else ''
    )
    exc_line = (
        f"<p><strong>{escape(type(exc).__name__)}</strong>: {escape(str(exc))}</p>"
        if exc is not None else ''
    )
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f'<title>{escape(title)}</title>'
        '<style>'
        'body{font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;'
        'margin:2em;color:#222;background:#fafafa}'
        'h1{color:#c00;border-bottom:1px solid #ccc;padding-bottom:.3em}'
        'pre{background:#fff;border:1px solid #ddd;padding:1em;overflow:auto;'
        'font-size:13px;line-height:1.4}'
        '.req{color:#666;font-size:13px}'
        '</style></head><body>'
        f'<h1>{escape(title)}</h1>'
        f'<p class="req">{method} {path}</p>'
        f'{exc_line}{tb_block}'
        '</body></html>'
    ).encode()


async def _default_error_handler(conn, receive, send):  # noqa: ARG001
    """Fallback error handler registered on every status at construction.

    Reads ``error_status`` / ``error_exception`` / ``allowed_methods`` off
    ``conn.state`` and renders per ``BLACKBULL_ENV``, the peer and ``Accept``.  The
    dev/prod matrix, and why a 4xx [`HTTPException`][] keeps its detail
    line but not its traceback, are in ``docs/guide/error-handling.md``.
    """
    state = conn.state
    status = state.get('error_status', HTTPStatus.INTERNAL_SERVER_ERROR)
    exc = state.get('error_exception')
    allowed = state.get('allowed_methods', ())

    show_detail = (exc is not None and get_settings().env == Environment.DEVELOPMENT
                   and _local_peer(conn))
    html_ok = _wants_html(conn)

    headers = []
    if allowed:
        headers.append((b'allow', ', '.join(allowed).upper().encode()))
    if isinstance(exc, ValidationError):
        body = json.dumps({'errors': exc.errors}).encode()
        headers += [(b'content-type', b'application/json'),
                    (b'content-length', str(len(body)).encode())]
        await _emit_response(send, body, status, headers)
        return

    tb_text = None
    if show_detail:
        if not (isinstance(exc, HTTPException) and is_client_error(exc.status)):
            tb_text = ''.join(
                traceback.format_exception(type(exc), exc, exc.__traceback__))

    if html_ok:
        body = _render_error_html(status, exc if show_detail else None,
                                  tb_text, conn)
        headers.append((b'content-type', b'text/html; charset=utf-8'))
    else:
        lines = [f"{status} {status.phrase}"]
        if show_detail:
            lines.append(f"{type(exc).__name__}: {exc}")
            if tb_text:
                lines.append('')
                lines.append(tb_text.rstrip())
        body = '\n'.join(lines).encode()
        headers.append((b'content-type', b'text/plain; charset=utf-8'))

    headers.append((b'content-length', str(len(body)).encode()))
    await _emit_response(send, body, status, headers)


class RouteGroup:
    """A subset of routes that share a common middleware prefix.

    Obtain via ``app.group(middlewares=[...])``.  Every route registered
    through the group automatically prepends the group middlewares before
    any per-route middlewares.
    """
    def __init__(self, app: 'BlackBull', middlewares):
        self._app = app
        self._group_mw = list(middlewares)

    def route(self, methods: str | HTTPMethod | Iterable[str | HTTPMethod] = [HTTPMethod.GET],
              path: str | re.Pattern = '/', scheme: Scheme | Iterable[Scheme] = Scheme.http,
              middlewares: list = [], name: str | None = None,
              accept_query: Iterable[str] | None = None,
              response_model: Any = None,
              status: int | None = None):
        """Register a route on this group, prepending the group middlewares.

        Same parameters as [`BlackBull.route`][BlackBull.route].  ``accept_query`` is the
        RFC 10008 list of request **media types** the route accepts (the
        ``Accept-Query`` response header + Content-Type enforcement) — it is a
        content-negotiation policy, **not** a switch for the QUERY *method*
        (a method is accepted purely by listing it in ``methods``).
        """
        return self._app.route(
            methods=methods,
            path=path,
            scheme=scheme,
            middlewares=self._group_mw + list(middlewares),
            name=name,
            accept_query=accept_query,
            response_model=response_model,
            status=status,
        )


class BlackBull(EventHooks):
    """The application: a router, its error handlers, and the ASGI callable.

    Register routes with [`route`][blackbull.app.BlackBull.route], or with [`group`][blackbull.app.BlackBull.group] when several
    should share a middleware prefix; global middleware with [`use`][blackbull.app.BlackBull.use];
    lifecycle hooks with [`on_startup`][blackbull.app.BlackBull.on_startup], [`on_shutdown`][blackbull.app.BlackBull.on_shutdown] and
    [`on_warmup`][blackbull.app.BlackBull.on_warmup].  [`run`][blackbull.app.BlackBull.run] serves the app on BlackBull's own server,
    and the instance is itself a plain ASGI 3.0 callable, so an external host
    can drive it instead.

    Protocols other than HTTP and WebSocket attach through
    [`add_extension`][blackbull.app.BlackBull.add_extension] or [`register_protocol_handler`][blackbull.app.BlackBull.register_protocol_handler]; nothing here
    is added by subclassing.

    Attributes:
        extensions: Installed extensions by name.  The Extensions guide says
            what an extension puts there and how to reach it.
    """

    def __init__(self,
                 loop: asyncio.AbstractEventLoop | None = None,
                 observer_shutdown_timeout: float = 5.0,
                 trusted_proxies: list[str] | str | None = None,
                 config: AppConfig | None = None,
                 cache_max: int | None = None,
                 asgi: bool = False,
                 ):
        """Build an application.

        Args:
            loop: Event loop to bind to.  Left unset,
                [`loop`][blackbull.app.BlackBull.loop] picks up the running
                loop once there is one.
            observer_shutdown_timeout: Seconds to wait at shutdown for
                detached ``@app.on`` observers to finish.
            trusted_proxies: Addresses or CIDRs whose forwarded headers are
                honoured; installs
                [`TrustedProxy`][blackbull.middleware.proxy.TrustedProxy].
            config: Deploy settings [`run`][blackbull.app.BlackBull.run]
                falls back to.  The Configuration guide gives the resolution
                order.
            cache_max: Route-resolution cache size.  ``None`` keeps the
                router's own default.
            asgi: Mark the app as driven by an external ASGI host, so
                [`__call__`][blackbull.app.BlackBull.__call__] converts at the
                boundary in both directions.
        """
        self._asgi = asgi
        #: Read by the server's actors: on the native lane a dict reaching a
        #: sender came from this app's code (BBD010).
        self._warns_native_dicts = not asgi
        self._config = config
        self._router = Router() if cache_max is None else Router(cache_max=cache_max)
        self._logger = logger
        self._error_router = ErrorRouter(default=_default_error_handler)

        self._dispatcher = EventDispatcher(shutdown_timeout=observer_shutdown_timeout)
        self._loop = loop
        self._wsprotocols = None
        self._global_middlewares: list = []
        self._static_roots: list[tuple[str, Path]] = []
        self._chain = None
        self._wraps_receive: frozenset[str] = frozenset()

        self._warmup_hooks: list = []
        self.extensions: dict[str, object] = {}

        # Built on the first registration, so an HTTP-only app allocates no
        # registry and binds no extra listener.
        self._protocol_registry = None

        self._grpc_registry = None
        #: The HTTP-carried protocol selector enable_grpc installs; see _dispatch.
        self._http_protocol = None

        if trusted_proxies is not None:
            from .middleware.proxy import TrustedProxy  # noqa: PLC0415
            self.use(TrustedProxy(trusted_proxies))

    @property
    def loop(self):
        """The bound event loop, or ``None`` when none is running yet.

        Read from synchronous setup code this answers ``None`` rather than
        raising, so a caller that does not need a loop still works; asyncio
        supplies one once the coroutines run.
        """
        if self._loop is None or self._loop.is_closed():
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                return None
        return self._loop

    @property
    def dependency_overrides(self) -> dict:
        """Provider → replacement for every ``Depends`` of it, read per request.

        A testing or staging seam, not a runtime switch; mutate it, as it
        cannot be rebound.
        """
        return self._router._dependency_overrides

    @property
    def available_ws_protocols(self) -> list[bytes]:
        """WebSocket subprotocols this app offers, as bytes.

        Assigning a list of ``str`` encodes each entry.
        """
        return self._wsprotocols or []

    @available_ws_protocols.setter
    def available_ws_protocols(self, value: list) -> None:
        self._wsprotocols = [
            v.encode() if isinstance(v, str) else v for v in value
        ]

    def on_startup(self, fn: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        """Register a zero-argument coroutine; return it unchanged.

        Run in registration order before startup.complete. An exception aborts
        remaining hooks and withholds the acknowledgement.
        """
        return self._on_lifecycle_event('app_startup', fn)

    def _on_lifecycle_event(self, event_name: str,
                            fn: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        """Register *fn* as a zero-argument interceptor for *event_name*."""
        async def _adapter(_event: Event) -> None:
            await fn()
        self._dispatcher.intercept(event_name, _adapter)
        return fn

    def on_shutdown(self, fn: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        """Register a zero-argument coroutine; return it unchanged.

        Run in registration order before shutdown.complete. An exception aborts
        remaining hooks.
        """
        return self._on_lifecycle_event('app_shutdown', fn)

    def on_warmup(self, fn: Callable[['BlackBull'], Awaitable[None]]
                  ) -> Callable[['BlackBull'], Awaitable[None]]:
        """Register a coroutine to warm the app **before it binds or forks**.

        The hook runs once in the master, before the listening socket is
        created and before workers fork; [`on_startup`][blackbull.app.BlackBull.on_startup] runs per worker,
        after both.  In single-worker mode the one process is warmed before it
        binds.

        Hooks receive the ``app`` and must do **pure warming only** — drive hot
        code paths, prime codecs/TLS — and acquire **no** per-worker resources
        (DB pools, sockets, live connections); those belong in
        [`on_startup`][blackbull.app.BlackBull.on_startup].  Use [`warm_request`][] to exercise the ASGI
        dispatch/handler path in-process, and
        [`blackbull.server.warmup.warm_tls`][blackbull.server.warmup.warm_tls] to prime the TLS handshake.

        Warm-up is best-effort: a hook's exception is logged and swallowed
        (the master degrades to a cold start), and total warm-up time is capped
        by ``BB_WARMUP_BUDGET_S`` (default 60 s).  Multiple hooks run in
        registration order.  The Workers deployment page shows a hook and
        explains what makes a warmed master's heap survive the fork.
        """
        self._warmup_hooks.append(fn)
        return fn

    async def warm_request(self, conn: Connection, *, body: bytes = b'', n: int = 1
                           ) -> None:
        """Invoke the native app n times without sockets, discarding output.

        Each iteration copies conn with independent body/state/receive bindings.
        The synthetic receive yields body once. Intended for on_warmup hooks.
        """
        async def _send(_event) -> None:
            pass

        for _ in range(n):
            fresh = Connection(
                method=conn.method, path=conn.path, raw_path=conn.raw_path,
                headers=conn.headers, query_string=conn.query_string,
                http_version=conn.http_version, scheme=conn.scheme, type=conn.type,
                client=conn.client, server=conn.server, root_path=conn.root_path,
                state=conn.state.copy(), extensions=conn.extensions,
            )
            channel = _WarmBody(body)
            bind_receive_channel(fresh, channel)
            await self(fresh, channel, _send)

    async def _lifespan_startup(self) -> None:
        """Validate middleware and routes, then fire ``app_startup``; raise, logged, on failure."""
        if _DEBUG:
            self._logger.debug('lifespan startup')
        mw_errors = [
            f"Global middleware {mw!r} has no 'call_next' parameter"
            for mw in self._global_middlewares
            if not has_middleware_param(mw)
        ]
        if mw_errors:
            exc = ConfigurationError('\n'.join(mw_errors))
            self._logger.error('Middleware configuration error:\n%s', exc)
            raise exc
        try:
            self._router.validate()
        except ConfigurationError as exc:
            self._logger.error('Route configuration error:\n%s', exc)
            raise
        try:
            await self._dispatcher.emit(Event('app_startup'))
        except (Exception, asyncio.CancelledError) as exc:
            self._logger.error('app_startup hook failed:\n%s', traceback.format_exc())
            await self._rollback_mounted_lifespans()
            _raise_failure(exc)

    async def _rollback_mounted_lifespans(self) -> None:
        for adapter in reversed(getattr(self, '_mounted_asgi_apps', ())):
            try:
                await adapter._lifespan_shutdown()
            except (Exception, asyncio.CancelledError):
                self._logger.error('Mounted lifespan rollback failed', exc_info=True)

    async def _lifespan_shutdown(self) -> None:
        """Fire ``app_shutdown`` and close the dispatcher; raise, logged, on failure."""
        if _DEBUG:
            self._logger.debug('lifespan shutdown')
        try:
            try:
                await self._dispatcher.emit(Event('app_shutdown'))
            finally:
                await self._dispatcher.aclose()
        except (Exception, asyncio.CancelledError) as exc:
            self._logger.error('app_shutdown hook failed:\n%s', traceback.format_exc())
            await self._rollback_mounted_lifespans()
            _raise_failure(exc)

    async def _handle_lifespan(self, receive, send):
        """The ASGI lifespan protocol over the native hooks, for an external host."""
        while True:
            event = await receive()
            if event['type'] == 'lifespan.startup':
                try:
                    await self._lifespan_startup()
                except Exception as exc:
                    # Answer, don't unwind: .failed is the signal hosts act on.
                    await send({'type': 'lifespan.startup.failed', 'message': str(exc)})
                    return
                await send({'type': 'lifespan.startup.complete'})
            elif event['type'] == 'lifespan.shutdown':
                try:
                    await self._lifespan_shutdown()
                except Exception as exc:
                    await send({'type': 'lifespan.shutdown.failed', 'message': str(exc)})
                    return
                await send({'type': 'lifespan.shutdown.complete'})
                return

    async def _dispatch(self, conn, receive: ReceiveChannel | None,
                        send: NativeSend):
        """Emit request_received/before_handler/after_handler while dispatching.

        BlackBull.__call__ emits request_completed after the global middleware chain;
        keep this boundary so external ASGI hosts get the same lifecycle.
        """
        if _DEBUG:
            self._logger.debug((conn, receive, send))

        # WebSocket has its own lifecycle events, so it returns before the HTTP
        # request_received emit and the handler events below.
        if conn.type == 'websocket':
            path = conn.path
            try:
                function = self._router[(path, HTTPMethod.GET, Scheme.websocket)]
            except (MethodNotApplicable, PathNotRegistered):
                self._logger.warning('No websocket handler registered for %s', path)
                return
            try:
                await function(conn, receive, send)
            except WebSocketDisconnect:
                if not conn.disconnected:       # of another WebSocket, such as an upstream
                    raise
            return

        if conn.type != 'http':
            self._logger.error(f'Invalid scheme ({conn.type}) is requested.')
            raise Exception('Invalid scheme is requested.')

        dispatcher = self._dispatcher
        if dispatcher.has_listeners('request_received'):
            await dispatcher.emit(request_received_event(conn))

        # An HTTP-carried protocol enable_* installed (gRPC) takes the request
        # before the router, mounts included; None until one is enabled.
        select = self._http_protocol
        if select is not None:
            handler = select(conn)
            if handler is not None:
                await self._handle(conn, receive, send, handler, False)
                return

        # RFC 9110 §9.1: methods are case-sensitive; preserve unknown tokens as str.
        method = _METHOD_BY_VALUE.get(conn.method, conn.method)
        if self._router.answers_head and '_original_method' in conn.state and method is HTTPMethod.GET:
            method = HEAD_OR_GET

        path = conn.path
        if _DEBUG:
            self._logger.debug(path)

        try:
            function = self._router[(path, method, Scheme.http)]
        except (MethodNotApplicable, PathNotRegistered) as miss:
            await self._answer_miss(conn, receive, _wrap_send_native(send, conn), path, method, miss)
            return

        # Per-route hooks, applied uniformly: this block names no method and no
        # feature.  ``accept_query`` (RFC 10008) is the only producer, and its
        # QUERY-specific logic lives inside the guard, not here.
        resp_headers = getattr(function, '_bb_response_headers', None)
        if resp_headers is not None:
            # Guard errors (e.g. 415) must carry the route's headers too.
            send = _inject_response_headers(send, resp_headers)
        send = _wrap_send_native(send, conn)
        guard = getattr(function, '_bb_request_guard', None)
        if guard is not None:
            try:
                guard(conn)
            except HTTPException as e:
                # Rejected before the handler: no handler lifecycle events.
                self._logger.info('%s on %s %s: %s', int(e.status),
                                  conn.method, path, e.detail or e)
                conn.state.update({
                    'error_status': e.status,
                    'error_exception': e,
                })
                handler = self._error_router.resolve(type(e), e.status)
                if handler is not None:
                    await handler(conn, receive, send)
                return

        await self._handle(conn, receive, send, function)

    async def _handle(self, conn, receive, send, function, routes_errors: bool = True):
        """Run the request's one handler between ``before_handler`` and ``after_handler``.

        The application layer is the only emitter of these events, for routes
        and for an HTTP-carried protocol alike.  ``after_handler`` reports what
        the handler raised, cancellation included.  A route's failure goes on
        to the error handlers; with *routes_errors* false the handler answers
        its own failures (gRPC status), so they propagate.
        """
        dispatcher = self._dispatcher
        try:
            if dispatcher.has_listeners('before_handler'):
                await dispatcher.emit(handler_event('before_handler', conn, function))
            await function(conn, receive, send)
        except BaseException as e:
            handled = isinstance(e, _HandledResponseError)
            routed = routes_errors and not handled and not ends_the_task(e)
            # Reported before after_handler, whose interceptor may raise.
            left = routed and told_by_client(conn, e)
            if routed and not left:
                await self._report(conn, e)
            if dispatcher.has_listeners('after_handler'):
                await dispatcher.emit(handler_event('after_handler', conn, function,
                                                    e.error if handled else e))
            if left:
                return
            if not routed:
                if not handled:
                    raise
                if e.abort:
                    raise e.error
                self._forget_failure(conn)
                return
            answer = self._error_handler(conn, e)
        else:
            if not routes_errors and conn.state.get('error_exception') is not None:
                # The protocol has logged and answered it.
                await emit_error(self._dispatcher, conn, conn.state['error_exception'])
                self._forget_failure(conn)
            if dispatcher.has_listeners('after_handler'):
                await dispatcher.emit(handler_event('after_handler', conn, function, None))
            return

        cut = cut_of(conn)
        try:
            await answer(conn, receive, send)
        except _RequestBodyError:
            # It read the body that had failed: the default answer goes out.
            await _default_error_handler(conn, receive, send)
        except Exception as failure:
            if failure is not cut:      # else it only found the response cut before
                raise
        self._forget_failure(conn)

    def _forget_failure(self, conn) -> None:
        """Break the cycle from *conn* through its failure's traceback, unless an
        event still tells of it; ``error_status`` stays."""
        if ('error_exception' in conn.state
                and not self._dispatcher.has_any_listeners(_SCOPE_END_EVENTS)):
            del conn.state['error_exception']

    async def _report(self, conn, exc: BaseException) -> None:
        if isinstance(exc, HTTPException) and not is_server_error(exc.status):
            self._logger.info('%s on %s %s: %s', int(exc.status),
                              conn.method, conn.path, exc.detail or exc)
        else:
            await report_failure(self._dispatcher, conn, exc, self._logger)

    def _error_handler(self, conn, exc: BaseException):
        """The handler that answers for *exc*, which it reads from ``conn.state``."""
        status = (exc.status if isinstance(exc, HTTPException)
                  else HTTPStatus.INTERNAL_SERVER_ERROR)
        conn.state.update({'error_status': status, 'error_exception': exc})
        return self._error_router.resolve(type(exc), status)

    async def _end_unanswered(self, conn, receive, send, exc: BaseException | None) -> bool:
        """End what the middleware and handlers left with *exc*, or without a
        whole response (``None``): report it, and answer while no final head
        has been sent.  Otherwise the server cuts the response; ``False`` then
        says to raise *exc*, for an ASGI host to do the same."""
        state = conn.state
        raised = exc is not None
        if exc is None:
            if client_given_up(conn):
                return True
            status = state.get('error_status')
            if status is None:
                exc = RuntimeError('the handler returned without completing the response')
            elif getattr(send, 'begun', False) and not is_server_error(status):
                # An error handler that sent nothing leaves it to the default one,
                # and of a 5xx the failure is reported already.
                exc = RuntimeError(f'the response was left unfinished after an error {int(status)}')
        elif told_by_client(conn, exc):
            return True
        if raised and getattr(send, 'begun', True):     # its status cannot be sent
            await report_failure(self._dispatcher, conn, exc, self._logger)
        elif exc is not None:
            await self._report(conn, exc)
        if conn.type == 'http' and not getattr(send, 'begun', True) and not client_given_up(conn):
            answers = [_default_error_handler]
            handled = 'error_status' in state       # an error handler has had its turn
            if exc is not None:
                handler = self._error_handler(conn, exc)
                if not handled:
                    answers.insert(0, handler)
            send_native = _wrap_send_native(send, conn)
            cut = cut_of(conn)
            for answer in answers:
                try:
                    await answer(conn, receive, send_native)
                except BaseException as failure:
                    if ends_the_task(failure):
                        raise
                    if failure is cut or told_by_client(conn, failure):
                        return True
                    await self._report(conn, failure)
                    self._error_handler(conn, failure)      # its status is the default answer's
                if send.begun:
                    break
        if raised and not getattr(send, 'answered', False):
            state['error_exception'] = exc      # the one that goes on is reported already
            return False
        self._forget_failure(conn)
        return True

    async def _end_scope(self, target, request, send, raised: BaseException | None) -> None:
        """Tell that *request* is over, after the whole middleware chain and what
        it buffered; *raised* came out of the chain."""
        dispatcher = self._dispatcher
        state = request.state
        failure = (state.get('error_exception')
                   if raised is None or told_by_client(request, raised) else raised)
        ends = request.type == 'http' and dispatcher.has_any_listeners(_REQUEST_END_EVENTS)
        gone = ends and (
            request.disconnected or (target is not request and disconnected(target)))
        await emit_scope_end(dispatcher, request, failure, completed=ends, disconnected=gone)
        if failure is not raised or getattr(send, 'answered', False):     # else it goes on
            state.pop('error_exception', None)

    def _build_chain(self):
        chain = self._dispatch
        for mw in reversed(self._global_middlewares):
            # No per-middleware conversion adapter.  One would only be needed
            # if a framework producer (``StaticFiles``' start/body/pathsend,
            # ``CORS``' preflight) emitted ASGI dicts that bypassed the
            # handler-boundary adapter; all of them are native, so a second
            # altitude has nothing to catch.
            chain = functools.partial(mw, call_next=chain)
        if not all((getattr(mw, '__module__', None) or '').startswith('blackbull.')
                   for mw in self._global_middlewares):     # the framework's own send native messages
            chain = functools.partial(_convert_sends, chain)
        self._chain = chain
        # Registration after the first request rebuilds no chain, so a
        # receive-exposing route added then is not wrapped (a missed BBD011
        # warning, never a behaviour change).
        self._wraps_receive = (frozenset({'http', 'websocket'})
                               if self._global_middlewares else
                               self._router.exposes_receive
                               | self._error_router.exposes_receive)

    async def __call__(self, conn: 'Connection | dict',
                       receive: ReceiveChannel | None,
                       send: NativeSend | ASGISendCallable):
        """The ASGI 3.0 callable, and the app's only native/ASGI boundary.

        Everything below this method threads a
        [`Connection`][blackbull.connection.Connection], in both modes.  An ASGI
        scope dict arrives only from an external host (uvicorn,
        ``httpx.ASGITransport``) or under ``BB_FORCE_ASGI_SCOPE=1``, and is
        converted here, once; the same edge wraps the host's ``send`` with the
        native→ASGI conversion, while BlackBull's own server passes a
        native-capable send through untouched.  Lifespan is the one scope that
        is never a request and never becomes a ``Connection``.

        Args:
            conn: A ``Connection``, or an ASGI scope dict from a host.
            receive: Optional because a handler that never reads a body never
                touches it — the router guards on a missing receive and
                dispatch completes normally.  A conforming ASGI host always
                passes a callable; the tolerance is for direct drives.
            send: The host's send callable.
        """
        # ``target`` is what the caller handed us: the Connection natively, the
        # scope dict in the compat lanes.
        target = conn
        if isinstance(conn, Connection):
            request = conn
            if self._asgi and conn.type != 'websocket':
                send = ASGISend(send)
        elif (kind := conn.get('type')) == 'lifespan':
            await self._handle_lifespan(receive, send)
            return
        else:
            send = (ASGISend(send) if kind != 'websocket' else asgi_send_boundary(
                send, warn_dicts=True, websocket_extensions=conn.get('extensions') or {}))
            # Reuse the stashed native Connection on compatibility scopes.
            # No WebSocket extra needs the scope dict past this point: each is
            # derived from a request header or set by the actor.
            request = conn.get(CONNECTION_STASH_KEY)
            if request is None:
                if kind == 'http' and receive is not None:
                    receive = _HostBody(receive, send)
                try:
                    factory = _MountedConnection if conn.get('root_path') else Connection
                    request = factory.from_scope(conn, receive)
                except FieldError:
                    await refuse_scope(conn, send)
                    return

        if self._chain is None:
            self._build_chain()
        if (self._wraps_receive and receive is not None
                and request.type in self._wraps_receive):
            receive = DictReceive(receive)

        dispatcher = self._dispatcher
        try:
            await self._chain(request, receive, send)
        except BaseException as e:      # kept in no other local: its traceback holds this frame
            try:
                if ends_the_task(e) or not await self._end_unanswered(request, receive, send, e):
                    raise
            finally:
                if dispatcher.has_any_listeners(_SCOPE_END_EVENTS):
                    await self._end_scope(target, request, send, e)
        else:
            try:
                if not getattr(send, 'answered', True) and request.type == 'http':
                    await self._end_unanswered(request, receive, send, None)
            finally:
                if dispatcher.has_any_listeners(_SCOPE_END_EVENTS):
                    await self._end_scope(target, request, send, None)

    def to_asgi(self):
        """Return the ASGI 3.0 callable to hand to an external host (uvicorn …).

        The app is native internally in both modes; ``BlackBull(asgi=True)``
        applies the native→ASGI boundary conversion in ``__call__`` whenever
        the app is driven (scope entry included), so the app instance itself
        is the callable — ``uvicorn.run(app.to_asgi())`` or ``uvicorn.run(app)``
        are equivalent.  Requires the ``asgi=True`` constructor flag: without
        it the app is wired for BlackBull's own native server.
        """
        if not self._asgi:
            raise RuntimeError(
                'to_asgi() requires BlackBull(asgi=True); an asgi=False app '
                'is wired for BlackBull\u2019s own native server')
        return self

    def route(self, methods: str | HTTPMethod | Iterable[str | HTTPMethod] = [HTTPMethod.GET],
              path: str | re.Pattern = '/', scheme: Scheme | Iterable[Scheme] = Scheme.http,
              functions: list = [], middlewares: list = [],
              name: str | None = None,
              accept_query: Iterable[str] | None = None,
              response_model: Any = None,
              status: int | None = None):
        """Register a route handler, optionally wrapping it in middlewares.

        ``accept_query`` (RFC 10008) names the request **media types** the
        route accepts — it is the value of the ``Accept-Query`` response
        header, **not** a switch that enables the QUERY method.  (A method is
        accepted purely by listing it in ``methods``; QUERY is no different
        from GET there.)  It is meaningful for the QUERY method, which carries
        a request body.  When set, the route's responses carry an
        ``Accept-Query`` header (an RFC 9651 Structured Field list of those
        media types), and QUERY requests are Content-Type-enforced: a missing
        media type is answered ``400``, an unaccepted one ``415`` (with the
        ``Accept-Query`` header so the client can correct).  A handler may raise
        [`UnprocessableQuery`][blackbull.UnprocessableQuery] for ``422`` on a well-formed but
        unprocessable query.  Enforcement applies only to QUERY requests; other
        methods on the same route still receive the ``Accept-Query`` header.

        ``response_model`` (a dataclass, or a list of one) makes a simplified
        HTTP handler send only that model's fields and answer ``500`` for a
        result that does not fit; see the OpenAPI guide.

        ``status`` (a 2xx status) is what a simplified HTTP handler's result is
        sent with, and what OpenAPI documents; a returned ``Response`` keeps its
        own status; see *Return value mapping* in Your First App.
        """
        return self._router.route(
            methods=methods,
            path=path,
            scheme=scheme,
            functions=functions,
            middlewares=middlewares,
            name=name,
            accept_query=accept_query,
            response_model=response_model,
            status=status,
            )

    def group(self, middlewares=[]) -> 'RouteGroup':
        """Return a RouteGroup that prepends *middlewares* to every route."""
        return RouteGroup(self, middlewares)

    def mount(self, url_prefix: str, app) -> None:
        """Mount ``ASGIApp(foreign, mounted=True)`` with this app's lifecycle.

        HTTP methods are delegated to the foreign app. Host middleware and
        events apply; the foreign scope retains path and adds the mount to
        root_path. Register before startup.
        """
        if not isinstance(app, _ASGIAppAdapter) or not app._mounted:
            raise ValueError('mount requires ASGIApp(foreign, mounted=True)')
        if app._mount_owner is not None and app._mount_owner is not self:
            raise ValueError('a mounted ASGIApp belongs to one host')
        if (not url_prefix.startswith('/') or any(
                char in url_prefix for char in '{}?#\\') or '//' in url_prefix):
            raise ValueError('mount prefix must be a literal absolute URL path')
        prefix = url_prefix.rstrip('/')
        handler = app._mount_handler(prefix)
        methods = _AllMethods()
        schemes = (Scheme.http, Scheme.websocket)
        paths = [f'{prefix}/{{mounted_path:path}}', prefix or '/']
        for path in paths:
            self._router._register((path, methods, schemes), handler, capture_path=False)
        if app._mount_owner is None:
            app._mount_owner = self
            if not hasattr(self, '_mounted_asgi_apps'):
                self._mounted_asgi_apps = []
            self._mounted_asgi_apps.append(app)
            self.on_startup(app._lifespan_startup)
            self.on_shutdown(app._lifespan_shutdown)

    def register_converter(self, type_: type, converter: Callable | None = None):
        """Convert a custom simplified-handler return type to a supported sendable.

        The converter must return Response, str, bytes, None, or a JSON-able
        mapping, list or dataclass. Pass it directly or omit it to get a decorator.
        Converters registered after a route still apply to that route.
        """
        if converter is None:
            def _decorator(fn: Callable) -> Callable:
                self._router.register_converter(type_, fn)
                return fn
            return _decorator
        self._router.register_converter(type_, converter)
        return converter

    def use(self, mw) -> None:
        """Register a global middleware applied to every non-lifespan request."""
        self._global_middlewares.append(mw)
        self._chain = None  # invalidate cached chain

    def _is_route_free(self, path: str, methods) -> bool:
        """True when *path* has no route registered for any of *methods*.

        Used by [`static`][] before it claims the bare mount prefix, since
        registering an already-registered path replaces it silently.
        """
        for method in methods:
            try:
                self._router[(path, method, Scheme.http)]
            except (PathNotRegistered, MethodNotApplicable):
                continue
            return False
        return True

    async def _answer_miss(self, conn, receive, send, path, method, miss) -> None:
        """Render the routing miss: 501 for a method this app does not recognize
        (RFC 9110 §9.1), else 405 with Allow, else 404."""
        state = conn.state
        if not self._router.recognizes(method):
            status = HTTPStatus.NOT_IMPLEMENTED
        elif isinstance(miss, MethodNotApplicable):
            status = HTTPStatus.METHOD_NOT_ALLOWED
            allowed = miss.allowed_methods
            if ('GET' in allowed and 'HEAD' not in allowed
                    and getattr(conn._receive, '_head_fallback', False) is True):
                allowed += _IMPLICIT_HEAD
            state['allowed_methods'] = allowed
        else:
            status = HTTPStatus.NOT_FOUND
        if _DEBUG:
            self._logger.debug("%s: path=%r method=%r", status.phrase, path, method)
        state['error_status'] = status
        handler = self._error_router[status]
        if handler is not None:
            await handler(conn, receive, send)

    def _static_miss(self):
        async def _static_not_found(conn, receive, send):
            conn.state['error_status'] = HTTPStatus.NOT_FOUND
            handler = self._error_router[HTTPStatus.NOT_FOUND]
            if handler is not None:
                await handler(conn, receive, send)
        return _static_not_found

    def static(self, url_prefix: str, root_dir: str | Path, *,
               cache: bool = False, index: str | None = None,
               conditional: bool = True, production: bool = False) -> None:
        """Mount static GET/HEAD routes under url_prefix.

        cache=True retains file bodies in memory. index names a directory index;
        None disables it. conditional=False disables ETag/Last-Modified and 304
        responses. production=True serves under BLACKBULL_ENV=production too. See
        docs/guide/static-files.md for cache and traversal limits.
        """
        from blackbull.middleware.static import StaticFiles
        root = Path(root_dir).resolve()
        self._static_roots.append((url_prefix, root))
        mw = StaticFiles(url_prefix=url_prefix, root_dir=root, cache=cache,
                         index=index, conditional=conditional,
                         production=production)
        # Later use() calls can still install a body transformer.
        mw._outer_middleware = self._global_middlewares
        prefix = url_prefix.rstrip('/')
        methods = [HTTPMethod.GET, HTTPMethod.HEAD]
        chain = [mw, self._static_miss()]
        self._router.route(methods=methods,
                           path=f'{prefix}/{{filepath:path}}',
                           functions=list(chain))
        # The ``path`` converter is ``r'.+'``, so neither ``/assets`` nor
        # ``/assets/`` matches the route above — yet both must resolve for
        # ``index=`` to serve the mount root (``blackbull serve`` mounts at
        # ``/`` and depends on it).  Each gets its own exact-match entry.
        for bare in ((prefix, f'{prefix}/') if prefix else ('/',)):
            if self._is_route_free(bare, methods):
                self._router.route(methods=methods, path=bare,
                                   functions=list(chain))

    def on_error(self, key):
        """Register a (conn, receive, send) handler for a status or exception class.

        An int key is converted to HTTPStatus. conn.state supplies error_status,
        error_exception when an exception triggered it, and allowed_methods for 405.
        See docs/guide/error-handling.md for exception-class precedence.
        """
        if isinstance(key, int) and not isinstance(key, HTTPStatus):
            key = HTTPStatus(key)
        return self._error_router(key)

    def url_path_for(self, name: str, /, **params) -> str:
        """Return the path for the named route with *params* substituted."""
        return self._router.url_path_for(name, **params)

    def get_routes(self) -> 'list[RouteInfo]':
        """Return a shallow snapshot in registration order, one RouteInfo per HTTP method.

        Changing the returned list cannot mutate the live router.
        """
        return self._router.get_routes()

    def enable_grpc(self, registry) -> None:
        """Serve all four gRPC call shapes from registry over HTTP/2.

        Handlers exchange raw message bytes without a protobuf dependency. Use
        TLS+ALPN or h2c; status is sent in trailers. HTTP routes remain available.
        """
        from .grpc.asgi import http_selector  # noqa: PLC0415 — optional subpackage
        self._grpc_registry = registry
        self._http_protocol = http_selector(registry)

    def enable_openapi(self, *,
                       title: str = 'BlackBull API',
                       version: str = '0.1.0',
                       description: str | None = None,
                       spec_path: str = '/openapi.json',
                       docs_path: str | None = '/docs') -> None:
        """Publish OpenAPI JSON at spec_path and Swagger UI at docs_path.

        Call once. The spec is regenerated per request to include new routes.
        docs_path=None disables the UI; see docs/guide/openapi.md.
        """
        from .openapi import OpenAPIExtension  # noqa: PLC0415

        OpenAPIExtension(
            self,
            title=title,
            version=version,
            description=description,
            spec_path=spec_path,
            docs_path=docs_path,
        )

    def register_protocol_handler(
        self,
        name: str,
        handler: Callable[..., Awaitable[None]],
        *,
        detector: object | None = None,
        port: int | None = None,
        tls: bool = False,
        stateful: bool = True,
    ) -> RawBinding:
        """Register a handler for a non-ASGI (raw) protocol.

        The handler is an async callable ``(reader, writer, ctx) -> None`` that
        owns the connection for its whole lifetime.  When *port* is set, the
        server binds an additional listening socket on it; connections there
        skip HTTP detection and go straight to *handler*.

        Args:
            name: Protocol name (e.g. ``'echo'``, ``'mqtt'``); must be unique.
            handler: Async ``(reader, writer, ctx)`` coroutine.
            detector: First-byte sniffing on the shared HTTP port, so this
                protocol can be reached there as well as on its own port.
            port: Dedicated listening port for this protocol.
            tls: Serve this port through the server's TLS machinery (e.g.
                ``mqtts://``).  Requires the server to be configured with a
                certificate; startup fails fast otherwise.
            stateful: Whether an exchange depends on what an earlier one left
                behind — true by default.  A stateful protocol is served by one
                worker, so with ``workers > 1`` it is reached on its own port
                only; the shared port would answer from whichever worker
                accepted.  A stateful protocol with *no* dedicated port cannot
                be given one owner at all and is refused before the workers
                fork.  Pass ``False`` for a protocol that keeps nothing between
                exchanges.

        Returns:
            The registered binding.
        """
        if self._protocol_registry is None:
            from .server.protocol_registry import ProtocolRegistry  # noqa: PLC0415
            self._protocol_registry = ProtocolRegistry()
        return self._protocol_registry.register(
            name, handler, detector=detector, port=port, tls=tls,
            stateful=stateful)

    def raw_handler(self, name: str, *, port: int | None = None,
                    detector: object | None = None, tls: bool = False,
                    stateful: bool = True):
        """Decorator form of [`register_protocol_handler`][blackbull.app.BlackBull.register_protocol_handler].

        ::

            @app.raw_handler('echo', port=9000)
            async def echo(reader, writer, ctx):
                while data := await reader.read(1024):
                    await writer.write(data)
        """
        def decorator(handler):
            self.register_protocol_handler(name, handler,
                                           detector=detector, port=port,
                                           tls=tls, stateful=stateful)
            return handler
        return decorator

    def add_extension(self, ext):
        """Call ext.init_app(app) immediately and return ext.

        Subclassing Extension is optional. Optional async startup(app)/shutdown(app)
        methods are registered as lifespan hooks.
        """
        if not hasattr(ext, 'init_app'):
            raise TypeError(
                f"{type(ext).__name__} is not a valid extension: it must "
                f"expose init_app(app).")
        ext.init_app(self)
        startup = getattr(ext, 'startup', None)
        if startup is not None:
            self.on_startup(lambda: startup(self))
        shutdown = getattr(ext, 'shutdown', None)
        if shutdown is not None:
            self.on_shutdown(lambda: shutdown(self))
        return ext

    def run(self, certfile=None, keyfile=None, port: int | None = None,
            unix_path: str | None = None,
            inherited_fd: int | None = None,
            listeners: list | None = None,
            workers: int | None = None,
            max_connections: int | None = None,
            stream_queue_depth: int | None = None,
            ws_queue_depth: int | None = None,
            reload: bool | None = None,
            reload_paths: list | None = None) -> None:
        """Run synchronously; do not wrap in asyncio.run.

        Unset options resolve through environment variables, .env, AppConfig
        and defaults. Multiple workers or reload use a blocking supervisor. External ASGI hosts can call the app;
        embedded event-loop use requires ASGIServer. See the Configuration guide.
        """
        from .config import resolve_run_config, log_config_sources  # noqa: PLC0415

        resolved, sources = resolve_run_config(
            {
                'certfile': certfile, 'keyfile': keyfile, 'port': port,
                'unix_path': unix_path, 'inherited_fd': inherited_fd,
                'workers': workers, 'max_connections': max_connections,
                'stream_queue_depth': stream_queue_depth,
                'ws_queue_depth': ws_queue_depth,
                'reload': reload, 'reload_paths': reload_paths,
            },
            self._config,
        )
        log_config_sources(resolved, sources)
        if listeners:
            # No env var or config file resolves a listener list, so a resolved
            # port/path/fd would contradict it rather than default it.
            for said_another_way in ('port', 'unix_path', 'inherited_fd'):
                resolved.pop(said_another_way, None)
            resolved['listeners'] = listeners
        serve(self, **resolved)


def serve(app, *,
          certfile=None, keyfile=None, port=0,
          unix_path: str | None = None,
          inherited_fd: int | None = None,
          listeners: list | None = None,
          workers: int | None = None,
          max_connections: int | None = None,
          stream_queue_depth: int | None = None,
          ws_queue_depth: int | None = None,
          reload: bool = False,
          reload_paths: list | None = None) -> None:
    """Run a BlackBull instance or ASGI 3.0 callable synchronously.

    One worker without reload runs in this process; multiple workers or reload
    use a blocking supervisor. listeners replaces port/unix_path/inherited_fd;
    passing both is refused. Unset workers, max_connections and queue depths
    use BB_* settings. Deployment options do not resolve BLACKBULL_* here.
    """
    if listeners and (port or unix_path is not None or inherited_fd is not None):
        raise TypeError(
            'listeners= states the sockets by itself; pass port / unix_path / '
            'inherited_fd or listeners, not both.')
    from .env import get_settings as _get_settings  # noqa: PLC0415
    import os as _os  # noqa: PLC0415
    _cfg = _get_settings()
    workers = workers if workers is not None else _cfg.workers
    workers = workers or (_os.cpu_count() or 1)

    max_connections = max_connections if max_connections is not None else _cfg.max_connections
    stream_queue_depth = (stream_queue_depth if stream_queue_depth is not None
                          else _cfg.stream_queue_depth)
    ws_queue_depth = ws_queue_depth if ws_queue_depth is not None else _cfg.ws_queue_depth

    # Validate before the workers fork, so a bad route fails once and loudly.
    if isinstance(app, BlackBull):
        app._router.validate()
    if workers > 1 and listeners and not any(l.workers == 'all' for l in listeners):
        raise RuntimeError(
            f'{workers} workers share no listener, so all but one would have nothing to serve: '
            f"run with workers=1, or add a listener with workers='all'")

    # Reload needs the master+worker structure: a long-lived supervisor has to
    # hold the listening sockets across worker recycles.
    if workers == 1 and not reload:
        _serve_single_worker(
            app,
            _cfg,
            certfile=certfile,
            keyfile=keyfile,
            port=port,
            unix_path=unix_path,
            inherited_fd=inherited_fd,
            listeners=listeners,
            max_connections=max_connections,
            stream_queue_depth=stream_queue_depth,
            ws_queue_depth=ws_queue_depth,
        )
        return

    import multiprocessing  # noqa: PLC0415
    if 'fork' not in multiprocessing.get_all_start_methods():
        import sys  # noqa: PLC0415
        raise RuntimeError(
            f'Several workers and reload start workers with fork, which '
            f'{sys.platform} does not have; run with workers=1 and without '
            f'reload (got workers={workers}, reload={reload}).')

    from .server import ASGIServer  # noqa: PLC0415
    from .server.multiworker import MultiWorkerServer  # noqa: PLC0415

    # Workers inherit these sockets via fork.  After a reload re-exec,
    # open_socket adopts the inherited fds instead of binding.
    master_server = ASGIServer(app, certfile=certfile, keyfile=keyfile,
                               max_connections=max_connections,
                               stream_queue_depth=stream_queue_depth,
                               ws_queue_depth=ws_queue_depth,
                               listeners=listeners)

    # Before open_socket and before the fork — see on_warmup.
    from .protocol.rsock import close_sockets  # noqa: PLC0415
    from .server.warmup import run_warmup  # noqa: PLC0415
    supervisor_ssl_context = master_server.ssl_context
    run_warmup(app, master_server.tls_contexts())

    bound_listeners = None
    try:
        master_server.open_socket(
            port, unix_path=unix_path, inherited_fd=inherited_fd)
        addr = (f'unix:{master_server.unix_path}'
                if master_server.unix_path else
                f'port {master_server.port}')
        logger.info(
            'Starting %d worker(s) on %s%s', workers, addr,
            ' [auto-reload]' if reload else '',
        )

        # The local scope owns the detached listeners until the supervisor has
        # entered run(); re-closing after its own rollback is harmless.
        bound_listeners = master_server._take_bound_listeners()

        MultiWorkerServer(
            app,
            bound_listeners,
            supervisor_ssl_context,
            workers=workers,
            max_connections=max_connections,
            stream_queue_depth=stream_queue_depth,
            ws_queue_depth=ws_queue_depth,
            reload=reload,
            reload_paths=reload_paths,
        ).run()
    except BaseException:
        try:
            if bound_listeners is None:
                cleanup_error = master_server._close_socket()
            else:
                cleanup_error = close_sockets(
                    sock
                    for _listener, sockets in bound_listeners
                    for sock in sockets)
        except BaseException as exc:
            cleanup_error = exc
        if cleanup_error is not None:
            try:
                logger.error(
                    'Failed to close listeners during startup rollback: %s',
                    cleanup_error)
            except BaseException:
                # Logging caused, or must not replace, the startup failure.
                pass
        raise


def _serve_single_worker(
    app,
    cfg,
    *,
    certfile,
    keyfile,
    port,
    unix_path,
    inherited_fd,
    listeners,
    max_connections,
    stream_queue_depth,
    ws_queue_depth,
) -> None:
    from .logger import setup_serving_logging, teardown_async_logging  # noqa: PLC0415
    from .env import apply_event_loop_policy  # noqa: PLC0415
    from .server import ASGIServer  # noqa: PLC0415

    apply_event_loop_policy(cfg)
    setup_serving_logging(cfg)
    try:
        asyncio.run(
            _run_single(
                app,
                certfile=certfile,
                keyfile=keyfile,
                port=port,
                unix_path=unix_path,
                inherited_fd=inherited_fd,
                listeners=listeners,
                max_connections=max_connections,
                stream_queue_depth=stream_queue_depth,
                ws_queue_depth=ws_queue_depth,
                drain_timeout=cfg.worker_drain_timeout,
            )
        )
    finally:
        teardown_async_logging()


async def _run_single(app, *, certfile, keyfile, port, unix_path, inherited_fd,
                      listeners, max_connections, stream_queue_depth,
                      ws_queue_depth, drain_timeout):
    """Single-worker server loop — invoked from ``serve``."""
    from .server import ASGIServer  # noqa: PLC0415
    from .server.server import _SigtermCapture  # noqa: PLC0415
    server = ASGIServer(app, certfile=certfile, keyfile=keyfile,
                        max_connections=max_connections,
                        stream_queue_depth=stream_queue_depth,
                        ws_queue_depth=ws_queue_depth,
                        listeners=listeners)

    # Before binding, on the serving loop — no temporary loop needed.
    from .server.warmup import warmup_inline  # noqa: PLC0415
    await warmup_inline(app, server.tls_contexts())

    server.open_socket(port, unix_path=unix_path, inherited_fd=inherited_fd)
    with _SigtermCapture(server, drain_timeout) as sigterm:
        if not sigterm.installed:
            logger.info('SIGTERM not capturable here; it stays an immediate '
                        'termination')
        await server.run(port=port)
