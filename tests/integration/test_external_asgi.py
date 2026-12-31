import httpx
import pytest
import uvicorn

from blackbull import ASGIApp, BlackBull
from tests.harness import served


pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(15)]


@pytest.mark.parametrize('export,interface', [
    (False, 'auto'), (True, 'auto'), (True, 'asgi3'),
])
async def test_uvicorn(export, interface):
    app = BlackBull(asgi=True)

    @app.route(path='/item')
    async def item(conn):
        return conn.root_path + conn.path

    config = uvicorn.Config(lambda: app.to_asgi() if export else app, factory=True,
                            interface=interface, log_config=None, ws='none')
    config.load()
    async with served(ASGIApp(config.loaded_app, lifespan=False)) as server:
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.get(f'http://127.0.0.1:{server.server.port}/item')
    assert (response.status_code, response.text) == (200, '/item')


@pytest.mark.parametrize('path,relative', [
    ('/api', '/'), ('/api/', '/'), ('/api/item', '/item'), ('/item', '/item'),
    ('/apix', '/apix'), ('/api/api/item', '/api/item'), ('/api/a%2520b', '/a%20b'),
])
async def test_host_path(path, relative):
    app = BlackBull(asgi=True)

    @app.route(path=relative)
    async def item(conn):
        return {'path': conn.path, 'root': conn.root_path, 'raw': conn.raw_path.decode()}

    transport = httpx.ASGITransport(app=app, root_path='/api')
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        response = await client.get(path + '?q=1')
    assert response.json() == {'path': relative, 'root': '/api', 'raw': path}


@pytest.mark.parametrize('root', ['/api', '/api/'])
async def test_nested_mount_preserves_host_path(root):
    async def child(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200})
        await send({'type': 'http.response.body',
                    'body': f"{scope['root_path']} {scope['path']}".encode()})

    app = BlackBull(asgi=True)
    app.mount('/child', ASGIApp(child, mounted=True))
    transport = httpx.ASGITransport(app=app, root_path=root)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        response = await client.get('/api/child/item')
    assert response.text == '/api/child /api/child/item'


async def test_a_mounted_app_sees_what_the_server_outside_promises():
    seen = []

    async def child(scope, receive, send):
        seen.append(scope['asgi'])
        await send({'type': 'http.response.start', 'status': 200})
        await send({'type': 'http.response.body'})

    app = BlackBull(asgi=True)
    app.mount('/child', ASGIApp(child, mounted=True))
    for host in (child, app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=host), base_url='http://test') as client:
            assert (await client.get('/child')).status_code == 200
    assert seen[0] == seen[1] and seen[0].get('spec_version') != '2.4'
