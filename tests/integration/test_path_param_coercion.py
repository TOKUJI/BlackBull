"""A bare path parameter that fails its annotation answers 404, like a typed
converter, and parses scalars like a query parameter; on HTTP/1.1 and HTTP/2."""
import pytest

from blackbull import BlackBull
from blackbull.client import HTTP1Client, HTTP2Client
from tests.harness import served


def _app():
    app = BlackBull()

    @app.route(path='/bare/{task_id}')
    async def bare(task_id: int):
        return {'id': task_id}

    @app.route(path='/typed/{task_id:int}')
    async def typed(task_id: int):
        return {'id': task_id}

    @app.route(path='/flag/{on}')
    async def flag(on: bool):
        return {'on': on}

    @app.route(path='/mixed/{n}')
    async def mixed(n: int, flag: bool):
        return {'n': n, 'flag': flag}

    return app


CASES = [
    ('/mixed/7?flag=false', 200, b'{"n": 7, "flag": false}'),
    ('/bare/abc', 404, None),
    ('/typed/abc', 404, None),
    ('/bare/7', 200, b'{"id": 7}'),
    ('/flag/false', 200, b'{"on": false}'),
    ('/flag/0', 200, b'{"on": false}'),
    ('/flag/True', 200, b'{"on": true}'),
    ('/flag/on', 200, b'{"on": true}'),
    ('/flag/maybe', 404, None),
]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize('client_cls', [HTTP1Client, HTTP2Client])
@pytest.mark.parametrize('path, status, body', CASES)
async def test_a_path_param_that_fails_coercion_is_404(client_cls, path, status, body):
    async with (served(_app()) as server,
                client_cls('127.0.0.1', server.server.port) as client):
        response = await client.request('GET', path)
    assert response.status == status
    if body is not None:
        assert response.body == body
