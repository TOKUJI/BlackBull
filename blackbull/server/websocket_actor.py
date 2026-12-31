"""Owns WebSocket handshake decisions and the frame loop."""
import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from functools import partial

from ..actor import Actor, Message
from ..native import NativeResponse, NativeWSMessage, report_dict, warns_app_dicts
from ..connection import Connection
from ..errors import ends_the_task
from ..event_aggregator import EventAggregator, told_by_client
from ..asgi import (ASGIEvent, WebSocketAcceptEvent, WebSocketCloseEvent,
                    WebSocketSendEvent)
from ..env import get_settings
from .cap_log import log_cap_hit
from .conn_id import new_connection_id
from .constants import WSCloseCode
from ..headers import _MinimalResponseHeaders, _as_response_fields
from ..request import ClientDisconnected, client_gone
from .permessage_deflate import (
    DeflateParams, InboundDecompressor, OutboundCompressor,
)
from .recipient import AbstractReader, RecipientFactory, _WS_READ_INLINE
from .drain import Drain
from .sender import AbstractWriter, SenderFactory

logger = logging.getLogger(__name__)

_DISCONNECT_HOOK_TIMEOUT = 5.0
_CLOSES = (NativeWSMessage.CLOSE, ASGIEvent.WS_CLOSE)
#: How long a handler may go on after its client left, while it takes no message
#: that came before; BB_REQUEST_TIMEOUT replaces it when set.
LEAVE_S = 10.0

#: RFC 6455 §4.4: the version a refused handshake names.
WS_VERSION = (b'sec-websocket-version', b'13')


def version_is_13(headers) -> bool:
    """RFC 6455 §4.2.1 and §11.3: exactly one Sec-WebSocket-Version, 13."""
    versions = headers.getlist(b'sec-websocket-version')
    return len(versions) == 1 and versions[0][1] == b'13'


# Application accept headers must not replace handshake-owned fields.
_HANDSHAKE_OWNED = frozenset({
    b'upgrade', b'connection', b'sec-websocket-accept',
    b'sec-websocket-extensions', b'sec-websocket-protocol',
})
#: They frame a message, and the handshake's answer has none.
_MESSAGE_FRAMING = frozenset({b'content-length', b'transfer-encoding'})
#: How long a server that stops, or retires, waits for the answer to its CLOSE.
_RETIRING_S = 1.0


def _app_accept_headers(raw) -> _MinimalResponseHeaders | None:
    """Check the accept event's extra headers; order and multiplicity stay.

    A name the handshake owns, or a field that would break the response
    (BLA-342's grammar), raises rather than being dropped.
    """
    if not raw:
        return None
    out = _as_response_fields(raw)
    for name, _ in out:
        if name in _HANDSHAKE_OWNED:
            raise ValueError(
                f'{name!r} is owned by the WebSocket handshake and cannot '
                f'be set from websocket.accept headers')
    if any(name in _MESSAGE_FRAMING for name, _ in out):
        return _as_response_fields([field for field in out if field[0] not in _MESSAGE_FRAMING])
    return out


class WebSocketActor(Actor):
    """Owns one WebSocket connection after the HTTP upgrade handshake.

    FragmentAssembler runs inside WebSocketRecipient; the ASGI app always
    receives complete messages.

    Supervisor strategy: isolate — exceptions from the app or protocol
    call on_error; on_websocket_disconnected always fires in finally.

    websocket_connected fires after the app sends websocket.accept (matching
    the ASGI semantic: the connection is "established" from the app's view).
    websocket_disconnected fires in finally with the last disconnect code seen.
    """

    def __init__(
        self,
        reader: AbstractReader,
        writer: AbstractWriter,
        conn: Connection,
        app: Callable[..., Awaitable[None]],
        aggregator: EventAggregator,
        *,
        ws_queue_depth: int = _WS_READ_INLINE,
        http_send: Callable[[NativeResponse], Awaitable[None]] | None = None,
        abort_denial: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__()
        self._writer = writer
        self._conn = conn
        self._app = app
        self._warn_dicts = warns_app_dicts(app)
        self._aggregator = aggregator
        #: The task that runs the app, while it does.
        self._task: asyncio.Task | None = None
        self._overdue = False
        self._closed_by_app = False
        self._request_timeout = get_settings().request_timeout
        self._http_send = http_send
        self._abort_denial = abort_denial
        self._accepted = False
        self.denial_status: int | None = None
        self._denied = False
        # permessage-deflate (RFC 7692) — when the handshake negotiated it,
        # the Connection's WS bag carries a [`DeflateParams`][].  Instantiate
        # the streaming inflater + deflater so the recipient/sender don't need
        # to know about negotiation logic.
        ws_bag = conn._ws or {}
        deflate: DeflateParams | None = ws_bag.get('deflate')
        decompressor = (
            InboundDecompressor(
                wbits=deflate.client_max_window_bits,
                reset_per_message=deflate.client_no_context_takeover,
            ) if deflate else None
        )
        compressor = (
            OutboundCompressor(
                wbits=deflate.server_max_window_bits,
                reset_per_message=deflate.server_no_context_takeover,
            ) if deflate else None
        )
        self._reader = reader
        self._ws_send = SenderFactory.websocket(writer, compressor=compressor)
        self._ws_receive = RecipientFactory.websocket(
            reader, writer,
            # Only the cap-hit log reads this on the actor path (every other
            # use is gated on a dispatcher, which this path does not pass) —
            # without it a WS limit reports with no path, which is the one
            # field an operator needs to act on it.
            conn=conn,
            ws_queue_depth=ws_queue_depth,
            decompressor=decompressor,
            on_message=partial(aggregator.on_websocket_message, conn),
            has_listeners=aggregator.has_websocket_message_listeners,
            on_end=self._on_end,
            sender=self._ws_send,
        )
        self._sends_since_yield = 0

    @property
    def _disconnect_code(self) -> int:
        return self._ws_receive.terminal_code or self._ws_send.close_code or WSCloseCode.ABNORMAL

    async def _on_end(self) -> None:
        if self._accepted:      # else the handshake is still to be refused
            await self._close()

    async def _close(self) -> None:
        receive = self._ws_receive
        self._reader.peer_sending = not (receive.close_received or receive.gave_up)
        await self._writer.close()

    def _cancel_overdue(self) -> None:
        """End a handler that does not: its client left, or it never answered."""
        if self._task is None or self._closed_by_app or self._denied:
            return
        if self._accepted or self._reader.ended:
            logger.warning('cancelled the WebSocket handler on %s, which had not '
                           'ended since its client left', self._conn.path)
        else:
            log_cap_hit('request_timeout', requested=self._request_timeout,
                        limit=self._request_timeout, scope_path=self._conn.path,
                        protocol='ws')
        self._overdue = True
        self._task.cancel()

    async def run(self, drain: Drain | None = None) -> None:
        retiring = sending = False
        #: What the server closes with, once the handler is done with the session.
        code: int | None = None
        waiting = False
        app_send = self._send
        retire = None
        if drain is not None and not drain.requested:
            task = asyncio.current_task()
            assert task is not None

            def retire():
                nonlocal retiring
                retiring = True
                if waiting:
                    self._ws_receive.hurry(_RETIRING_S)
                elif not sending:
                    task.cancel()

            if self._writer.waits_mid_write:
                async def send_before_retirement(event, _status=None, _headers=None):
                    nonlocal sending
                    if retiring:
                        raise asyncio.CancelledError
                    sending = True
                    try:
                        await self._send(event, _status, _headers)
                    finally:
                        sending = False
                    if retiring:
                        raise asyncio.CancelledError

                app_send = send_before_retirement
            drain.register(retire)
        try:
            if drain is not None and drain.requested:
                retiring = True
                return
            status = 403
            self._task = asyncio.current_task()
            self._conn._receive = self._ws_receive
            self._ws_receive.watch(self._cancel_overdue, answer=self._request_timeout,
                                   leave=self._request_timeout or LEAVE_S)
            try:
                await self._app(self._conn, self._ws_receive, app_send)
                if self.denial_status is not None and not self._denied:
                    raise RuntimeError('WebSocket application left the HTTP denial incomplete')
                code = WSCloseCode.NORMAL
            except BaseException as exc:
                if ends_the_task(exc):
                    if (not self._overdue or not isinstance(exc, asyncio.CancelledError)
                            or self._task.uncancel()):
                        raise
                    status = 408
                else:
                    code = WSCloseCode.INTERNAL_ERROR
                    await self._aggregator.on_error(self._conn, exc)
                    if told_by_client(self._conn, exc):
                        return
            finally:
                self._task = None
            if not self._accepted:
                await self._refuse_unanswered(status)
        finally:
            if retiring:
                code = WSCloseCode.GOING_AWAY
            waiting = True
            try:
                if not self._accepted:
                    if retiring:
                        await self._refuse_unanswered(503)
                elif code is not None:
                    await self._close_session(code)
                    if retiring:
                        self._ws_receive.hurry(_RETIRING_S)
                    await self._ws_receive.wait_closed()
            finally:
                if retire is not None:
                    drain.unregister(retire)
                try:
                    await self._aggregator.on_websocket_disconnected(
                        self._conn, code=self._disconnect_code,
                        timeout=_DISCONNECT_HOOK_TIMEOUT)
                finally:
                    # Cancel the reader before closing: a full queue can leave it
                    # blocked in queue.put(), which EOF cannot wake.
                    try:
                        await self._ws_receive.shutdown()
                    finally:
                        if not self._denied:
                            if self.denial_status is not None and self._abort_denial:
                                await self._abort_denial()
                            else:
                                await self._close()

    async def _close_session(self, code: int) -> None:
        """Send CLOSE *code*, unless the session is closed or the client has left."""
        await self._ws_receive.drop_arrived()
        if self._ws_receive.terminal_code is None:
            with contextlib.suppress(ClientDisconnected, OSError):
                await self._ws_send.close(code)

    async def _refuse_unanswered(self, status: int = 403) -> None:
        if self._http_send is None or self._accepted or self.denial_status is not None:
            return
        try:
            await self._send_denial(NativeResponse.complete(status, [], b''))
        except ClientDisconnected:
            return

    async def _send_denial(self, event: NativeResponse) -> None:
        if self._http_send is None or self._accepted or self._denied:
            raise RuntimeError('HTTP denial is only available before WebSocket acceptance')
        if event._extension is not None or event.expects_trailers or event._trailers is not None:
            raise ValueError('WebSocket denial supports response headers and body only')
        if event._header is not None:
            if self.denial_status is not None or not 300 <= event.status <= 599:
                raise ValueError('expected one HTTP denial status between 300 and 599')
        elif self.denial_status is None or event.body is None:
            raise RuntimeError('expected HTTP denial headers before the body')
        await self._http_send(event)
        if event._header is not None:
            self.denial_status = event.status
        if event.body is not None and not event.more_body:
            await self._writer.close()
            self._denied = True

    async def _send(self,
                    event: (WebSocketSendEvent | WebSocketCloseEvent
                            | WebSocketAcceptEvent | NativeWSMessage | NativeResponse),
                    _status=None, _headers=None) -> None:
        if isinstance(event, NativeWSMessage):
            kind = event.kind
            is_accept = kind == NativeWSMessage.ACCEPT
        elif isinstance(event, dict):
            if self._warn_dicts:
                report_dict(event)
            kind = event.get('type')
            is_accept = kind == ASGIEvent.WS_ACCEPT
        else:
            await self._send_denial(event)
            return
        if self._ws_receive.terminal_code is not None:
            if kind not in _CLOSES:
                raise client_gone('the WebSocket is over')
        elif is_accept:
            if self._accepted:
                raise RuntimeError('WebSocket already accepted')
            if self._reader.ended:
                self._ws_receive.lost()
                raise client_gone('the client left before the WebSocket was accepted')
            if self.denial_status is not None:
                raise RuntimeError('WebSocket message after HTTP denial')
            if isinstance(event, NativeWSMessage):
                offered, extra = event.subprotocol, event.headers
            else:
                offered, extra = event.get('subprotocol'), event.get('headers')
            if offered is not None:
                if isinstance(offered, bytes):
                    offered = offered.decode('utf-8')
                if offered not in self._conn.subprotocols:
                    raise ValueError('selected a WebSocket subprotocol the client did not offer')
            # Checked before the response goes out: a refused header must
            # fail the accept, not arrive silently shortened.
            app_headers = _app_accept_headers(extra)
            ws_bag = self._conn._ws or {}
            send_101 = ws_bag.pop('send_101', None)
            # Before the drain: a retirement may cancel it with the response written.
            self._accepted = True
            if send_101:
                offered = offered or self._listed_offer()
                await send_101(offered, app_headers)
            self._ws_receive.opened()
            if not self._conn.connection_id:
                # Normally set by the HTTP actor's upgrade path from the
                # accept-time id; mint one only for direct test drives.
                self._conn.connection_id = new_connection_id()
            await self._aggregator.on_websocket_connected(self._conn, offered)
        elif not self._accepted and self._http_send is not None:
            if self.denial_status is not None:
                raise RuntimeError('WebSocket message after HTTP denial')
            if kind in _CLOSES:
                await self._refuse_unanswered()
                return
            raise RuntimeError('WebSocket send before acceptance')
        elif self._ws_send.close_code is not None and kind not in _CLOSES:
            raise RuntimeError('WebSocket message after its CLOSE')
        else:
            try:
                await self._ws_send(event)
                if kind in _CLOSES:
                    self._closed_by_app = True
            except ClientDisconnected:
                if kind not in _CLOSES:
                    raise
            # A writable transport can complete every send without running the control reader.
            self._sends_since_yield += 1
            if self._sends_since_yield >= 64 and kind not in _CLOSES:
                self._sends_since_yield = 0
                await asyncio.sleep(0)

    def _listed_offer(self) -> str | None:
        """The first subprotocol the client offered that the app lists in
        ``available_ws_protocols``."""
        listed = getattr(self._app, 'available_ws_protocols', ())
        if not (listed and (offers := self._conn.subprotocols)):
            return None
        listed = {p.decode('utf-8', errors='replace') if isinstance(p, bytes) else p
                  for p in listed}
        return next((p for p in offers if p in listed), None)

    async def _handle(self, msg: Message) -> None:
        raise NotImplementedError
