"""Cache answers If-None-Match on the request that stores a response too (RFC 9110 §13.1.2)."""
import pytest

from blackbull import BlackBull, Response
from blackbull.client import HTTP1Client, HTTP2Client
from blackbull.middleware import CORS, Cache, Compression
from tests.harness import served

pytestmark = [pytest.mark.integration, pytest.mark.asyncio,
              pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client])]

BODY = 'User-agent: *\nAllow: /\n' * 20


def _app(*, status=200, headers=(), bodies=None, middlewares=None, methods=('GET', 'HEAD')):
    app = BlackBull()
    for mw in middlewares if middlewares is not None else [Cache(max_age=60)]:
        app.use(mw)
    calls = []

    @app.route(path='/r', methods=list(methods))
    async def resource():
        calls.append(1)
        body = next(bodies) if bodies is not None else BODY
        return Response(body.encode(), status=status,
                        headers=[(b'content-type', b'text/plain'), *headers])

    return app, calls


async def _get(client, *headers, method='GET'):
    return await client.request(method, '/r', headers=list(headers))


async def test_star_on_a_miss_is_304_and_the_response_is_still_stored(client_type):
    app, calls = _app(headers=[(b'cache-control', b'max-age=60')])
    async with served(app) as server, client_type('127.0.0.1', server.server.port) as client:
        first = await _get(client, (b'if-none-match', b'*'))
        assert (first.status, first.body) == (304, b'')
        assert first.headers.get(b'etag') and first.headers.get(b'cache-control') == b'max-age=60'
        assert b'content-type' not in first.headers
        second = await _get(client)
        assert (second.status, second.body, len(calls)) == (200, BODY.encode(), 1)
        assert second.headers.get(b'etag') == first.headers.get(b'etag')


async def test_a_listed_weak_match_of_the_handler_etag_is_304(client_type):
    app, calls = _app(headers=[(b'etag', b'"rev,1"')])
    async with served(app) as server, client_type('127.0.0.1', server.server.port) as client:
        for _ in range(2):
            reply = await _get(client, (b'if-none-match', b'"other", W/"rev,1"'))
            assert reply.status == 304
            assert reply.headers.get(b'etag') == b'"rev,1"'
        assert len(calls) == 1


async def test_a_mismatch_is_200_and_stored(client_type):
    app, calls = _app(headers=[(b'etag', b'"v1"')])
    async with served(app) as server, client_type('127.0.0.1', server.server.port) as client:
        reply = await _get(client, (b'if-none-match', b'"v0"'))
        assert (reply.status, reply.body) == (200, BODY.encode())
        await _get(client)
        assert len(calls) == 1


async def test_head_on_a_miss_is_304(client_type):
    app, _ = _app()
    async with served(app) as server, client_type('127.0.0.1', server.server.port) as client:
        reply = await _get(client, (b'if-none-match', b'*'), method='HEAD')
        assert (reply.status, reply.body) == (304, b'')


@pytest.mark.parametrize('status', [404, 301])
async def test_a_non_2xx_response_ignores_the_precondition(client_type, status):
    """RFC 9110 §13.2.1: only a 2xx response is replaced by 304, hit or miss."""
    app, calls = _app(status=status, headers=[(b'location', b'/elsewhere')] if status == 301 else [])
    async with served(app) as server, client_type('127.0.0.1', server.server.port) as client:
        for _ in range(2):
            assert (await _get(client, (b'if-none-match', b'*'))).status == status
        assert len(calls) == 1


async def test_request_no_cache_is_compared_with_the_fresh_response(client_type):
    app, calls = _app(bodies=iter(['old', 'new', 'new']))
    async with served(app) as server, client_type('127.0.0.1', server.server.port) as client:
        old = (await _get(client)).headers.get(b'etag')
        fresh = await _get(client, (b'cache-control', b'no-cache'), (b'if-none-match', old))
        assert (fresh.status, fresh.body) == (200, b'new')
        again = await _get(client, (b'cache-control', b'no-cache'),
                           (b'if-none-match', fresh.headers.get(b'etag')))
        assert (again.status, again.body, len(calls)) == (304, b'', 3)


@pytest.mark.parametrize('cache_first', [True, False])
async def test_first_conditional_request_is_304_beside_compression_and_cors(client_type, cache_first):
    """A robots.txt route needs no ETag code of its own."""
    middlewares = [Cache(max_age=60), Compression(min_size=1), CORS(allow_origins=['*'])]
    app, _ = _app(middlewares=middlewares if cache_first else middlewares[::-1])
    common = [(b'accept-encoding', b'gzip'), (b'origin', b'https://example.com')]
    async with served(app) as server, client_type('127.0.0.1', server.server.port) as client:
        first = await _get(client, *common, (b'if-none-match', b'*'))
        assert (first.status, first.body) == (304, b'')
        etag = first.headers.get(b'etag')
        assert etag
        assert (await _get(client, *common, (b'if-none-match', etag))).status == 304
        assert (await _get(client, *common)).status == 200


async def test_conditional_post_reaches_the_handler_beside_a_cached_post(client_type):
    """If-None-Match on a method other than GET/HEAD is the handler's to answer
    (RFC 9110 §13.1.2), even when the cache holds a response for it."""
    app, calls = _app(methods=['POST'],
                      middlewares=[Cache(max_age=60, cacheable_methods={'POST'})])
    conditional = (b'if-none-match', b'*')
    async with served(app) as server, client_type('127.0.0.1', server.server.port) as client:
        for headers, handled in (([conditional], 1), ([], 2), ([], 2), ([conditional], 3)):
            reply = await _get(client, (b'content-length', b'0'), *headers, method='POST')
            assert (reply.status, reply.body, len(calls)) == (200, BODY.encode(), handled)
