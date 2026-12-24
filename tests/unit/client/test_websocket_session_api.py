"""One WebSocket client session and one API on HTTP/1.1 and HTTP/2 (BLA-556).

Every case runs against a real server through both clients; the session
speaks the server ``WebSocket``'s names and types.
"""
import asyncio
import json
import ssl
from contextlib import asynccontextmanager

import pytest

from blackbull import BlackBull, WebSocket
from blackbull.client import WebSocketClient, WebSocketH2Client, WebSocketSession
from blackbull.env import reset_settings_cache
from blackbull.utils import Scheme
from blackbull.websocket import WebSocketDisconnect
from tests.harness import served


def _app():
    app = BlackBull()

    @app.route(path='/echo', scheme=Scheme.websocket)
    async def echo(ws: WebSocket):
        await ws.accept()
        async for message in ws:
            await ws.send(message)

    @app.route(path='/bye', scheme=Scheme.websocket)
    async def bye(ws: WebSocket):
        await ws.accept()
        await ws.send_text('bye')
        await ws.close(4001)

    return app


@asynccontextmanager
async def _session(transport: str, path: str):
    async with served(_app(), tls=transport == 'h2') as server:
        port = server.server.port
        if transport == 'h2':
            tls = ssl.create_default_context()
            tls.check_hostname, tls.verify_mode = False, ssl.CERT_NONE
            tls.set_alpn_protocols(['h2'])
            client = WebSocketH2Client('127.0.0.1', port, ssl=tls)
        else:
            client = WebSocketClient('127.0.0.1', port)
        async with client:
            yield await client.connect(path)


async def _text(ws):
    await ws.send_text('hé')
    assert await ws.receive() == 'hé'
    await ws.send_text('again')
    assert await ws.receive_text() == 'again'


async def _bytes(ws):
    await ws.send_bytes(b'\x00\xff')
    assert await ws.receive_bytes() == b'\x00\xff'


async def _send_by_type(ws):
    await ws.send('a')
    await ws.send(b'b')
    assert [await ws.receive(), await ws.receive()] == ['a', b'b']


async def _json(ws):
    await ws.send_json({'a': 1})
    assert await ws.receive_json() == {'a': 1}
    await ws.send_json([2], binary=True)
    assert await ws.receive_bytes() == json.dumps([2]).encode()


async def _type_guard(ws):
    await ws.send_bytes(b'x')
    with pytest.raises(TypeError):
        await ws.receive_text()


async def _ping(ws):
    await ws.ping(b'p')
    await ws.send_text('after')
    assert await ws.receive() == 'after'


async def _peer_close(ws):
    assert await ws.receive() == 'bye'
    with pytest.raises(WebSocketDisconnect) as closed:
        await ws.receive()
    assert closed.value.code == 4001


async def _iterate(ws):
    assert [message async for message in ws] == ['bye']


async def _close(ws):
    await ws.close()
    with pytest.raises(RuntimeError):
        await ws.send_text('late')


async def _close_beside_a_reader(ws):
    reading = asyncio.ensure_future(ws.receive())
    await asyncio.sleep(0)
    async with asyncio.timeout(2):
        await ws.close()
    with pytest.raises(WebSocketDisconnect):
        await reading


CASES = {
    'text': ('/echo', _text),
    'bytes': ('/echo', _bytes),
    'send-by-type': ('/echo', _send_by_type),
    'json': ('/echo', _json),
    'type-guard': ('/echo', _type_guard),
    'ping': ('/echo', _ping),
    'peer-close': ('/bye', _peer_close),
    'async-for': ('/bye', _iterate),
    'close': ('/echo', _close),
    'close-beside-a-reader': ('/echo', _close_beside_a_reader),
}


@pytest.fixture
def h2_websocket(monkeypatch):
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
    reset_settings_cache()
    yield
    reset_settings_cache()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize('transport', ['h1', 'h2'])
@pytest.mark.parametrize('case', sorted(CASES))
async def test_one_session_api_on_both_transports(h2_websocket, transport, case):
    path, check = CASES[case]
    async with _session(transport, path) as ws:
        assert type(ws) is WebSocketSession
        await check(ws)


def test_the_http2_session_name_is_a_deprecated_alias():
    import blackbull.client

    with pytest.warns(DeprecationWarning, match='WebSocketH2Session.*WebSocketSession'):
        alias = blackbull.client.WebSocketH2Session
    assert alias is WebSocketSession
