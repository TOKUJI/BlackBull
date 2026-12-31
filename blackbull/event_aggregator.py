"""Boundary from internal actor traffic to application events.

Keep application event names and detail shapes transport-independent.
See docs/guide/events.md for the public contract.
"""
import logging

from blackbull.errors import ends_the_task
from blackbull.event import Event, EventDispatcher
from blackbull.request import ClientDisconnected

logger = logging.getLogger(__name__)


def client_given_up(conn) -> bool:
    """Whether the client of *conn* left or was given up, so that no answer reaches it."""
    return conn.disconnected or getattr(conn._receive, 'given_up', False) is True


def cut_of(conn) -> BaseException | None:
    """What every send of *conn* raises once one of them stopped part-way."""
    return getattr(conn._receive, 'broken', None)


def told_by_client(conn, exc: BaseException) -> bool:
    """Whether *exc* only says that the client of *conn* was given up.
    The same types also come from another connection, such as an upstream."""
    return ((isinstance(exc, (ClientDisconnected, ConnectionError)) or exc is cut_of(conn))
            and client_given_up(conn))


async def report_failure(dispatcher: EventDispatcher | None, conn, exc: BaseException,
                         log: logging.Logger = logger) -> None:
    """Log a failure of the application with its traceback and fire ``error``,
    once however many layers *exc* passes through."""
    if conn.state.get('error_exception') is exc:
        return
    conn.state['error_exception'] = exc
    log.error('%s %s failed', conn.method, conn.path, exc_info=exc)
    await emit_error(dispatcher, conn, exc)


async def emit_error(dispatcher: EventDispatcher | None, conn, exc: BaseException) -> None:
    """Fire ``error``; *conn* is ``{}`` for a failure outside any request."""
    if dispatcher is None or not dispatcher.has_listeners('error'):
        return
    try:
        await dispatcher.emit(Event('error', {'conn': conn, 'exception': exc}))
    except BaseException as failure:
        if ends_the_task(failure):
            raise
        logger.error('Error interceptor failed while reporting %s', type(exc).__name__,
                     exc_info=failure)


def request_received_event(conn) -> Event:
    client = conn.client or ('-',)
    return Event('request_received', detail={
        'conn':        conn,
        'client_ip':    str(client[0]),
        'method':       conn.method,
        'path':         conn.path,
        'http_version': conn.http_version,
        'headers':      conn.headers,
    })


def handler_event(name: str, conn, handler, exception=None) -> Event:
    """``before_handler``, or ``after_handler`` with *exception*."""
    detail = {
        'conn': conn,
        'client_ip': conn.client[0] if conn.client else '',
        'method': conn.method,
        'path': conn.path,
        'handler': getattr(handler, '__name__', type(handler).__name__),
    }
    if name == 'after_handler':
        detail['exception'] = exception
    return Event(name, detail=detail)


async def emit_scope_end(dispatcher, conn, exception, *, completed: bool,
                         disconnected: bool = False) -> None:
    """End an HTTP request with ``request_disconnected`` when the peer left
    first, else ``request_completed`` when *completed*; then ``scope_completed``."""
    try:
        if disconnected:
            if dispatcher.has_listeners('request_disconnected'):
                await dispatcher.emit(request_disconnected_event(conn))
        elif completed and dispatcher.has_listeners('request_completed'):
            await dispatcher.emit(request_completed_event(conn))
    finally:
        if dispatcher.has_listeners('scope_completed'):
            await dispatcher.emit(scope_completed_event(conn, exception))


def request_disconnected_event(conn) -> Event:
    client = conn.client or ('-',)
    return Event('request_disconnected', detail={
        'conn':         conn,
        'client_ip':    str(client[0]),
        'method':       conn.method,
        'path':         conn.path,
        'http_version': conn.http_version,
    })


def request_completed_event(conn) -> Event:
    log = conn.state.get('access_log')
    client = conn.client or ('-',)
    return Event('request_completed', detail={
        'conn':          conn,
        'client_ip':      str(client[0]),
        'method':         conn.method,
        'path':           conn.path,
        'http_version':   conn.http_version,
        'status':         log.status if log else '-',
        'response_bytes': log.response_bytes if log else 0,
        'duration_ms':    log.duration_ms() if log else 0.0,
    })


def scope_completed_event(conn, exception) -> Event:
    return Event('scope_completed', {
        'conn':     conn,
        'type':      conn.type,
        'client_ip': str((conn.client or ['-'])[0]),
        'path':      conn.path,
        'exception': exception,
    })


def _ws_fields(conn):
    """Read ``(client, connection_id, path)`` for a WebSocket event detail.

    *conn* is the native [`Connection`][blackbull.connection.Connection] the
    WebSocket actor holds — the convenience keys on a WS event detail are
    lifted off the same object the listener gets as ``detail['conn']``.
    """
    return conn.client, conn.connection_id, conn.path


class EventAggregator:
    """Translates Level A Actor messages into Level B EventDispatcher calls.

    Not an Actor: one per application, passed to each Actor at construction
    and called from the event-loop thread.  Each ``on_*`` method is one Level B
    event of the Events guide.  Framework-internal: do not export it from
    ``blackbull/__init__.py``.
    """

    def __init__(self, dispatcher: EventDispatcher) -> None:
        self._dispatcher = dispatcher

    async def _emit_if_listened(self, name: str, detail: dict) -> None:
        if self._dispatcher.has_listeners(name):
            await self._dispatcher.emit(Event(name, detail))

    async def on_error(self, conn, exception: BaseException) -> None:
        """Report what no application layer handled; *conn* is ``{}`` for a
        failure outside any request, which its caller logs."""
        if not conn:
            await emit_error(self._dispatcher, conn, exception)
        else:
            if not told_by_client(conn, exception):
                await report_failure(self._dispatcher, conn, exception)
            conn.state.pop('error_exception', None)

    async def on_connection_accepted(self, peername, protocol: str = 'http') -> None:
        """Fire ``connection_accepted``; *protocol* is 'http' on the shared HTTP
        listener (h1/h2 is not known at accept), else the registered name."""
        await self._emit_if_listened('connection_accepted',
                                     {'peername': peername, 'protocol': protocol})

    async def on_connection_closed(self, peername, protocol: str, duration_ms: float) -> None:
        """Fire ``connection_closed``."""
        await self._emit_if_listened('connection_closed', {
            'peername': peername, 'protocol': protocol, 'duration_ms': duration_ms})

    async def on_message_received(self, protocol: str, message_type: str,
                                  payload_size: int) -> None:
        """Fire ``message_received`` (application-level message in)."""
        await self._emit_if_listened('message_received', {
            'protocol': protocol, 'message_type': message_type, 'payload_size': payload_size})

    async def on_message_sent(self, protocol: str, message_type: str,
                              payload_size: int) -> None:
        """Fire ``message_sent`` (application-level message out)."""
        await self._emit_if_listened('message_sent', {
            'protocol': protocol, 'message_type': message_type, 'payload_size': payload_size})

    def has_request_completed_listeners(self) -> bool:
        return self._dispatcher.has_listeners('request_completed')

    def has_websocket_message_listeners(self) -> bool:
        return self._dispatcher.has_listeners('websocket_message')

    async def on_websocket_connected(
        self, conn, subprotocol: str | None = None
    ) -> None:
        """Fire Level B ``websocket_connected`` (``conn`` is a Connection)."""
        client, connection_id, path = _ws_fields(conn)
        await self._dispatcher.emit(Event("websocket_connected", {
            'conn':         conn,
            "connection_id": connection_id,
            "client_ip":     client[0] if client else '',
            "path":          path,
            "subprotocol":   subprotocol,
        }))

    async def on_websocket_message(self, conn, message: str | bytes) -> None:
        """Emit websocket_message with conn/text/bytes detail when listeners exist.
        """
        if not self._dispatcher.has_listeners('websocket_message'):
            return
        is_text = isinstance(message, str)
        await self._dispatcher.emit(
            Event("websocket_message", {
                'conn':  conn,
                'text':  message if is_text else None,
                'bytes': None if is_text else message,
            })
        )

    async def on_websocket_disconnected(
        self, conn, code: int = 1006, *, timeout: float | None = None
    ) -> None:
        """Emit ``websocket_disconnected``; timeout follows ``EventDispatcher.emit``."""
        client, connection_id, path = _ws_fields(conn)
        await self._dispatcher.emit(Event("websocket_disconnected", {
            'conn':         conn,
            "connection_id": connection_id,
            "client_ip":     client[0] if client else '',
            "path":          path,
            "code":          code,
            "reason":        getattr(conn._receive, 'terminal_reason', None),
        }), timeout=timeout)
