import asyncio
import gzip

import pytest

from blackbull import BlackBull, Response
from blackbull.client import HTTP1Client, HTTP2Client
from blackbull.env import reset_settings_cache
from blackbull.middleware import Compression
from tests.harness import served


pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client])
@pytest.mark.parametrize('codec', [b'gzip', b'zstd', b'br'])
async def test_concurrent_compressed_responses(client_type, codec):
    if codec == b'zstd':
        decode = pytest.importorskip('zstandard').decompress
    elif codec == b'br':
        decode = pytest.importorskip('brotli').decompress
    else:
        decode = gzip.decompress
    app = BlackBull()
    app.use(Compression(executor_threshold=65536, executor_max_inflight=4))
    data_block = b''.join(f'{n} sample '.encode() for n in range(8000))
    bodies = [bytes([i]) + data_block for i in range(4)]

    @app.route(path='/data/{i:int}')
    async def data(i: int):
        return Response(bodies[i], content_type='text/plain')

    async def check(port, i):
        async with client_type('127.0.0.1', port) as client:
            reply = await client.request('GET', f'/data/{i}', headers=[(b'accept-encoding', codec)])
            assert reply.status == 200
            assert reply.headers.get(b'content-encoding') == codec
            assert decode(reply.body) == bodies[i]
            if codec == b'gzip':
                assert len(reply.body) == len(gzip.compress(bodies[i], compresslevel=6))

    async with served(app) as server:
        await asyncio.gather(*(check(server.server.port, i) for i in range(len(bodies))))


@pytest.mark.asyncio
@pytest.mark.parametrize('force_asgi', [False, True])
@pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client])
@pytest.mark.parametrize('min_size', [1, 1000])
async def test_app_compression_uses_environment(monkeypatch, force_asgi, client_type, min_size):
    brotli = pytest.importorskip('brotli')
    monkeypatch.setenv('BB_FORCE_ASGI_SCOPE', str(int(force_asgi)))
    monkeypatch.setenv('BB_COMPRESSION_MIN_SIZE', str(min_size))
    monkeypatch.setenv('BB_BROTLI_QUALITY', '1')
    reset_settings_cache()
    app = BlackBull()
    app.use(Compression())
    body = b'configured compression ' * 20

    @app.route(path='/data')
    async def data(conn):
        return Response(body, content_type='text/plain')

    async with served(app) as server:
        async with client_type('127.0.0.1', server.server.port) as client:
            for _ in range(2):
                response = await client.request('GET', '/data',
                                               headers=[(b'accept-encoding', b'br')])
                assert response.status == 200
                if min_size == 1:
                    assert response.headers.get(b'content-encoding') == b'br'
                    assert response.body == brotli.compress(body, quality=1)
                else:
                    assert b'content-encoding' not in response.headers
                    assert response.body == body
