"""Which handler a request reaches when several routes could answer it."""
import gc
import re
import tracemalloc

import pytest

from blackbull import ASGIApp, BlackBull, Response
from blackbull.client import HTTP2Client
from blackbull.env import reset_settings_cache
from tests.harness import served
from tests.integration.test_foreign_asgi_compatibility import transport  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(params=['0', '1'], ids=['native', 'asgi'])
def lane(request, monkeypatch):
    monkeypatch.setenv('BB_FORCE_ASGI_SCOPE', request.param)
    reset_settings_cache()
    yield
    monkeypatch.undo()
    reset_settings_cache()


def _named(app, name, path, *methods):
    @app.route(path=path, methods=methods)
    async def handler(conn, receive, send):
        await send(Response(name, headers=[(b'x-handler', name.encode())]))


async def _foreign(scope, receive, send):
    if scope['type'] == 'http':
        await send({'type': 'http.response.start', 'status': 200,
                    'headers': [(b'x-handler', b'foreign'), (b'x-method', scope['method'].encode())]})
        await send({'type': 'http.response.body', 'body': b'foreign'})


async def _asked(app, transport, *requests):  # noqa: F811
    """(status, x-handler or Allow, body) of each ``'METHOD /path'``."""
    client_type, tls, context = transport
    got = []
    async with served(app, tls=tls) as server:
        async with client_type('127.0.0.1', server.server.port, ssl=context) as client:
            for request in requests:
                answer = await client.request(*request.split())
                fields = dict(answer.headers)
                got.append((answer.status, fields.get(b'x-handler') or fields.get(b'allow'), answer.body))
    return got


async def test_head_reaches_the_handler_registered_for_it(transport, lane):  # noqa: F811
    app = BlackBull()
    _named(app, 'only', '/only', 'HEAD')
    _named(app, 'get', '/both', 'GET')
    _named(app, 'head', '/both', 'HEAD')
    _named(app, 'get', '/get', 'GET')
    _named(app, 'get-re', re.compile('^/re$'), 'GET')
    _named(app, 'head-re', re.compile('^/re$'), 'HEAD')
    _named(app, 'post', '/post', 'POST')
    assert await _asked(app, transport, 'HEAD /only', 'HEAD /both', 'GET /both', 'HEAD /get', 'HEAD /re',
                        'GET /re') == [
        (200, b'only', b''), (200, b'head', b''), (200, b'get', b'get'), (200, b'get', b''),
        (200, b'head-re', b''), (200, b'get-re', b'get-re')]
    assert [a[:2] for a in await _asked(app, transport, 'GET /only', 'HEAD /post')] == [
        (405, b'HEAD'), (405, b'POST')]


async def test_head_does_not_leave_a_get_route_for_a_wider_one(transport, lane, tmp_path):  # noqa: F811
    app = BlackBull()
    app.static('/', tmp_path)
    _named(app, 'page', '/page', 'GET')
    _named(app, 'user', '/u/{name}', 'GET')
    _named(app, 'first', re.compile('^/x/1$'), 'GET')
    _named(app, 'wide', '/x/{rest:path}', 'POST')
    assert [a[:2] for a in await _asked(app, transport, 'HEAD /page', 'HEAD /u/a')] == [
        (200, b'page'), (200, b'user')]

    app = BlackBull()
    _named(app, 'first', re.compile('^/x/1$'), 'GET')
    _named(app, 'wide', re.compile('^/x/'), 'HEAD')
    assert [a[:2] for a in await _asked(app, transport, 'HEAD /x/1', 'HEAD /x/2')] == [
        (200, b'first'), (200, b'wide')]


@pytest.mark.parametrize('prefix', ['/', '/api'])
@pytest.mark.parametrize('mount_first', [False, True])
async def test_a_regex_route_of_the_host_comes_before_a_mount(transport, prefix, mount_first):  # noqa: F811
    app = BlackBull()
    if mount_first:
        app.mount(prefix, ASGIApp(_foreign, mounted=True))
    _named(app, 'host', re.compile(r'^/api/items/(?P<id>\d+)$'), 'GET')
    _named(app, 'head', '/api/other', 'HEAD')
    if not mount_first:
        app.mount(prefix, ASGIApp(_foreign, mounted=True))
    assert await _asked(app, transport, 'GET /api/items/1', 'HEAD /api/items/1', 'POST /api/items/1',
                        'GET /api/items/x', 'GET /api/items/1') == [
        (200, b'host', b'host'), (200, b'host', b''), (200, b'foreign', b'foreign'),
        (200, b'foreign', b'foreign'), (200, b'host', b'host')]


@pytest.mark.parametrize('request_line', ['GET /p/%F0%9F%98%80{}{}', '{1}M{0} /m'], ids=['path', 'method'])
async def test_what_a_client_asks_for_does_not_pile_up_in_the_worker(request_line, caplog):
    caplog.set_level('WARNING')             # captured records would hold the text, too
    app = BlackBull()
    app.route(path='/p/{x}')(lambda x: 'ok')
    app.mount('/m', ASGIApp(_foreign, mounted=True))
    async with served(app) as server:
        async with HTTP2Client('127.0.0.1', server.server.port) as client:
            async def ask(start, stop):
                for i in range(start, stop):
                    method, path = request_line.format(i, 'M' * 10_000).split()
                    assert (await client.request(method, path)).status == 200
                gc.collect()
                return tracemalloc.get_traced_memory()[0]

            tracemalloc.start()
            try:
                before = await ask(0, 150)
                assert await ask(150, 250) - before < 1_000_000
            finally:
                tracemalloc.stop()
