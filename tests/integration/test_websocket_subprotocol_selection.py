"""Both transports pick the first offered subprotocol that the app lists in
``available_ws_protocols``, unless the handler names one (RFC 6455 §4.2.2,
RFC 8441 §5), and ``websocket_connected`` reports the one committed."""
import asyncio

import pytest
from hpack import Decoder

from blackbull import BlackBull
from blackbull.env import reset_settings_cache
from blackbull.protocol.frame_types import FrameTypes
from blackbull.utils import Scheme
from tests.conformance.http2._harness import _make_headers_frame, h2_connect
from tests.harness import read_h2_frame, served

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _app(named: str | bytes | None, reported: list) -> BlackBull:
    app = BlackBull()
    app.available_ws_protocols = ['chat', 'superchat']

    @app.on('websocket_connected')
    async def connected(event):
        reported.append(event.detail['subprotocol'])

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept', **({'subprotocol': named} if named else {})})
        await receive()

    return app


async def _http1(server, offer: bytes) -> tuple[int, bytes | None]:
    wire = await server.wire()
    await wire.send(b'GET /ws HTTP/1.1\r\nHost: a\r\nUpgrade: websocket\r\n'
                    b'Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n'
                    b'Sec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: ' + offer + b'\r\n\r\n')
    response = await wire.response(head=True)
    return response.status, response.header(b'sec-websocket-protocol')


async def _http2(server, offer: bytes) -> tuple[int, bytes | None]:
    wire = await h2_connect(server)
    await wire.send(_make_headers_frame(1, fields=[
        (b':method', b'CONNECT'), (b':protocol', b'websocket'), (b':scheme', b'http'),
        (b':path', b'/ws'), (b':authority', b'a'), (b'sec-websocket-version', b'13'),
        (b'sec-websocket-protocol', offer)]))
    async with asyncio.timeout(5):
        while True:
            kind, _, stream_id, payload = await read_h2_frame(wire.reader)
            if kind == FrameTypes.HEADERS.value[0] and stream_id == 1:
                fields = dict(Decoder().decode(payload, raw=True))
                return int(fields[b':status']), fields.get(b'sec-websocket-protocol')


@pytest.mark.parametrize('transport,accepted', [(_http1, 101), (_http2, 200)],
                         ids=['http1', 'http2'])
@pytest.mark.parametrize('offer,named,selected', [
    (b'superchat, chat', None, b'superchat'),
    (b'other', None, None),
    (b'chat, superchat', 'superchat', b'superchat'),
    (b'chat, superchat', b'superchat', b'superchat'),
], ids=['the first offer listed', 'no offer listed', 'the handler names one',
        'the handler names one in bytes'])
async def test_both_transports_select_the_same_subprotocol(
        monkeypatch, transport, accepted, offer, named, selected):
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
    reset_settings_cache()
    reported = []
    async with served(_app(named, reported)) as server:
        assert await transport(server, offer) == (accepted, selected)
    assert reported == [selected and selected.decode()]
