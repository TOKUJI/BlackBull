import socket

import pytest
from beartype.roar import BeartypeCallHintParamViolation

from blackbull import BlackBull, WebSocket
from blackbull.client import HTTP1Client, HTTP2Client, WebSocketClient, WebSocketH2Client
from blackbull.server.listener import Listener, Tcp
from blackbull.utils import Scheme
from tests.harness import served

pytestmark = pytest.mark.asyncio


def _app():
    app = BlackBull()

    @app.route(path='/')
    async def echo(conn):
        return conn.headers.get(b'x-test') or conn.headers.get(b'host')

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def websocket(ws: WebSocket):
        await ws.accept()
        await ws.send_text('ok')
        await ws.close()

    return app


@pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client])
async def test_bad_input_leaves_connection_usable(client_type):
    async with served(_app()) as server, client_type('127.0.0.1', server.server.port) as client:
        for method, path in [('G ET', '/'), ('GET\r', '/'), ('GET', '/a b'),
                             ('GET', '/\n'), ('GET', '/\x00'), ('GET', '/\x7f')]:
            with pytest.raises(ValueError):
                await client.request(method, path)
        for name, value in [(b':path', b'/'), ('x bad', 'a'), ('x', 'a\rb'),
                            (b'x', b'\n'), (b'x', b'\0'), ('', 'empty')]:
            with pytest.raises(ValueError):
                await client.request('GET', '/', headers=[('a', 'ok')] * 16 + [(name, value)])
        for body in ('text', None):
            with pytest.raises((TypeError, BeartypeCallHintParamViolation), match='bytes'):
                await client.request('POST', '/', body=body)
        for value in ('text', b'\xff', 'café'):
            response = await client.request('GET', '/', headers=[('X-Test', value)])
            assert response.body == (value.encode() if isinstance(value, str) else value)


async def test_h2_refuses_connection_fields_before_sending():
    async with served(_app()) as server, HTTP2Client('127.0.0.1', server.server.port) as client:
        for field in [('Connection', 'close'), ('transfer-encoding', 'chunked'), ('te', 'gzip'),
                      ('x', ' leading'), ('x', 'trailing\t')]:
            with pytest.raises(ValueError):
                await client.request('GET', '/', headers=[field])
        assert (await client.request('GET', '/', headers=[('te', 'trailers')])).status == 200


@pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client, WebSocketClient])
async def test_invalid_authority_at_construction(client_type):
    with pytest.raises(ValueError):
        client_type('host\r\nx: bad', 80)


@pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client, WebSocketClient, WebSocketH2Client])
@pytest.mark.parametrize('host,expected', [('127.0.0.1', '127.0.0.1'), ('::1', '[::1]')])
async def test_authority_and_websocket_retry(client_type, host, expected, monkeypatch):
    if host == '::1' and not socket.has_ipv6:
        pytest.skip('IPv6 unavailable')
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
    async with served(_app(), listeners=[Listener(Tcp(0, host))]) as server:
        port = server.server.port
        async with client_type(host, port) as client:
            if isinstance(client, (HTTP1Client, HTTP2Client)):
                assert (await client.request('GET', '/')).body == f'{expected}:{port}'.encode()
                return
            with pytest.raises(ValueError):
                await client.connect('/ws\r')
            if isinstance(client, WebSocketClient):
                with pytest.raises(ValueError):
                    await client.connect('/ws', subprotocols=[b'bad,token'])
            async with await client.connect('/ws') as session:
                assert await session.receive() == 'ok'
