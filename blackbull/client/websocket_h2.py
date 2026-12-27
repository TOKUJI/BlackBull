"""RFC 8441 WebSocket client over one HTTP/2 stream.

The peer must advertise ENABLE_CONNECT_PROTOCOL. Reuse the connection
factory and flow control; a second HPACK context corrupts sibling streams.
"""
import asyncio
import ssl as _ssl

from ..native import NativeResponse
from ..protocol.frame import FrameFactory
from ..protocol.framing import is_informational, parse_status
from ..protocol.frame_types import (ErrorCodes, FrameTypes, HeaderFrameFlags,
                                    PseudoHeaders)
from ..request import ClientDisconnected
from ..server.http2_ws import HTTP2StreamReader, HTTP2WSWriter
from ._connect import DEFAULT_CONNECT_TIMEOUT, negotiated_h2
from .exceptions import HandshakeError
from .http2 import HTTP2Client
from .websocket import (WebSocketSession, _validate_negotiation,
                        _WEBSOCKET_VERSION_HEADER)


class _WebSocketHTTP2Client(HTTP2Client):
    _extended_connect: bool | None = None
    _settings_ready: asyncio.Event | None = None

    async def _send_preface(self) -> None:
        if self._ssl is not None and not negotiated_h2(self._raw_writer):
            raise HandshakeError('WebSocketH2Client requires ALPN h2 over TLS')
        await super()._send_preface()

    def _apply_settings(self, frame) -> None:
        super()._apply_settings(frame)
        self._extended_connect = getattr(frame, 'enable_connect_protocol', self._extended_connect) == 1
        if self._settings_ready is not None:
            self._settings_ready.set()
            self._settings_ready = None

    def _end_raw_streams(self) -> None:
        if self._settings_ready is not None:
            self._settings_ready.set()
        super()._end_raw_streams()

    async def require_extended_connect(self) -> None:
        if self._extended_connect is None and not self._connection_lost:
            if self._settings_ready is None:
                self._settings_ready = asyncio.Event()
            await self._settings_ready.wait()
        if not self._extended_connect:
            raise HandshakeError('peer did not advertise SETTINGS_ENABLE_CONNECT_PROTOCOL')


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
        self._client: _WebSocketHTTP2Client | None = None
        self._session: WebSocketSession | None = None
        self._connect_status: int | None = None

    async def __aenter__(self) -> 'WebSocketH2Client':
        client = _WebSocketHTTP2Client(self._host, self._port, ssl=self._ssl,
                                       connect_timeout=self._connect_timeout)
        await client.__aenter__()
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

    def _require_client(self) -> _WebSocketHTTP2Client:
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

        h_frame = client.frame_factory.create(
            FrameTypes.HEADERS,
            HeaderFrameFlags.END_HEADERS,
            self._stream_id,
        )
        h_frame.pseudo_headers[PseudoHeaders.METHOD] = b'CONNECT'
        h_frame.pseudo_headers[PseudoHeaders.PROTOCOL] = b'websocket'
        h_frame.pseudo_headers[PseudoHeaders.SCHEME] = client._scheme
        h_frame.pseudo_headers[PseudoHeaders.PATH] = path.encode('utf-8')
        h_frame.pseudo_headers[PseudoHeaders.AUTHORITY] = client._authority
        h_frame.headers.append(_WEBSOCKET_VERSION_HEADER)

        async with asyncio.timeout(response_timeout):
            await client.require_extended_connect()
            return await self._connect_stream(client, h_frame)

    async def _connect_stream(self, client: HTTP2Client, h_frame) -> WebSocketSession:
        queue = client.register_raw_stream(self._stream_id)
        sender = frame = None
        try:
            sender = client._make_sender(self._stream_id)
            await sender.send_headers(h_frame)
            interim = 0
            while True:
                frame = await queue.get()
                if frame.FrameType() != FrameTypes.HEADERS:
                    raise HandshakeError('expected HEADERS response for Extended CONNECT')
                raw = frame.pseudo_headers.get(PseudoHeaders.STATUS, b'')
                status = 200 if raw == b'200' else parse_status(raw)
                if status == 200:
                    self._connect_status = 200
                    break
                if status is None or status == 101:
                    raise HandshakeError('invalid :status in CONNECT response')
                if not is_informational(status):
                    self._connect_status = status
                    raise HandshakeError(f'server rejected WebSocket-over-H2 CONNECT: :status={status}')
                interim += 1
                limit = client._settings.client_max_interim_responses
                if frame.end_stream or (limit and interim > limit):
                    raise HandshakeError('invalid interim CONNECT response')
        except BaseException:
            if sender is not None and sender.headers_sent and not _ended(frame, queue):
                client._cancel_stream(self._stream_id)
            client.unregister_raw_stream(self._stream_id)
            raise

        reader = await client._attach_stream_reader(self._stream_id, frame)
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
    return WebSocketSession._connected(reader, HTTP2WSWriter(sender), write=write,
                                       release=release, end_send=end_send)


def __getattr__(name):
    if name == 'WebSocketH2Session':
        from ..deprecations import _warn_deprecated  # noqa: PLC0415
        _warn_deprecated('BBD018', f'{__name__}.{name}', stacklevel=None)
        return WebSocketSession
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
