"""``Server.stop`` drains every connection the way a retiring reload worker does.

HTTP/2 goes away in two steps (RFC 9113 §6.8): GOAWAY with 2^31-1 and a PING,
then, once the PING is answered, GOAWAY with the last stream served; a later
stream is refused, and the connection closes when what it admitted is done.
A WebSocket is told the server is going away (1001); a connection awaiting a
request closes at once.
"""
import asyncio
import ssl
import struct
import time

import pytest
from hpack import Decoder

from blackbull import BlackBull
from blackbull.client import WebSocketClient, WebSocketH2Client
from blackbull.env import reset_settings_cache
from blackbull.native import NativeResponse, NativeWSMessage
from blackbull.protocol.frame_types import ErrorCodes, FrameTypes
from blackbull.server.ws_codec import WSOpcode
from blackbull.utils import Scheme
from tests.caps._drive import WS_UPGRADE
from tests.conformance.http2._harness import _make_h2_frame, _make_headers_frame, h2_connect
from tests.harness import read_h2_frame, served

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

GOAWAY, PING, HEADERS, RST = (FrameTypes.GOAWAY.value[0], FrameTypes.PING.value[0],
                              FrameTypes.HEADERS.value[0], FrameTypes.RST_STREAM.value[0])


def _app() -> BlackBull:
    app = BlackBull()

    @app.route(path='/slow')
    async def slow(conn):
        await asyncio.sleep(0.5)
        return b'slow'

    @app.route(path='/fast')
    async def fast(conn):
        return b'fast'

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})
        while (await receive())['type'] != 'websocket.disconnect':
            pass

    return app


def _get(stream_id: int, path: bytes) -> bytes:
    return _make_headers_frame(stream_id, end_stream=True, fields=[
        (b':method', b'GET'), (b':scheme', b'http'), (b':path', path), (b':authority', b'a')])


async def test_http2_goes_away_in_two_steps():
    async with served(_app()) as server:
        wire = await h2_connect(server)
        await wire.send(_get(1, b'/slow'))
        await asyncio.sleep(0.1)
        stop = asyncio.create_task(server.server.stop(drain_timeout=5.0))
        decoder, seen = Decoder(), []
        # Inside the drain timeout: the connection closes once what it admitted is done.
        async with asyncio.timeout(3):
            while True:
                try:
                    kind, flags, stream_id, payload = await read_h2_frame(wire.reader)
                except (asyncio.IncompleteReadError, ConnectionError):
                    seen.append('EOF')
                    break
                if kind == GOAWAY:
                    last, code = struct.unpack('>II', payload[:8])
                    seen.append(('GOAWAY', last, ErrorCodes(code)))
                    if last != 2**31 - 1:
                        await wire.send(_get(5, b'/fast'))       # past the final GOAWAY
                elif kind == PING and not flags & 1:
                    seen.append('PING')
                    # Another ACK is no answer; stream 3 was in flight before
                    # the client saw the first GOAWAY; then the answer.
                    await wire.send(_make_h2_frame(FrameTypes.PING, 1, 0, b'other\x00\x00\x00')
                                    + _get(3, b'/fast')
                                    + _make_h2_frame(FrameTypes.PING, 1, 0, payload))
                elif kind == HEADERS:
                    seen.append(('HEADERS', stream_id,
                                 dict(decoder.decode(payload, raw=True))[b':status']))
                elif kind == RST:
                    seen.append(('RST', stream_id, ErrorCodes(int.from_bytes(payload, 'big'))))
        await stop
    assert seen[:2] == [('GOAWAY', 2**31 - 1, ErrorCodes.NO_ERROR), 'PING']
    assert ('GOAWAY', 3, ErrorCodes.NO_ERROR) in seen
    assert ('RST', 5, ErrorCodes.REFUSED_STREAM) in seen
    assert {('HEADERS', 1, b'200'), ('HEADERS', 3, b'200')} <= set(seen)
    assert seen[-1] == 'EOF'


async def _goaways_until_closed(wire, told: asyncio.Event | None = None) -> list[int]:
    """Answer the drain's PING; the last stream of each GOAWAY until EOF."""
    seen = []
    while True:
        try:
            kind, flags, _, payload = await read_h2_frame(wire.reader)
        except (asyncio.IncompleteReadError, ConnectionError):
            return seen
        if kind == GOAWAY:
            seen.append(int.from_bytes(payload[:4], 'big'))
            if told is not None:
                told.set()
        elif kind == PING and not flags & 1:
            await wire.send(_make_h2_frame(FrameTypes.PING, 1, 0, payload))


async def test_a_connection_that_reaches_its_protocol_after_the_drain_began_is_told():
    app, held, release = _app(), asyncio.Event(), asyncio.Event()
    accepted = []

    @app.intercept('connection_accepted')
    async def hold_the_second(event):
        accepted.append(event)
        if len(accepted) == 2:
            held.set()
            await release.wait()

    async with served(app) as server:
        first = await h2_connect(server)
        await first.send(_get(1, b'/slow'))
        second = await server.wire()
        await second.send(b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n' + _make_h2_frame(FrameTypes.SETTINGS))
        await asyncio.wait_for(held.wait(), 5)
        told = asyncio.Event()
        first_goaways = asyncio.create_task(_goaways_until_closed(first, told))
        stop = asyncio.create_task(server.server.stop(drain_timeout=5.0))
        async with asyncio.timeout(3):
            await told.wait()       # the drain has begun
            release.set()
            assert await _goaways_until_closed(second) == [2**31 - 1, 0]
            assert await first_goaways == [2**31 - 1, 1]
        await stop


@pytest.fixture
def h2_ws(monkeypatch):
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
    reset_settings_cache()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.set_alpn_protocols(['h2'])
    return ctx


@pytest.mark.parametrize('client_type', [WebSocketClient, WebSocketH2Client], ids=['h1', 'h2'])
async def test_a_websocket_is_told_the_server_is_going_away(client_type, h2_ws):
    tls = h2_ws if client_type is WebSocketH2Client else None
    async with served(_app(), tls=tls is not None) as server:
        async with client_type('127.0.0.1', server.server.port, ssl=tls) as client:
            ws = await asyncio.wait_for(client.connect('/ws'), 5)
            stop = asyncio.create_task(server.server.stop(drain_timeout=5.0))
            message = await asyncio.wait_for(ws.receive(), 5)
            await stop
    if client_type is WebSocketH2Client:
        assert message == (WSOpcode.CLOSE, struct.pack('>H', 1001))
    else:
        assert message == {'type': 'websocket.disconnect', 'code': 1001}


def _blocked_sender_app(payload: bytes, sending: asyncio.Event, sent: asyncio.Event) -> BlackBull:
    app = BlackBull()

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws(conn, receive, send):
        await receive()
        await send(NativeWSMessage.accept())
        sending.set()
        await send(NativeWSMessage.binary_message(payload))
        sent.set()
        await asyncio.Event().wait()

    return app


@pytest.mark.parametrize('h2', [False, True], ids=['h1', 'h2'])
async def test_a_send_in_progress_finishes_before_going_away(h2, h2_ws):
    """The peer is not reading, so the send waits for backpressure or flow-control
    credit when the stop begins; the message still arrives whole, then 1001."""
    payload = bytes(range(256)) * (262144 if not h2 else 1024)
    sending, sent = asyncio.Event(), asyncio.Event()
    async with served(_blocked_sender_app(payload, sending, sent), tls=h2) as server:
        if h2:
            async with WebSocketH2Client('127.0.0.1', server.server.port, ssl=h2_ws) as client:
                ws = await asyncio.wait_for(client.connect('/ws'), 5)
                await asyncio.wait_for(sending.wait(), 5)
                await asyncio.sleep(0.2)
                assert not sent.is_set()
                stop = asyncio.create_task(server.server.stop(drain_timeout=5.0))
                await asyncio.sleep(0.2)
                assert await ws.receive() == (WSOpcode.BINARY, payload)
                assert await ws.receive() == (WSOpcode.CLOSE, struct.pack('>H', 1001))
                await stop
            return
        wire = await server.wire()
        await wire.send(WS_UPGRADE)
        assert (await wire.response()).status == 101
        await asyncio.wait_for(sending.wait(), 5)
        await asyncio.sleep(0.2)
        assert not sent.is_set()
        stop = asyncio.create_task(server.server.stop(drain_timeout=5.0))
        await asyncio.sleep(0.2)
        assert await wire.recv_exactly(10) == b'\x82\x7f' + len(payload).to_bytes(8, 'big')
        assert await wire.recv_exactly(len(payload)) == payload
        assert await wire.recv_exactly(4) == b'\x88\x02' + struct.pack('>H', 1001)
        await stop


@pytest.mark.parametrize('close', [
    NativeWSMessage.close(1000), {'type': 'websocket.close', 'code': 1000},
], ids=['native', 'dict'])
async def test_stop_after_application_close_sends_one_close(close):
    app = BlackBull()

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws(conn, receive, send):
        await receive()
        await send(NativeWSMessage.accept())
        await send(close)
        await asyncio.Event().wait()

    async with served(app) as server:
        wire = await server.wire()
        await wire.send(WS_UPGRADE)
        assert (await wire.response()).status == 101
        assert await wire.recv_exactly(4) == bytes.fromhex('88 02 03 e8')
        await server.server.stop(drain_timeout=5.0)
        assert await wire.recv_all() == b''


@pytest.mark.parametrize(('head_sent', 'request_head'), [
    (False, b'GET /hold HTTP/1.1\r\nHost: x\r\n\r\n'),
    (True, b'GET /hold HTTP/1.1\r\nHost: x\r\n\r\n'),
    (False, b'POST /hold HTTP/1.1\r\nHost: x\r\nContent-Length: 4096\r\n\r\n'),
], ids=['before-head', 'after-head', 'unread-body'])
async def test_http1_finishes_current_response_during_stop(head_sent, request_head):
    app = _app()
    active, finish = asyncio.Event(), asyncio.Event()
    requests = []

    @app.route(path='/hold', methods=['GET', 'POST'])
    async def hold(conn, receive, send):
        requests.append(conn.path)
        if head_sent:
            await send(NativeResponse(header=[(b'content-length', b'2')],
                                      body=b'o', more_body=True))
        active.set()
        await finish.wait()
        if head_sent:
            await send(NativeResponse(body=b'k'))
        else:
            await send(NativeResponse.complete(200, [], b'ok'))

    async with served(app) as server:
        wire = await server.wire()
        ws = await server.wire()
        await ws.send(WS_UPGRADE)
        assert (await ws.response()).status == 101
        await wire.send(request_head)
        await asyncio.wait_for(active.wait(), 2)
        if head_sent:
            head = await wire.recv_until()
            assert b'connection: close' not in head.lower()
            assert await wire.recv_exactly(1) == b'o'
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(server.server.stop(drain_timeout=5.0))
            try:
                # The WebSocket close marks the start of the server drain.
                assert await ws.recv_exactly(4) == bytes.fromhex('88 02 03 e9')
                if request_head.startswith(b'GET'):
                    await wire.send(request_head)
            finally:
                finish.set()
            if head_sent:
                assert await wire.recv_exactly(1) == b'k'
            else:
                response = await wire.response()
                assert response.status == 200
                assert response.body == b'ok'
                assert response.header(b'connection') == b'close'
            assert await asyncio.wait_for(wire.closed(), 2)
    assert requests == ['/hold']


@pytest.mark.parametrize('first', [b'', b'GET /fast HTTP/1.1\r\nHost: x\r\n\r\n'],
                         ids=['said-nothing', 'between-requests'])
async def test_a_connection_awaiting_a_request_closes_gracefully_at_once(first, monkeypatch):
    monkeypatch.setenv('BB_HEADER_TIMEOUT', '60')
    monkeypatch.setenv('BB_KEEP_ALIVE_TIMEOUT', '60')
    reset_settings_cache()
    async with served(_app()) as server:
        wire = await server.wire()
        if first:
            await wire.send(first)
            assert (await wire.response()).body == b'fast'
        else:
            await asyncio.sleep(0.1)
        stop = asyncio.create_task(server.server.stop(drain_timeout=30.0))
        async with asyncio.timeout(2):
            assert await wire.reader.read() == b''
            # A request that raced the close is read off, not answered with a reset.
            for _ in range(2):
                await wire.send(b'GET /fast HTTP/1.1\r\nHost: x\r\n\r\n')
                await asyncio.sleep(0.05)
            await stop
