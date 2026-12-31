"""HTTP/1.1 WebSocket client. Client frames are masked; incoming
server frames must not be. The returned session owns post-handshake reads.
"""
import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from contextlib import suppress
import os
import ssl as _ssl
from base64 import b64encode
from hashlib import sha1
from http import HTTPStatus
from typing import Iterable

from .._cleanup import wait_for_cleanup

from ..protocol.field_grammar import method_token_is_valid
from ..request import ClientDisconnected
from ..server.recipient import (_WS_EVENT_QUEUE_DEPTH, AbstractReader,
                                ProtocolError as RecipientProtocolError,
                                WebSocketRecipient)
from ..server.sender import AbstractWriter, AsyncioWriter
from ..env import get_settings
from ..server.constants import WSCloseCode
from ..server.ws_codec import MAX_CONTROL_PAYLOAD, WSOpcode, close_payload, encode_frame
from ..utils import create_eager_task
from ..websocket import _Messages
from ._connect import (DEFAULT_CONNECT_TIMEOUT, ClientConnection, _TransportOwner,
                       close_connection, open_connection as _open_connection)
from .exceptions import ConnectionError, HandshakeError, ProtocolError
from .http1 import HTTP1RequestSender, HTTP1ResponseHeadReader
from ._request import authority



# RFC 6455 §1.3 — appended to the client's Sec-WebSocket-Key, hashed with
# SHA-1, and base64-encoded to form Sec-WebSocket-Accept.
_WEBSOCKET_GUID = b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11'

_WEBSOCKET_VERSION_HEADER = (b'sec-websocket-version', b'13')

# Length in bytes of the random nonce used for Sec-WebSocket-Key.
_NONCE_BYTES = 16

# RFC 6455 §7.4.1 — normal closure status code.
_CLOSE_CODE_NORMAL = 1000


class _ClientWebSocketRecipient(WebSocketRecipient):
    closing = False
    _reply_done: asyncio.Future[None] | None = None

    def begin_close(self) -> bool:
        if self.closing:
            return False
        self.closing = True
        return True

    async def write_close(self, payload: bytes,
                          write: Callable[[bytes], Awaitable[None]]) -> bool:
        if not self.begin_close():
            if self._reply_done is not None:
                await asyncio.shield(self._reply_done)
            return False
        await write(encode_frame(payload, opcode=WSOpcode.CLOSE, mask=True))
        return True

    async def _send_close(self, code: int) -> None:
        if not self.closing:
            self._reply_done = asyncio.get_running_loop().create_future()
            try:
                with suppress(Exception):
                    await self.write_close(
                        close_payload(None if code == WSCloseCode.NO_STATUS_RCVD else code),
                        self._writer.write)
            finally:
                self._reply_done.set_result(None)

    async def _end_connection(self, answer: int | None = None) -> None:
        await super()._end_connection(answer)
        self.begin_close()

    def _receive_error(self, error: RecipientProtocolError) -> ProtocolError:
        translated = ProtocolError(str(error))
        translated.__cause__ = error
        return translated


def _validate_negotiation(fields: Iterable[tuple[bytes, bytes]],
                          offered: Iterable[bytes] = (), *,
                          has_extensions: bool = False) -> bytes | None:
    chosen = None
    for name, value in fields:
        if name == b'sec-websocket-protocol':
            if (chosen is not None or not method_token_is_valid(value)
                    or value not in offered):
                raise HandshakeError(
                    f'invalid or unoffered WebSocket subprotocol {value!r}')
            chosen = value
        elif name == b'sec-websocket-extensions':
            has_extensions = True
    if has_extensions:
        raise HandshakeError('server selected an unoffered WebSocket extension')
    return chosen


class WebSocketSession(_Messages):
    """A client WebSocket session over HTTP/1.1 or one HTTP/2 stream.

    Its messages API is the server [`WebSocket`][blackbull.websocket.WebSocket]'s:
    ``receive()`` returns ``str`` or ``bytes`` and raises
    [`WebSocketDisconnect`][blackbull.websocket.WebSocketDisconnect] when the
    peer closes.  Outgoing frames are masked (RFC 6455 §5.1); a server PING is
    answered and a PONG dropped while reading ahead.
    """

    def __init__(self, reader: AbstractReader, writer: AbstractWriter, *,
                 release: Callable[[], Awaitable[None]],
                 write: Callable[[bytes], Awaitable[None]] | None = None,
                 end_send: Callable[[bytes], Awaitable[None]] | None = None,
                 subprotocol: bytes | None = None) -> None:
        settings = get_settings()
        self._writer = writer
        #: Writes application frames; *writer* serves the read side's replies.
        self._write = write or writer.write
        #: Releases the transport (or stream); must be safe to retry.
        self._release_transport = release
        #: Writes its bytes and ends the send side, where the transport has one
        #: to end apart from the connection (an HTTP/2 stream).
        self._end_send = end_send
        # Read-ahead stays on for clients: a client typically awaits its
        # application between reads, and read-ahead answers a server PING then.
        self._recipient = _ClientWebSocketRecipient(
            reader, writer, require_masked=False,
            ws_queue_depth=_WS_EVENT_QUEUE_DEPTH,
            max_frame_payload=settings.client_ws_max_frame_payload,
            max_message_size=settings.client_ws_max_message_size,
            frame_cap_name='client_ws_max_frame_payload',
            message_cap_name='client_ws_max_message_size')
        # The handshake already established the session.
        self._recipient._connect_sent = True
        self.subprotocol = subprotocol
        self._closed = False
        self._close_waiter: asyncio.Event | None = None
        self._release_started = False
        self._release_done = False

    @classmethod
    def _connected(cls, reader: AbstractReader, writer: AbstractWriter, **options) -> 'WebSocketSession':
        session = cls(reader, writer, **options)
        session._recipient._start_reader()
        return session

    async def send_text(self, data: str) -> None:
        """Send one complete text message."""
        await self._send_frame(data.encode('utf-8'), WSOpcode.TEXT)

    async def send_bytes(self, data: bytes) -> None:
        """Send one complete binary message."""
        await self._send_frame(data, WSOpcode.BINARY)

    async def ping(self, data: bytes = b'') -> None:
        """Send a PING carrying *data*, at most 125 octets; the peer's PONG is not surfaced."""
        if len(data) > MAX_CONTROL_PAYLOAD:
            raise ValueError(f'a PING carries at most {MAX_CONTROL_PAYLOAD} octets')
        await self._send_frame(data, WSOpcode.PING)

    async def receive(self) -> str | bytes:
        """Await one complete message: ``str`` for text, ``bytes`` for binary."""
        return await self._recipient.next_message()

    async def close(self, code: int = _CLOSE_CODE_NORMAL, *,
                    drain_timeout: float = 5.0) -> None:
        """Close the session and release its reader and transport or stream.

        Peer draining is bounded by *drain_timeout*. Concurrent calls wait
        for cleanup; cancellation propagates after cleanup finishes.
        Raises ``ValueError`` for a *code* that must not be sent.
        """
        if self._closed:
            await self._wait_closed()
            return
        payload = close_payload(code)
        self._closed = True
        try:
            try:
                try:
                    end = self._end_send
                    if (not await self._recipient.write_close(
                            payload, end or self._writer.write)
                            and end is not None):
                        # The automatic reply to the peer's CLOSE left it open.
                        await end(b'')
                except Exception:
                    pass  # The peer may already have disconnected.
                if self._recipient.terminal_code is None:
                    async with asyncio.timeout(drain_timeout):
                        while True:
                            await self._recipient.next_message()
            except Exception:
                pass  # The disconnect, a timeout or a protocol error ends draining.
        finally:
            await self._release()

    async def _wait_closed(self) -> None:
        cancelled = None
        while not self._release_done:
            if self._close_waiter is None:
                self._close_waiter = asyncio.Event()
            try:
                await self._close_waiter.wait()
            except asyncio.CancelledError as exc:
                cancelled = exc
        if cancelled is not None:
            raise cancelled

    async def _release(self) -> None:
        self._closed = True
        if self._release_started:
            await self._wait_closed()
            return
        self._release_started = True
        try:
            try:
                await self._release_resources()
            except asyncio.CancelledError:
                await wait_for_cleanup(create_eager_task(self._release_resources()))
                raise
        finally:
            self._release_done = True
            if self._close_waiter is not None:
                self._close_waiter.set()

    async def _release_resources(self) -> None:
        try:
            await self._recipient.shutdown()
        finally:
            await self._release_transport()

    async def _send_frame(self, payload: bytes, opcode: WSOpcode) -> None:
        if self._closed or self._recipient.closing:
            raise RuntimeError('session is closed')
        frame = encode_frame(payload, opcode=opcode, mask=True)
        try:
            # A closing transport drops writes without raising.
            if self._writer.peer_is_gone():
                raise ConnectionResetError
            await self._write(frame)
        except TimeoutError:
            raise
        except (OSError, ClientDisconnected) as exc:
            raise ConnectionError('the WebSocket connection is gone') from exc

    async def __aenter__(self) -> 'WebSocketSession':
        """Return the already-connected session; the handshake ran before this."""
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()


class WebSocketClient(_TransportOwner):
    """Async WebSocket client.

    Use as an async context manager::

        async with WebSocketClient('localhost', 8000) as c:
            ws = await c.connect('/path', subprotocols=[b'chat'])
            await ws.send_text('hello')
            message = await ws.receive()
            await ws.close()

    The transport is held open between ``connect()`` and ``__aexit__``;
    only one concurrent session per ``WebSocketClient`` is supported.
    """

    def __init__(self, host: str, port: int, *,
                 ssl: _ssl.SSLContext | None = None,
                 connect_timeout: float | None = DEFAULT_CONNECT_TIMEOUT) -> None:
        self._host = host
        self._authority = authority(host, port)
        self._port = port
        self._ssl = ssl
        self._connect_timeout = connect_timeout
        self._reader: AbstractReader | None = None
        self._writer: AbstractWriter | None = None
        self._raw_writer: ClientConnection | None = None
        self._session: WebSocketSession | None = None

    async def __aenter__(self) -> 'WebSocketClient':
        conn = await _open_connection(self._host, self._port, self._ssl,
                                      self._connect_timeout)
        self._raw_writer = conn
        self._reader = conn.reader
        self._writer = AsyncioWriter(
            conn, get_settings().client_write_timeout,
            cap_name='client_write_timeout', protocol='ws')
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        session, self._session = self._session, None
        self._reader = self._writer = None
        try:
            if session is not None:
                await session._release()
            else:
                await self._close_transport()
        except Exception:
            pass  # best-effort close on context exit; peer may already be gone.

    async def connect(self, path: str, *,
                      subprotocols: Iterable[bytes] = (),
                      response_timeout: float | None = 5.0) -> WebSocketSession:
        """Upgrade to WebSocket. A failed exchange closes the connection.

        ``response_timeout=None`` disables the handshake response deadline.
        """
        if self._raw_writer is None:
            raise HandshakeError('WebSocket connect requires an open connection')
        assert self._writer is not None and self._reader is not None
        offered = list(subprotocols)
        if not all(map(method_token_is_valid, offered)):
            raise ValueError('invalid WebSocket subprotocol')
        key = b64encode(os.urandom(_NONCE_BYTES))
        expected_accept = b64encode(sha1(key + _WEBSOCKET_GUID).digest())
        request_headers = [
            (b'host', self._authority),
            (b'upgrade', b'websocket'),
            (b'connection', b'upgrade'),
            (b'sec-websocket-key', key),
            _WEBSOCKET_VERSION_HEADER,
        ]
        if offered:
            request_headers.append((b'sec-websocket-protocol', b', '.join(offered)))

        sender = HTTP1RequestSender(self._writer)
        prepared, _ = sender._prepare('GET', path, request_headers, b'', None)
        try:
            await sender.send_prepared(prepared)
            recipient = HTTP1ResponseHeadReader()
            if response_timeout is None:
                version, status, headers = await recipient.receive_head(self._reader)
            else:
                async with asyncio.timeout(response_timeout):
                    version, status, headers = await recipient.receive_head(self._reader)

            if status != HTTPStatus.SWITCHING_PROTOCOLS:
                raise HandshakeError(
                    f'server rejected WebSocket upgrade: status={status}')
            if recipient.validate_upgrade(version, headers, [b'websocket']) != [b'websocket']:
                raise HandshakeError('invalid WebSocket Upgrade header')
            accepts = headers.getlist(b'sec-websocket-accept')
            if len(accepts) != 1 or accepts[0][1] != expected_accept:
                raise HandshakeError(
                    'invalid Sec-WebSocket-Accept')

            chosen = _validate_negotiation(
                headers.getlist(b'sec-websocket-protocol'), offered,
                has_extensions=b'sec-websocket-extensions' in headers)

            self._session = WebSocketSession._connected(
                self._reader, self._writer, subprotocol=chosen,
                release=partial(close_connection, self._raw_writer))
            self._raw_writer = None
            return self._session
        except BaseException as exc:
            await self.__aexit__(None, None, None)
            if isinstance(exc, ProtocolError):
                raise HandshakeError('invalid WebSocket HTTP response') from exc
            raise
