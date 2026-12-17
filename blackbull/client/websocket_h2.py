"""RFC 8441 WebSocket client over one HTTP/2 stream.

The peer must advertise ENABLE_CONNECT_PROTOCOL. Reuse the connection
factory and flow control; a second HPACK context corrupts sibling streams.
"""
import asyncio
import ssl as _ssl

from ..native import NativeResponse
from ..protocol.frame import FrameFactory
from ..protocol.frame_types import (ErrorCodes, FrameTypes, HeaderFrameFlags,
                                    PseudoHeaders)
from ..request import ClientDisconnected
from ..server.http2_ws import HTTP2StreamReader, HTTP2WSWriter
from ._connect import DEFAULT_CONNECT_TIMEOUT
from .client import Client
from .exceptions import HandshakeError
from .http2 import HTTP2Client
from .websocket import (WebSocketSession, _validate_negotiation,
                        _WEBSOCKET_VERSION_HEADER)


class WebSocketH2Client:
    """Async WebSocket-over-HTTP/2 client (RFC 8441).

    Owns the HTTP/2 connection; performs the Extended CONNECT
    handshake (``:method=CONNECT``, ``:protocol=websocket``) on
    [`connect`][] and returns a
    [`WebSocketSession`][blackbull.client.WebSocketSession].

    The peer server must advertise ``SETTINGS_ENABLE_CONNECT_PROTOCOL=1``;
    BlackBull's server does so when ``BB_H2_ENABLE_WEBSOCKET=1``.
    """

    def __init__(self, host: str, port: int, *,
                 ssl: _ssl.SSLContext | None = None,
                 stream_id: int = 1,
                 connect_timeout: float | None = DEFAULT_CONNECT_TIMEOUT) -> None:
        self._host = host
        self._port = port
        self._ssl = ssl
        self._connect_timeout = connect_timeout
        self._stream_id = stream_id
        self._client: HTTP2Client | None = None
        self._session: WebSocketSession | None = None
        self._connect_status: int | None = None

    async def __aenter__(self) -> 'WebSocketH2Client':
        client_type = HTTP2Client if self._ssl is None else Client
        client = await client_type(self._host, self._port, ssl=self._ssl,
                                   connect_timeout=self._connect_timeout).__aenter__()
        if not isinstance(client, HTTP2Client):
            await client.__aexit__(None, None, None)
            raise HandshakeError('WebSocketH2Client requires ALPN h2 over TLS')
        self._client = client
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._client is not None:
            try:
                try:
                    if self._session is not None:
                        await self._session._release()
                finally:
                    await self._client.__aexit__(None, None, None)
            finally:
                self._session = None
                self._client = None

    def _require_client(self) -> HTTP2Client:
        """The underlying connection, or a message saying how to open one."""
        if self._client is None:
            raise RuntimeError(
                'use as async context manager: '
                '`async with WebSocketH2Client(...) as c:`')
        return self._client

    @property
    def connect_status(self) -> int | None:
        """``:status`` from the last Extended CONNECT response, or ``None``
        if [`connect`][] has not run yet."""
        return self._connect_status

    @property
    def frame_factory(self) -> FrameFactory:
        """Reuse the HTTP2Client connection's HPACK context.

        Raise RuntimeError before entering the connection context.
        """
        return self._require_client().frame_factory

    async def connect(self, path: str = '/',
                      *, response_timeout: float = 5.0) -> WebSocketSession:
        """Run the RFC 8441 Extended CONNECT handshake on this connection.

        Returns a [`WebSocketSession`][blackbull.client.WebSocketSession] bound to the new H2 stream.
        Raises [`HandshakeError`][] on a non-200 ``:status`` response
        or ``TimeoutError`` if no response arrives within
        *response_timeout*.
        """
        client = self._require_client()
        if self._session is not None:
            raise HandshakeError('WebSocket stream already connected')

        queue = client.register_raw_stream(self._stream_id)

        h_frame = client.frame_factory.create(
            FrameTypes.HEADERS,
            HeaderFrameFlags.END_HEADERS,
            self._stream_id,
        )
        h_frame.pseudo_headers[PseudoHeaders.METHOD] = b'CONNECT'
        h_frame.pseudo_headers[PseudoHeaders.PROTOCOL] = b'websocket'
        h_frame.pseudo_headers[PseudoHeaders.SCHEME] = (
            b'https' if self._ssl else b'http')
        h_frame.pseudo_headers[PseudoHeaders.PATH] = path.encode('utf-8')
        h_frame.pseudo_headers[PseudoHeaders.AUTHORITY] = (
            f'{self._host}:{self._port}'.encode('utf-8'))
        h_frame.headers.append(_WEBSOCKET_VERSION_HEADER)

        sender = client._make_sender(self._stream_id)
        sent, frame = False, None
        try:
            try:
                await sender(h_frame)
            except asyncio.CancelledError:
                sent = True  # nothing suspends before the transport holds the frame
                raise
            sent = True
            try:
                frame = await asyncio.wait_for(queue.get(), response_timeout)
            except asyncio.TimeoutError as e:
                raise TimeoutError(
                    f'no CONNECT response within {response_timeout}s') from e
            if frame.FrameType() != FrameTypes.HEADERS:
                raise HandshakeError(
                    f'expected HEADERS response for Extended CONNECT, '
                    f'got frame type {frame.FrameType()!r}')
            status = frame.pseudo_headers.get(PseudoHeaders.STATUS, b'')
            try:
                self._connect_status = int(status)
            except (TypeError, ValueError):
                raise HandshakeError(
                    f'invalid :status pseudo-header in CONNECT response: '
                    f'{status!r}') from None
            if self._connect_status != 200:
                raise HandshakeError(
                    f'server rejected WebSocket-over-H2 CONNECT: '
                    f':status={self._connect_status}')
        except BaseException:
            if sent and not _ended(frame, queue):
                client._cancel_stream(self._stream_id)
            client.unregister_raw_stream(self._stream_id)
            raise

        reader = await client.attach_stream_reader(self._stream_id)
        try:
            _validate_negotiation(frame.headers)
        except HandshakeError:
            try:
                await client._reject_stream(
                    self._stream_id, ErrorCodes.PROTOCOL_ERROR,
                    'unoffered WebSocket negotiation')
            finally:
                client.unregister_raw_stream(self._stream_id)
            raise

        self._session = _stream_session(client, self._stream_id, reader, sender)
        return self._session


def _ended(frame, queue: asyncio.Queue) -> bool:
    """The peer ended or reset the stream: by *frame*, or by a frame still queued."""
    while True:
        if frame is not None and (frame.FrameType() == FrameTypes.RST_STREAM
                                  or frame.end_stream):
            return True
        if queue.empty():
            return False
        frame = queue.get_nowait()


def _stream_session(client: HTTP2Client, stream_id: int,
                    reader: HTTP2StreamReader, sender=None) -> WebSocketSession:
    """A session on *stream_id* of *client*; closing it unregisters the stream."""
    if sender is None:
        sender = client._make_sender(stream_id)

    async def write(data: bytes) -> None:
        await sender(NativeResponse(body=data, more_body=True))
        if sender.transport_gone:  # the sender drops the write that found it
            raise ClientDisconnected

    async def end_send(data: bytes) -> None:
        await sender(NativeResponse(body=data))

    async def release() -> None:
        client.unregister_raw_stream(stream_id)

    # Replies the read side sends go through HTTP2WSWriter, which drops them
    # on a gone peer; application sends raise.
    return WebSocketSession(reader, HTTP2WSWriter(sender), write=write,
                            release=release, end_send=end_send)


def __getattr__(name):
    if name == 'WebSocketH2Session':
        from ..deprecations import _warn_deprecated  # noqa: PLC0415
        _warn_deprecated('BBD018', f'{__name__}.{name}', stacklevel=None)
        return WebSocketSession
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
