"""RFC 9110 §9.3.2: HEAD on a GET route answers as GET would, without content."""
import asyncio
import builtins
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from blackbull import BlackBull, EventSourceResponse, Response, StreamingResponse
from blackbull.middleware.compression import Compression
from blackbull.client.http1 import HTTP1Client
from blackbull.client.http2 import HTTP2Client

from tests.harness import served

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('client', [HTTP1Client, HTTP2Client])
@pytest.mark.parametrize('method,status', [('HEAD', 200), ('GET', 204), ('GET', 205), ('GET', 304)])
@pytest.mark.parametrize('wrap', [StreamingResponse, EventSourceResponse])
async def test_bodyless_stream_closes_before_connection_reuse(client, method, status, wrap):
    app = BlackBull()
    actions = []
    release = asyncio.Event()

    async def events():
        try:
            yield b'ready'
            actions.append('read')
            yield b'data'
            await release.wait()
        finally:
            await asyncio.sleep(0)
            actions.append('closed')

    @app.route(path='/stream')
    async def stream():
        source = events()
        await anext(source)
        return wrap(source, status=status)

    @app.route(path='/next')
    async def next_request():
        return b'ok'

    async with served(app) as s:
        async with client('127.0.0.1', s.server.port) as c:
            try:
                async with asyncio.timeout(2):
                    reply = await c.request(method, '/stream')
                    assert (reply.status, reply.body) == (status, b'')
                    if method == 'HEAD':
                        assert b'content-length' not in reply.headers
                    assert (await c.request('GET', '/next')).body == b'ok'
                    assert actions == ['closed']
            finally:
                release.set()


@pytest.mark.parametrize('client', [HTTP1Client, HTTP2Client])
@pytest.mark.parametrize('asgi', [False, True])
async def test_head_does_not_start_a_silent_stream(client, asgi):
    app = BlackBull()
    started = False

    @app.route(path='/events')
    async def events():
        nonlocal started
        started = True
        yield b'unexpected'

    async with served(app, asgi=asgi) as s:
        async with client('127.0.0.1', s.server.port) as c:
            reply = await c.request('HEAD', '/events')
            assert reply.status == 200
            assert not started


@pytest.mark.parametrize('client', [HTTP1Client, HTTP2Client])
@pytest.mark.parametrize('size', [65536, 5 * 1024**2])
@pytest.mark.parametrize('denied', [False, True])
async def test_static_head_checks_access_without_reading(client, tmp_path, monkeypatch, size, denied):
    app = BlackBull()
    asset = tmp_path / 'asset.txt'
    asset.write_bytes(b'x' * size)
    app.static('/static', tmp_path)
    real_open = builtins.open

    def check_access(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and Path(path) == asset:
            if denied:
                raise PermissionError
            f = real_open(path, *args, **kwargs)
            f.read = lambda *args: pytest.fail('HEAD read the file body')
            return f
        return real_open(path, *args, **kwargs)

    async with served(app) as s:
        async with client('127.0.0.1', s.server.port) as c:
            monkeypatch.setattr(builtins, 'open', check_access)
            head = await c.request('HEAD', '/static/asset.txt')
            if denied:
                assert head.status == 404
                assert b'etag' not in head.headers
                assert b'last-modified' not in head.headers
                assert head.headers.get(b'content-length') in (None, b'', b'0')
                return
            assert (head.status, head.body) == (200, b'')
            monkeypatch.setattr(builtins, 'open', real_open)
            assert head.headers.get(b'content-length') == str(size).encode()
            got = await c.request('GET', '/static/asset.txt')
            assert got.body == b'x' * size
            for name in (b'content-type', b'content-length', b'etag', b'last-modified'):
                assert head.headers.get(name) == got.headers.get(name)


@pytest.mark.parametrize('client', [HTTP1Client, HTTP2Client])
async def test_static_head_range_does_not_populate_cache_with_empty_bytes(client, tmp_path):
    app = BlackBull()
    (tmp_path / 'asset.txt').write_bytes(b'0123456789')
    app.static('/static', tmp_path, cache=True)
    async with served(app) as s:
        async with client('127.0.0.1', s.server.port) as c:
            for _ in range(2):
                head = await c.request('HEAD', '/static/asset.txt', headers=[(b'range', b'bytes=2-5')])
                assert (head.status, head.body) == (206, b'')
                assert head.headers.get(b'content-length') == b'4'
                assert head.headers.get(b'content-range') == b'bytes 2-5/10'
                got = await c.request('GET', '/static/asset.txt')
                assert got.body == b'0123456789'


@pytest.mark.parametrize('client', [HTTP1Client, HTTP2Client])
async def test_static_head_preserves_dynamic_compression(client, tmp_path):
    app = BlackBull()
    (tmp_path / 'asset.txt').write_bytes(b'x' * 4096)
    app.static('/static', tmp_path)
    app.use(Compression(min_size=1))
    headers = [(b'accept-encoding', b'gzip')]
    async with served(app) as s:
        async with client('127.0.0.1', s.server.port) as c:
            head = await c.request('HEAD', '/static/asset.txt', headers=headers)
            got = await c.request('GET', '/static/asset.txt', headers=headers)
            assert head.headers.get(b'content-encoding') == b'gzip'
            assert head.headers.get(b'content-length') == str(len(got.body)).encode()


@pytest.mark.parametrize('client', [HTTP1Client, HTTP2Client], ids=['http1', 'http2'])
async def test_head_on_a_get_route_answers_like_get_without_content(client):
    app = BlackBull()

    @app.route(path='/get')
    async def get(conn):
        return Response('hello')

    async with served(app) as s:
        async with client('127.0.0.1', s.server.port) as c:
            got = await c.request('GET', '/get')
            head = await c.request('HEAD', '/get')
    assert (head.status, head.body) == (200, b'')
    assert head.headers.get(b'content-length') == got.headers.get(b'content-length')


@pytest.mark.parametrize('client', [HTTP1Client, HTTP2Client], ids=['http1', 'http2'])
@pytest.mark.parametrize('asgi', [None, True], ids=['default', 'asgi'])
async def test_allow_lists_the_methods_the_server_accepts(client, asgi):
    app = BlackBull()

    async def handler():
        return b'ok'

    app.route(path='/get')(handler)
    app.route(path='/explicit', methods=['GET', 'HEAD'])(handler)
    app.route(path='/post', methods=['POST'])(handler)

    async with served(app, asgi=asgi) as s:
        async with client('127.0.0.1', s.server.port) as c:
            for path in ('/get', '/explicit'):
                assert (await c.request('HEAD', path)).status == 200
                for method in ('PUT', 'OPTIONS'):
                    reply = await c.request(method, path)
                    assert reply.status == 405
                    assert sorted(reply.headers.get(b'allow').split(b', ')) == [b'GET', b'HEAD']
            reply = await c.request('OPTIONS', '/post')
            assert reply.status == 405
            assert reply.headers.get(b'allow') == b'POST'


async def test_allow_does_not_advertise_unregistered_head_on_an_external_host():
    app = BlackBull()

    @app.route(path='/get')
    async def handler():
        return b'ok'

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url='http://testserver') as client:
        head = await client.head('/get')
        assert head.status_code == 405
        assert head.headers['allow'] == 'GET'
