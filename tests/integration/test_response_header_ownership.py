"""A request can add fields without changing the response used by the next one."""
import pytest

from blackbull import BlackBull, QUERY
from blackbull.client import HTTP1Client, HTTP2Client
from blackbull.middleware import CORS, Cache, Compression, TrustedProxy
from blackbull.native import NativeResponse
from blackbull.testing import TestClient
from tests.harness import served

pytestmark = pytest.mark.integration


def _app(response, *middleware):
    app = BlackBull()
    for mw in middleware:
        app.use(mw)

    @app.route(path='/item')
    async def item(conn, receive, send):
        await send(response)

    return app


@pytest.mark.parametrize('middleware', [Cache, Compression, TrustedProxy, CORS])
@pytest.mark.parametrize('encoding', ['identity', 'gzip'])
def test_middleware_leaves_reusable_response_unchanged(middleware, encoding):
    fields = [(b'content-type', b'text/plain')]
    response = NativeResponse(header=fields, body=b'x' * 4096)
    with TestClient(_app(response, middleware())) as c:
        r = c.get('/item', headers={'origin': 'https://a.example', 'accept-encoding': encoding})
        assert r.status_code == 200
        assert list(response.header) == fields


def test_repeated_query_does_not_accumulate_accept_query():
    app = BlackBull()
    response = NativeResponse(header=[], body=b'ok')

    @app.route(path='/search', methods=[QUERY], accept_query=['text/plain'])
    async def search(conn, receive, send):
        await send(response)

    with TestClient(app) as c:
        for _ in range(2):
            reply = c.request('QUERY', '/search', headers={'content-type': 'text/plain'})
            assert reply.headers.get('accept-query') == 'text/plain'
    assert not list(response.header)


@pytest.mark.parametrize('cached', [False, True])
@pytest.mark.parametrize('wildcard', [False, True])
def test_cors_policy_overrides_response_fields_across_origins(cached, wildcard):
    a, b = 'https://a.example', 'https://b.example'
    fields = [(b'vary', b'Accept-Language'), (b'access-control-allow-origin', b'https://old.example'),
              (b'access-control-allow-credentials', b'true')]
    response = NativeResponse(header=fields, body=b'ok')
    cors = CORS(allow_origins='*' if wildcard else [a, b], allow_credentials=not wildcard)
    app = _app(response, Cache(), cors) if cached else _app(response, cors)
    with TestClient(app) as c:
        for origin in (None, 'https://other.example', a, b, a):
            reply = c.get('/item', headers={'origin': origin} if origin else {})
            allowed = origin in (a, b)
            assert reply.headers.get('access-control-allow-origin') == (
                '*' if wildcard else origin if allowed else None)
            assert reply.headers.get('access-control-allow-credentials') == (
                'true' if allowed and not wildcard else None)
            vary = [v.strip().lower() for v in reply.headers['vary'].split(',')]
            assert 'accept-language' in vary
            assert vary.count('origin') == (0 if wildcard else 1)
    assert list(response.header) == fields


@pytest.mark.asyncio
@pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client])
async def test_reused_response_keeps_each_origin_local_on_the_wire(client_type):
    a, b = b'https://a.example', b'https://b.example'
    response = NativeResponse(header=[(b'vary', b'Cookie'), (b'vary', b'ORIGIN')], body=b'ok')
    app = _app(response, CORS(allow_origins=[a.decode(), b.decode()]))
    async with served(app) as s:
        async with client_type('127.0.0.1', s.server.port) as c:
            for origin in (a, b, b'https://other.example'):
                reply = await c.request('GET', '/item', headers=[(b'origin', origin)])
                name = b'access-control-allow-origin'
                assert reply.headers.getlist(name) == ([(name, origin)] if origin in (a, b) else [])
                assert reply.headers.get_combined(b'vary').lower().replace(b' ', b'') == b'cookie,origin'


@pytest.mark.asyncio
@pytest.mark.parametrize('encoding', [b'identity', b'gzip'])
async def test_h2_still_filters_connection_fields_after_copy(encoding):
    response = NativeResponse(header=[(b'connection', b'keep-alive'),
                                      (b'keep-alive', b'timeout=5')], body=b'ok')
    app = _app(response, Compression(min_size=128), CORS())
    async with served(app) as s:
        async with HTTP2Client('127.0.0.1', s.server.port) as c:
            reply = await c.request('GET', '/item', headers=[(b'accept-encoding', encoding)])
            assert reply.body == b'ok'
            assert b'connection' not in reply.headers
            assert b'keep-alive' not in reply.headers
            assert reply.headers.get(b'vary') == b'Accept-Encoding'


def test_denied_preflight_and_error_responses_vary_by_origin():
    app = BlackBull()
    app.use(CORS(allow_origins=['https://a.example']))

    @app.route(path='/error')
    async def error():
        raise RuntimeError

    with TestClient(app) as c:
        for reply in (c.get('/missing'), c.get('/error'),
                      c.request('OPTIONS', '/missing', headers={
                          'origin': 'https://b.example', 'access-control-request-method': 'GET'})):
            assert reply.status_code in (404, 405, 500)
            assert reply.headers.get('vary') == 'Origin'
            assert 'access-control-allow-origin' not in reply.headers
