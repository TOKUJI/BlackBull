from contextlib import asynccontextmanager

import httpx
import pytest

from blackbull import BlackBull, QUERY, Response, WebSocket
from blackbull.utils import Scheme
from tests.harness import served

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def _client(app, transport):
    if transport == 'asgi':
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            yield client
        return
    async with served(app) as server:
        async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{server.server.port}', trust_env=False,
                                    http1=transport == 'h1', http2=transport == 'h2') as client:
            yield client


@pytest.mark.parametrize('transport', ['asgi', 'h1', 'h2'])
async def test_stacked_routes_bind_each_signature_independently(transport):
    app = BlackBull()

    @app.route(path='/users/{page:int}', status=201)
    @app.route(path='/members')
    async def users(page: int):
        return {'page': page}

    async with _client(app, transport) as client:
        for path, status in [('/users/2', 201), ('/members?page=2', 200)]:
            response = await client.get(path)
            assert response.status_code == status
            assert response.json() == {'page': 2}


async def test_stacked_websocket_routes():
    app = BlackBull()

    @app.route(path='/ws', scheme=Scheme.websocket)
    @app.route(path='/chat', scheme=Scheme.websocket)
    async def chat(ws: WebSocket):
        await ws.accept()
        await ws.send_text('ok')
        await ws.close()

    async with served(app) as server:
        for path in ('/ws', '/chat'):
            ws = await server.websocket(path)
            assert await ws.recv() == (1, b'ok')


async def test_decorated_handler_remains_directly_callable():
    @BlackBull().route(path='/users')
    async def users(page: int = 1):
        return {'page': page}

    assert await users(page=2) == {'page': 2}


@pytest.mark.parametrize('transport', ['asgi', 'h1', 'h2'])
@pytest.mark.parametrize('bound', [False, True])
async def test_accept_query_belongs_to_the_route(bound, transport):
    app = BlackBull()
    names = []

    @app.intercept('before_handler')
    async def record(event):
        names.append(event.detail['handler'])

    async def search(conn, receive, send):
        await send(Response(b'ok'))

    class API:
        async def method(self, conn, receive, send):
            await search(conn, receive, send)

    handler = API().method if bound else search
    original = vars(handler).copy()
    policies = {'/a/{id}': 'application/json', '/b': 'text/plain', '/c': None}
    for path, media in policies.items():
        app.route(path=path, methods=[QUERY, 'GET'], accept_query=[media] if media else None)(handler)

    async with _client(app, transport) as client:
        for path, media in policies.items():
            url = path.format(id=1)
            for sent in ('application/json', 'text/plain'):
                response = await client.request('QUERY', url, headers={'content-type': sent}, content=b'1')
                assert response.status_code == (200 if media in (None, sent) else 415)
                assert response.headers.get('accept-query') == media
            assert (await client.get(url)).headers.get('accept-query') == media
            if path == '/b':
                assert names[-1] == handler.__name__
    assert vars(handler) == original
