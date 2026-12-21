import pytest
from hpack import Decoder, Encoder

from blackbull import BlackBull
from blackbull.client import HTTP1Client, HTTP2Client
from blackbull.env import reset_settings_cache
from blackbull.middleware import CORS
from tests.conformance.http2._harness import h2_connect, h2_section, h2_terminal
from tests.harness import served

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@pytest.mark.parametrize('force_asgi', [False, True])
@pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client])
@pytest.mark.parametrize('allow_headers', ['*', ['authorization', 'x-token']])
async def test_credentialed_preflight_and_actual_request(
        monkeypatch, force_asgi, client_type, allow_headers):
    monkeypatch.setenv('BB_FORCE_ASGI_SCOPE', '1' if force_asgi else '0')
    reset_settings_cache()
    app = BlackBull()
    app.use(CORS(allow_origins=['https://example.com'], allow_credentials=True,
                 allow_headers=allow_headers))

    @app.route(path='/data')
    async def data(conn):
        return 'ok'

    try:
        async with served(app) as server:
            async with client_type('127.0.0.1', server.server.port) as client:
                for requested in ((b'Authorization', b'X-Token, authorization'), (b'x-token',)):
                    reply = await client.request('OPTIONS', '/data', headers=[
                        (b'origin', b'https://example.com'),
                        (b'access-control-request-method', b'GET'),
                    ] + [(b'access-control-request-headers', value) for value in requested])
                    assert reply.status == 200
                    assert reply.body == b''
                    expected = b','.join(requested) if allow_headers == '*' else b'authorization,x-token'
                    actual = reply.headers.get(b'access-control-allow-headers')
                    assert {name.strip().lower() for name in actual.split(b',')} == {
                        name.strip().lower() for name in expected.split(b',')}
                    assert reply.headers.get(b'access-control-allow-credentials') == b'true'
                reply = await client.request('GET', '/data', headers=[
                    (b'origin', b'https://example.com'), (b'cookie', b'session=test'),
                ])
                assert reply.status == 200
                assert reply.body == b'ok'
                assert reply.headers.get(b'access-control-allow-origin') == b'https://example.com'
                assert reply.headers.get(b'access-control-allow-credentials') == b'true'
    finally:
        reset_settings_cache()



async def _h1_reply(server, method: bytes, fields: bytes):
    wire = await server.wire()
    await wire.send(method + b' /data HTTP/1.1\r\nhost: x\r\n' + fields + b'\r\n')
    reply = await wire.response()
    return reply.status, reply.header(b'access-control-allow-origin')


async def _h2_reply(server, method: bytes, fields: bytes):
    wire = await h2_connect(server)
    headers = [(b':method', method), (b':scheme', b'http'), (b':path', b'/data'), (b':authority', b'x')]
    headers += [tuple(line.split(b': ', 1)) for line in fields.split(b'\r\n') if line]
    await wire.send(h2_section(Encoder().encode(headers)))
    reply, _ = await h2_terminal(wire, 1, Decoder())
    reply = dict(reply)
    return int(reply[b':status']), reply.get(b'access-control-allow-origin')


@pytest.mark.asyncio
@pytest.mark.parametrize('force_asgi', [False, True])
@pytest.mark.parametrize('exchange', [_h1_reply, _h2_reply])
@pytest.mark.parametrize('origins,allow_origin', [(['*'], b'*'), (['https://example.com'], None)])
async def test_an_origin_that_is_not_utf8_is_answered(monkeypatch, force_asgi, exchange, origins, allow_origin):
    monkeypatch.setenv('BB_FORCE_ASGI_SCOPE', '1' if force_asgi else '0')
    reset_settings_cache()
    app = BlackBull()
    app.use(CORS(allow_origins=origins))

    @app.route(path='/data')
    async def data(conn):
        return 'ok'

    fields = b'origin: \xff\r\naccess-control-request-method: GET\r\n'
    try:
        async with served(app) as server:
            # A preflight from a disallowed origin reaches the app, which has no OPTIONS route.
            assert await exchange(server, b'OPTIONS', fields) == (200 if allow_origin else 405, allow_origin)
            assert await exchange(server, b'GET', fields) == (200, allow_origin)
    finally:
        reset_settings_cache()
