"""RFC 8441 compliance tests — WebSocket Bootstrapping over HTTP/2 (Extended CONNECT).

Tests drive HTTP2Actor end-to-end using in-process fakes (no live sockets)
via the same pattern as test_http2_dispatch.py.

All tests involving the ASGI app run inside HTTP2Actor's TaskGroup.
"""
import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock
from hpack import Encoder

from blackbull.server.http2_actor import HTTP2Actor
from blackbull.server.sender import AsyncioWriter
from blackbull.protocol.frame import FrameFactory
from blackbull.protocol.frame_types import (
    FrameTypes, HeaderFrameFlags, DataFrameFlags,
    SettingFrameFlags,
)
from blackbull.server.ws_codec import WSOpcode
from tests.harness import WebSocketWire, served


# RFC 8441 support is opt-in (BB_H2_ENABLE_WEBSOCKET).  These tests exercise
# the path, so enable it for every test in this module.
@pytest.fixture(autouse=True)
def _enable_ws_over_h2(monkeypatch):
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')


# ---------------------------------------------------------------------------
# Wire-format helpers
# ---------------------------------------------------------------------------

def _make_raw_frame(type_byte, flags, stream_id: int, payload: bytes) -> bytes:
    length = len(payload)
    return (length.to_bytes(3, 'big')
            + (type_byte if isinstance(type_byte, bytes) else bytes([type_byte]))
            + bytes([flags])
            + stream_id.to_bytes(4, 'big')
            + payload)


def _client_settings() -> bytes:
    """Empty SETTINGS from client (ACK-pending)."""
    return _make_raw_frame(FrameTypes.SETTINGS, SettingFrameFlags.INIT, 0, b'')


def _make_extended_connect_frame(
    path: str = '/ws',
    scheme: str = 'https',
    stream_id: int = 1,
    subprotocols: str | tuple[str, ...] = (),
    extensions: str = '',
    end_stream: bool = False,
) -> bytes:
    """HEADERS frame for RFC 8441 Extended CONNECT."""
    encoder = Encoder()
    headers = [
        (b':method', b'CONNECT'),
        (b':protocol', b'websocket'),
        (b':scheme', scheme.encode()),
        (b':path', path.encode()),
        (b':authority', b'localhost'),
        (b'sec-websocket-version', b'13'),
    ]
    if isinstance(subprotocols, str):
        subprotocols = (subprotocols,) if subprotocols else ()
    headers.extend((b'sec-websocket-protocol', value.encode()) for value in subprotocols)
    if extensions:
        headers.append((b'sec-websocket-extensions', extensions.encode()))
    block = encoder.encode(headers)
    flags = HeaderFrameFlags.END_HEADERS
    if end_stream:
        flags |= HeaderFrameFlags.END_STREAM
    return _make_raw_frame(FrameTypes.HEADERS, flags, stream_id, block)


def _make_split_extended_connect_frames(
    path: str = '/ws',
    stream_id: int = 1,
) -> tuple[bytes, bytes]:
    """RFC 8441 Extended CONNECT split across HEADERS and CONTINUATION."""
    block = Encoder().encode([
        (b':method', b'CONNECT'),
        (b':protocol', b'websocket'),
        (b':scheme', b'https'),
        (b':path', path.encode()),
        (b':authority', b'localhost'),
        (b'sec-websocket-version', b'13'),
    ])
    split = len(block) // 2
    return (
        _make_raw_frame(FrameTypes.HEADERS, 0, stream_id, block[:split]),
        _make_raw_frame(
            FrameTypes.CONTINUATION,
            HeaderFrameFlags.END_HEADERS,
            stream_id,
            block[split:],
        ),
    )


def _make_normal_connect_frame(stream_id: int = 1) -> bytes:
    """Standard CONNECT (no :protocol) — should NOT trigger WebSocket path."""
    encoder = Encoder()
    block = encoder.encode([
        (b':method', b'CONNECT'),
        (b':authority', b'example.com:443'),
    ])
    return _make_raw_frame(FrameTypes.HEADERS, HeaderFrameFlags.END_HEADERS,
                           stream_id, block)


def _make_connect_wrong_protocol_frame(stream_id: int = 1) -> bytes:
    """CONNECT + :protocol=ftp — should NOT trigger WebSocket path."""
    encoder = Encoder()
    block = encoder.encode([
        (b':method', b'CONNECT'),
        (b':protocol', b'ftp'),
        (b':scheme', b'https'),
        (b':path', b'/'),
        (b':authority', b'localhost'),
    ])
    return _make_raw_frame(FrameTypes.HEADERS, HeaderFrameFlags.END_HEADERS,
                           stream_id, block)


def _make_ws_data_frame(ws_frame_bytes: bytes, stream_id: int = 1,
                        end_stream: bool = False) -> bytes:
    """DATA frame wrapping raw RFC 6455 WebSocket frame bytes."""
    flags = DataFrameFlags.END_STREAM if end_stream else 0
    return _make_raw_frame(FrameTypes.DATA, flags, stream_id, ws_frame_bytes)


def _accepting(events: asyncio.Queue | None = None):
    """An app that accepts, and puts the next event it receives into *events*."""
    async def app(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})
        event = await receive()
        if events is not None:
            events.put_nowait(event)
            await receive()
    return app


async def _received(opcode: int, payload: bytes) -> dict:
    """What the app receives for one frame of the client."""
    events = asyncio.Queue()
    async with served(_accepting(events)) as server:
        ws = await server.websocket(http2=True)
        await ws.send(opcode, payload)
        async with asyncio.timeout(3):
            return await events.get()


def _make_h2_actor(app=None):
    if app is None:
        app = AsyncMock()
    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.close = AsyncMock()
    handler = HTTP2Actor(None, AsyncioWriter(writer), app, aggregator=None)
    handler.send_frame = AsyncMock()
    return handler, app, writer


# ---------------------------------------------------------------------------
# §3 — SETTINGS_ENABLE_CONNECT_PROTOCOL advertisement
# ---------------------------------------------------------------------------

class TestSettingsAdvertisement:
    def test_settings_frame_payload_contains_0x0008(self):
        """FrameFactory.settings(enable_connect_protocol=True) must produce
        a SETTINGS frame whose payload encodes 0x0008 = 1."""
        factory = FrameFactory()
        frame = factory.settings(enable_connect_protocol=True)
        data = frame.save()
        # 9-byte header + 6-byte param (0x0008 = 1)
        assert len(data) == 15, f'Expected 15 bytes, got {len(data)}'
        assert data[9:15] == b'\x00\x08\x00\x00\x00\x01'

    def test_settings_ack_does_not_include_enable_connect(self):
        """ACK frames must carry no payload."""
        factory = FrameFactory()
        frame = factory.settings(ack=True, enable_connect_protocol=True)
        data = frame.save()
        assert len(data) == 9  # header only

    def test_settings_frame_parse_round_trip(self):
        """A SETTINGS frame produced by FrameFactory must be parseable back
        with enable_connect_protocol = 1."""
        factory = FrameFactory()
        raw = factory.settings(enable_connect_protocol=True).save()
        loaded = factory.load(raw)
        assert hasattr(loaded, 'enable_connect_protocol'), (
            'Parsed SETTINGS must expose enable_connect_protocol attribute')
        assert loaded.enable_connect_protocol == 1

    @pytest.mark.asyncio
    async def test_actor_sends_enable_connect_in_initial_settings(self):
        """HTTP2Actor.run() must advertise SETTINGS_ENABLE_CONNECT_PROTOCOL=1
        as its very first send_frame call."""
        handler, _, _ = _make_h2_actor()
        handler.receive = AsyncMock(return_value=None)  # immediate EOF
        await handler.run()

        assert handler.send_frame.call_count >= 1
        first_frame = handler.send_frame.call_args_list[0].args[0]
        assert first_frame.FrameType() == FrameTypes.SETTINGS
        raw = first_frame.save()
        assert b'\x00\x08\x00\x00\x00\x01' in raw, (
            'Initial SETTINGS must contain SETTINGS_ENABLE_CONNECT_PROTOCOL=1')


# ---------------------------------------------------------------------------
# §4 — Extended CONNECT handshake and ASGI scope
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestExtendedConnectHandshake:
    """Extended CONNECT HEADERS → WebSocket scope + deferred 200 response."""

    async def _run_with_app(self, app, extra_frames=None):
        """Run HTTP2Actor with a CONNECT HEADERS frame and optional extra frames."""
        handler, _, writer = _make_h2_actor(app)
        frames = [_client_settings(), _make_extended_connect_frame()]
        if extra_frames:
            frames.extend(extra_frames)
        frames.append(None)
        handler.receive = AsyncMock(side_effect=frames)
        await handler.run()
        return writer

    @pytest.mark.parametrize('attr,expected', [
        pytest.param('type', 'websocket', id='scope-type-websocket'),
        pytest.param('http_version', '2', id='scope-http-version-2'),
    ])
    async def test_scope_type_is_websocket(self, attr, expected):
        captured = {}

        async def app(conn, receive, send):
            captured[attr] = getattr(conn, attr)
            await receive()          # websocket.connect
            await send({'type': 'websocket.accept'})
            await receive()          # websocket.disconnect (from EOF)

        await self._run_with_app(app)
        assert captured[attr] == expected

    async def test_split_headers_use_the_same_websocket_lifecycle(self):
        captured = {}

        async def app(conn, receive, send):
            captured['type'] = conn.type
            captured['first_event'] = await receive()
            await send({'type': 'websocket.accept'})
            captured['last_event'] = await receive()

        async with served(app) as server:
            ws = WebSocketWire(await server.wire(), True)
            await ws.wire.send(b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n' + _client_settings()
                               + b''.join(_make_split_extended_connect_frames()))
            assert await ws.answered() == 200
            await ws.leave('close')
            assert (await ws.recv())[0] == WSOpcode.CLOSE

        assert captured['type'] == 'websocket'
        assert captured['first_event'] == {'type': 'websocket.connect'}
        assert captured['last_event']['type'] == 'websocket.disconnect'

    async def test_scope_path(self):
        captured = {}

        async def app(conn, receive, send):
            captured['path'] = conn.path
            await receive()
            await send({'type': 'websocket.accept'})
            await receive()

        handler, _, _ = _make_h2_actor(app)
        frames = [_client_settings(),
                  _make_extended_connect_frame(path='/chat-room'),
                  None]
        handler.receive = AsyncMock(side_effect=frames)
        await handler.run()
        assert captured['path'] == '/chat-room'

    @pytest.mark.parametrize('scheme,expected', [
        pytest.param('https', 'wss', id='https-to-wss'),
        pytest.param('HTTPS', 'wss', id='HTTPS-to-wss'),
        pytest.param('http', 'ws', id='http-to-ws'),
        pytest.param('HTTP', 'ws', id='HTTP-to-ws'),
    ])
    async def test_scope_scheme_wss_for_https(self, scheme, expected):
        """RFC8441 scope scheme mapping: https → wss, http → ws,
        case-insensitively."""
        captured = {}

        async def app(conn, receive, send):
            captured['scheme'] = conn.scheme
            await receive()
            await send({'type': 'websocket.accept'})
            await receive()

        handler, _, _ = _make_h2_actor(app)
        frames = [_client_settings(),
                  _make_extended_connect_frame(scheme=scheme),
                  None]
        handler.receive = AsyncMock(side_effect=frames)
        await handler.run()
        assert captured['scheme'] == expected

    @pytest.mark.parametrize('offer', ['chat, GraphQL, json', ('chat, , GraphQL', 'json')])
    async def test_scope_subprotocols_parsed(self, offer):
        captured = {}

        async def app(conn, receive, send):
            captured['subprotocols'] = conn.subprotocols
            await receive()
            await send({'type': 'websocket.accept'})
            await receive()

        handler, _, _ = _make_h2_actor(app)
        frames = [_client_settings(),
                  _make_extended_connect_frame(subprotocols=offer),
                  None]
        handler.receive = AsyncMock(side_effect=frames)
        await handler.run()
        assert captured['subprotocols'] == ['chat', 'GraphQL', 'json']

    async def test_accept_sends_200_response(self):
        """websocket.accept must trigger a :status 200 HEADERS frame (not 101)."""
        async with served(_accepting()) as server:
            ws = WebSocketWire(await server.wire(), True)
            assert await ws.open('/ws') == 200

    async def test_subprotocol_included_in_200_headers(self):
        async def app(conn, receive, send):
            await receive()
            await send({'type': 'websocket.accept', 'subprotocol': conn.subprotocols[-1]})
            await receive()

        async with served(app) as server:
            ws = await server.websocket(http2=True, fields={'sec-websocket-protocol': 'json, chat'})
            assert ('sec-websocket-protocol', 'chat') in ws.head


# ---------------------------------------------------------------------------
# §5 — Data exchange: WebSocket frames in HTTP/2 DATA frames
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestPermessageDeflateNegotiation:
    """RFC 7692 negotiation over the RFC 8441 handshake (BLA-362)."""

    @pytest.mark.parametrize('extensions, expect_extension, compressed', [
        ('permessage-deflate', True, True),
        ('permessage-deflate; server_max_window_bits=8', False, False),
        ('', False, False),
    ])
    async def test_the_200_answers_the_offer_and_the_round_trip_works(
            self, extensions, expect_extension, compressed):
        """The 200 answers the offer exactly as H1's 101 would — an
        accepted offer echoes the extension line and the round trip
        carries RFC 7692 frames; a declined or absent offer answers
        plain and the plain round trip keeps working."""
        received = {}

        async def app(conn, receive, send):
            await receive()
            await send({'type': 'websocket.accept'})
            event = await receive()
            received.update(event)
            await send({'type': 'websocket.send', 'text': event['text']})
            await receive()

        async with served(app) as server:
            ws = await server.websocket(
                http2=True, fields={'sec-websocket-extensions': extensions} if extensions else None)
            assert any(k == 'sec-websocket-extensions' and v.startswith('permessage-deflate')
                       for k, v in ws.head) == expect_extension, ws.head
            deflated = bytes.fromhex('ca48cdc9c90700')         # "hello", RFC 7692 section 7.2.3.1
            await ws.send(0x40 | WSOpcode.TEXT if compressed else WSOpcode.TEXT,
                          deflated if compressed else b'hello')
            opcode, echoed = await ws.recv()
            assert received.get('text') == 'hello'
            assert (opcode, echoed) == (WSOpcode.TEXT, deflated if compressed else b'hello')


@pytest.mark.asyncio
class TestDataExchange:
    """RFC 6455 frames carried in HTTP/2 DATA frames after the handshake."""

    async def test_text_message_received_by_app(self):
        """A masked RFC 6455 TEXT frame in a DATA frame must arrive as
        websocket.receive with text field."""
        assert await _received(WSOpcode.TEXT, b'hello') == {
            'type': 'websocket.receive', 'text': 'hello', 'bytes': None}

    async def test_binary_message_received_by_app(self):
        """A masked RFC 6455 BINARY frame must arrive as websocket.receive
        with bytes field."""
        assert await _received(WSOpcode.BINARY, b'\x01\x02\x03') == {
            'type': 'websocket.receive', 'text': None, 'bytes': b'\x01\x02\x03'}

    async def test_end_stream_delivers_disconnect(self):
        """A DATA frame with END_STREAM flag must result in websocket.disconnect
        being returned from the app's receive(), and end the stream."""
        events = asyncio.Queue()
        async with served(_accepting(events)) as server:
            ws = await server.websocket(http2=True)
            await ws.wire.send(ws.h2_frame(0, 1, 1))        # orderly closure (RFC 8441 §5)
            async with asyncio.timeout(3):
                assert (await events.get())['type'] == 'websocket.disconnect'
                assert await ws.recv() is None

    async def test_app_send_text_produces_data_frame(self):
        """websocket.send(text='hi') must result in DATA frame bytes on the wire
        containing a valid RFC 6455 TEXT frame payload."""
        async def app(conn, receive, send):
            await receive()
            await send({'type': 'websocket.accept'})
            await send({'type': 'websocket.send', 'text': 'hi'})
            await receive()

        async with served(app) as server:
            ws = await server.websocket(http2=True)
            assert await ws.recv(complete=True) == (WSOpcode.TEXT, b'hi')


# ---------------------------------------------------------------------------
# §4 negative cases — non-WebSocket CONNECT must not enter WS path
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestNegativeCases:
    """CONNECT without :protocol or with wrong :protocol must not trigger RFC 8441."""

    @pytest.mark.parametrize('make_frame,reply_status,label', [
        pytest.param(_make_normal_connect_frame, 200, 'CONNECT without :protocol',
                     id='no-protocol'),
        pytest.param(_make_connect_wrong_protocol_frame, 400, 'CONNECT with :protocol=ftp',
                     id='wrong-protocol'),
    ])
    async def test_connect_without_protocol_not_websocket(self, make_frame, reply_status, label):
        """Extended CONNECT without or with a wrong :protocol must not
        produce a websocket scope."""
        scopes = []

        async def app(conn, receive, send):
            scopes.append(conn.type)
            await send({'type': 'http.response.start', 'status': reply_status, 'headers': []})
            await send({'type': 'http.response.body', 'body': b'', 'more_body': False})

        handler, _, _ = _make_h2_actor(app)
        handler.receive = AsyncMock(side_effect=[
            _client_settings(),
            make_frame(),
            None,
        ])
        await handler.run()

        assert all(t != 'websocket' for t in scopes), (
            f'{label} must not produce websocket scope; got {scopes}')

    async def test_multiple_ws_streams_multiplexed(self):
        """Two concurrent WebSocket streams on the same connection must each
        receive their own scope and messages independently."""
        scopes = []

        async def app(conn, receive, send):
            scopes.append(conn.path)
            await receive()          # websocket.connect
            await send({'type': 'websocket.accept'})
            await receive()          # disconnect (EOF)

        handler, _, _ = _make_h2_actor(app)
        handler.receive = AsyncMock(side_effect=[
            _client_settings(),
            _make_extended_connect_frame(path='/ws/a', stream_id=1),
            _make_extended_connect_frame(path='/ws/b', stream_id=3),
            None,
        ])
        await handler.run()

        assert len(scopes) == 2, f'Expected 2 WS streams; got scopes={scopes}'
        assert '/ws/a' in scopes
        assert '/ws/b' in scopes


@pytest.mark.asyncio
class TestOptInGating:
    """BB_H2_ENABLE_WEBSOCKET gates the entire RFC 8441 path."""

    async def test_settings_omits_enable_connect_when_disabled(self, monkeypatch):
        """With BB_H2_ENABLE_WEBSOCKET unset, the initial SETTINGS frame
        MUST NOT carry SETTINGS_ENABLE_CONNECT_PROTOCOL=1."""
        monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '0')
        handler, _, _ = _make_h2_actor()
        handler.receive = AsyncMock(return_value=None)
        await handler.run()

        first_frame = handler.send_frame.call_args_list[0].args[0]
        assert first_frame.FrameType() == FrameTypes.SETTINGS
        raw = first_frame.save()
        assert b'\x00\x08\x00\x00\x00\x01' not in raw, (
            'SETTINGS must not advertise ENABLE_CONNECT_PROTOCOL when disabled')

    async def test_extended_connect_rejected_with_rst_when_disabled(self, monkeypatch):
        """An Extended CONNECT request received while RFC 8441 support is off
        MUST be answered with RST_STREAM(PROTOCOL_ERROR); the app handler
        MUST NOT be invoked."""
        monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '0')
        called = []

        async def app(conn, receive, send):
            called.append(conn)

        handler, _, _ = _make_h2_actor(app)
        handler.receive = AsyncMock(side_effect=[
            _client_settings(),
            _make_extended_connect_frame(),
            None,
        ])
        await handler.run()

        assert called == [], 'app handler must not be invoked when WS-over-h2 is off'
        rst_seen = any(
            getattr(call.args[0], 'FrameType', lambda: None)() == FrameTypes.RST_STREAM
            for call in handler.send_frame.call_args_list
        )
        assert rst_seen, 'Server must send RST_STREAM in response to disallowed Extended CONNECT'


# ---------------------------------------------------------------------------
# §6 — BB_H2_WS_MAX_STREAMS_PER_CONNECTION stream-exhaustion guard
# ---------------------------------------------------------------------------

from blackbull.protocol.frame_types import ErrorCodes  # noqa: E402


def _rst_calls(handler) -> list:
    """Return (stream_id, error_code) tuples for every RST_STREAM frame
    the actor emitted via ``send_frame``."""
    out = []
    for call in handler.send_frame.call_args_list:
        f = call.args[0]
        if (hasattr(f, 'FrameType')
                and f.FrameType() == FrameTypes.RST_STREAM):
            out.append((f.stream_id, getattr(f, 'error_code', None)))
    return out


@pytest.mark.asyncio
class TestWebSocketStreamCap:
    """``BB_H2_WS_MAX_STREAMS_PER_CONNECTION`` caps the number of in-flight
    Extended CONNECT streams per HTTP/2 connection.  This defends against
    stream-exhaustion DoS — without the cap, an attacker can hold
    ``BB_H2_MAX_CONCURRENT_STREAMS`` (default 100) idle WS streams per
    connection across an unbounded ``BB_MAX_CONNECTIONS`` (default 0).

    Tests use a *blocking* ASGI app so the WS handler tasks stay alive
    while the receive loop processes subsequent Extended CONNECT frames;
    ``asyncio.wait_for`` then bounds the test and cancels still-pending
    WS tasks cleanly through the TaskGroup.
    """

    @staticmethod
    def _blocking_app():
        async def app(conn, receive, send):
            # Park forever — handler.run() will be cancelled by wait_for.
            await asyncio.Event().wait()
        return app

    async def test_ws_streams_within_cap_are_accepted(self, monkeypatch):
        """With cap=5, five Extended CONNECT streams must all be accepted
        — no RST_STREAM emitted."""
        monkeypatch.setenv('BB_H2_WS_MAX_STREAMS_PER_CONNECTION', '5')

        handler, _, _ = _make_h2_actor(app=self._blocking_app())
        handler.receive = AsyncMock(side_effect=[
            _client_settings(),
            *(_make_extended_connect_frame(stream_id=1 + 2 * i)
              for i in range(5)),
            None,
        ])
        try:
            await asyncio.wait_for(handler.run(), timeout=1.0)
        except (asyncio.TimeoutError, TimeoutError):
            # Expected — blocking app keeps WS tasks alive; cancel via timeout.
            pass

        rsts = _rst_calls(handler)
        assert rsts == [], (
            f'no streams should be refused within the cap; got RSTs={rsts}')

    async def test_ws_streams_exceeding_cap_are_refused(self, monkeypatch):
        """With cap=5, the 6th Extended CONNECT must receive
        ``RST_STREAM(REFUSED_STREAM)``."""
        monkeypatch.setenv('BB_H2_WS_MAX_STREAMS_PER_CONNECTION', '5')

        handler, _, _ = _make_h2_actor(app=self._blocking_app())
        # Streams 1, 3, 5, 7, 9 are within cap; stream 11 is the 6th.
        handler.receive = AsyncMock(side_effect=[
            _client_settings(),
            *(_make_extended_connect_frame(stream_id=1 + 2 * i)
              for i in range(6)),
            None,
        ])
        try:
            await asyncio.wait_for(handler.run(), timeout=1.0)
        except (asyncio.TimeoutError, TimeoutError):
            pass  # expected — receive iterator exhausted, run() spins until timeout

        rsts = _rst_calls(handler)
        refused = [(sid, ec) for sid, ec in rsts
                   if ec == ErrorCodes.REFUSED_STREAM]
        # Exactly the 6th stream (id 11) must be refused; the first 5 pass.
        assert refused == [(11, ErrorCodes.REFUSED_STREAM)], (
            f'the 6th Extended CONNECT must be RST_STREAM(REFUSED_STREAM); '
            f'got refused={refused}, all RSTs={rsts}')

    async def test_ws_stream_cap_is_per_connection(self, monkeypatch):
        """The cap is per-connection (per HTTP2Actor instance) — two
        independent connections each get their own quota."""
        monkeypatch.setenv('BB_H2_WS_MAX_STREAMS_PER_CONNECTION', '5')

        async def drive_connection() -> list:
            handler, _, _ = _make_h2_actor(app=self._blocking_app())
            handler.receive = AsyncMock(side_effect=[
                _client_settings(),
                *(_make_extended_connect_frame(stream_id=1 + 2 * i)
                  for i in range(5)),
                None,
            ])
            try:
                await asyncio.wait_for(handler.run(), timeout=1.0)
            except (asyncio.TimeoutError, TimeoutError):
                pass  # expected — receive iterator exhausted, run() spins until timeout
            return _rst_calls(handler)

        # Run two independent actors; both should accept 5 streams each.
        rsts_a, rsts_b = await asyncio.gather(
            drive_connection(), drive_connection())
        assert rsts_a == [] and rsts_b == [], (
            f'cap must be per-connection, not global; '
            f'actor A RSTs={rsts_a}, actor B RSTs={rsts_b}')

    async def test_cap_zero_disables_per_connection_limit(self, monkeypatch):
        """``BB_H2_WS_MAX_STREAMS_PER_CONNECTION=0`` disables the cap —
        well beyond 5 Extended CONNECTs must all be accepted (subject only
        to ``BB_H2_MAX_CONCURRENT_STREAMS``)."""
        monkeypatch.setenv('BB_H2_WS_MAX_STREAMS_PER_CONNECTION', '0')

        n = 20
        handler, _, _ = _make_h2_actor(app=self._blocking_app())
        handler.receive = AsyncMock(side_effect=[
            _client_settings(),
            *(_make_extended_connect_frame(stream_id=1 + 2 * i)
              for i in range(n)),
            None,
        ])
        try:
            await asyncio.wait_for(handler.run(), timeout=1.0)
        except (asyncio.TimeoutError, TimeoutError):
            pass  # expected — receive iterator exhausted, run() spins until timeout

        rsts = _rst_calls(handler)
        refused = [r for r in rsts if r[1] == ErrorCodes.REFUSED_STREAM]
        assert refused == [], (
            f'with cap=0, no Extended CONNECT should be REFUSED_STREAM; '
            f'got refused={refused}')


# ---------------------------------------------------------------------------
# §5 — a WebSocket stream holds at most one window unconsumed
# ---------------------------------------------------------------------------

from blackbull.server.http2_ws import HTTP2StreamReader  # noqa: E402
from blackbull.server.recipient import IncompleteReadError  # noqa: E402


@pytest.mark.asyncio
async def test_data_past_a_websocket_streams_window_is_reset():
    """RST_STREAM(FLOW_CONTROL_ERROR), and the codec parked on the stream wakes."""
    from blackbull.protocol.stream import Stream, StreamState  # noqa: PLC0415

    handler, _, _ = _make_h2_actor()
    handler.receive = AsyncMock(return_value=None)
    await handler.run()
    handler.send_frame.reset_mock()
    stream = Stream(stream_id=1, parent=handler.root_stream)
    stream.state = StreamState.OPEN
    handler.root_stream.add_child(1)

    async def credit(n):
        pass

    reader = HTTP2StreamReader(4, credit)
    handler._recipients[1] = reader
    await handler._on_data_frame(
        handler.factory.load(_make_ws_data_frame(b'payload-bytes')), stream)

    rsts = [c.args[0] for c in handler.send_frame.call_args_list
            if c.args[0].FrameType() == FrameTypes.RST_STREAM]
    assert [r.error_code for r in rsts] == [ErrorCodes.FLOW_CONTROL_ERROR]
    with pytest.raises(IncompleteReadError):
        await asyncio.wait_for(reader.readexactly(1), 1)


# ---------------------------------------------------------------------------
# Application accept headers on the 200 (BLA-378)
# ---------------------------------------------------------------------------

class TestAcceptHeadersOnThe200:
    def _headers_200(self, app):
        async def main():
            async with served(app) as server:
                ws = WebSocketWire(await server.wire(), True)
                return ws.head if await ws.open('/ws') == 200 else None

        return asyncio.run(main())

    def test_accept_headers_reach_the_200_in_order(self):
        async def app(conn, receive, send):
            await receive()
            await send({'type': 'websocket.accept', 'subprotocol': None,
                        'headers': [[b'set-cookie', b'a=1'],
                                    [b'x-mid', b'm'],
                                    [b'set-cookie', b'b=2']]})
            await receive()

        found = self._headers_200(app)
        assert found is not None
        want = [('set-cookie', 'a=1'), ('x-mid', 'm'), ('set-cookie', 'b=2')]
        assert [kv for kv in found if kv in want] == want

    def test_a_native_accept_header_reaches_the_200(self):
        from blackbull.native import NativeWSMessage

        async def app(conn, receive, send):
            await receive()
            await send(NativeWSMessage.accept(None, [(b'x-review', b'ok')]))
            await receive()

        found = self._headers_200(app)
        assert found is not None
        assert ('x-review', 'ok') in found

    def test_an_invalid_header_value_is_refused(self):
        async def app(conn, receive, send):
            await receive()
            await send({'type': 'websocket.accept', 'subprotocol': None,
                        'headers': [[b'x-review', b'ok\r\ninjected: 1']]})
            await receive()

        assert self._headers_200(app) is None

    def test_a_reserved_protocol_header_is_refused(self):
        async def app(conn, receive, send):
            await receive()
            await send({'type': 'websocket.accept', 'subprotocol': None,
                        'headers': [[b'sec-websocket-accept', b'evil']]})
            await receive()

        assert self._headers_200(app) is None
