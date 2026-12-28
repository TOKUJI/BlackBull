import pytest

from blackbull import BlackBull, QUERY, Response, WebSocket
from blackbull.testing import TestClient
from blackbull.utils import Scheme


def test_stacked_routes_bind_each_signature_independently():
    app = BlackBull()

    @app.route(path='/users/{page:int}', status=201)
    @app.route(path='/members')
    async def users(page: int):
        return {'page': page}

    with TestClient(app) as client:
        for path, status in [('/users/2', 201), ('/members?page=2', 200)]:
            response = client.get(path)
            assert response.status_code == status
            assert response.json() == {'page': 2}


def test_stacked_websocket_routes():
    app = BlackBull()

    @app.route(path='/ws', scheme=Scheme.websocket)
    @app.route(path='/chat', scheme=Scheme.websocket)
    async def chat(ws: WebSocket):
        await ws.accept()
        await ws.send_text('ok')
        await ws.close()

    with TestClient(app) as client:
        for path in ('/ws', '/chat'):
            with client.websocket_connect(path) as ws:
                assert ws.receive_text() == 'ok'


@pytest.mark.asyncio
async def test_decorated_handler_remains_directly_callable():
    @BlackBull().route(path='/users')
    async def users(page: int = 1):
        return {'page': page}

    assert await users(page=2) == {'page': 2}


@pytest.mark.parametrize('bound', [False, True])
def test_accept_query_belongs_to_the_route(bound):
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

    with TestClient(app) as client:
        for path, media in policies.items():
            url = path.format(id=1)
            for sent in ('application/json', 'text/plain'):
                response = client.request('QUERY', url, headers={'content-type': sent}, content=b'1')
                assert response.status_code == (200 if media in (None, sent) else 415)
                assert response.headers.get('accept-query') == media
            assert client.get(url).headers.get('accept-query') == media
            if path == '/b':
                assert names[-1] == handler.__name__
    assert vars(handler) == original
