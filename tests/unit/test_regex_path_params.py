"""A simplified handler on a compiled-regex route binds the pattern's named groups."""
import re
from typing import Annotated

import pytest
from annotated_types import Gt

from blackbull import BlackBull, WebSocket
from blackbull.openapi import generate_spec
from blackbull.testing import TestClient, native
from blackbull.utils import Scheme


@pytest.fixture
def app():
    a = BlackBull()

    @a.route(path=re.compile(r'^/items/(?P<item_id>\d+)$'))
    async def item(item_id):
        return f'{type(item_id).__name__}={item_id}'

    @a.route(path=re.compile(r'^/typed/(?P<n>[^/]+)$'))
    async def typed(n: int):
        return f'{type(n).__name__}={n}'

    @a.route(path=re.compile(r'^/positive/(?P<n>-?\d+)$'))
    async def positive(n: Annotated[int, Gt(0)]):
        return str(n)

    @a.route(path=re.compile(r'^/opt(?:/(?P<tag>\w+))?$'))
    async def optional(tag: str | None):
        return repr(tag)

    @a.route(path=re.compile(r'^/mixed/(?P<slug>\w+)$'))
    async def mixed(slug: str, page: int = 1):
        return f'{slug}:{page}'

    @a.route(path='/plain/{item_id}')
    async def plain(item_id: int):
        return str(item_id)

    return a


@pytest.mark.asyncio
@pytest.mark.parametrize(('path', 'status', 'body'), [
    ('/items/42', 200, b'str=42'),
    ('/typed/7', 200, b'int=7'),
    ('/typed/seven', 404, None),
    ('/positive/3', 200, b'3'),
    ('/positive/-3', 422, None),
    ('/opt/red', 200, b"'red'"),
    ('/opt', 200, b'None'),
    ('/mixed/news?page=2', 200, b'news:2'),
    ('/mixed/news', 200, b'news:1'),
])
async def test_named_groups_bind_like_placeholders(app, path, status, body):
    resp = await native.get(app, path)
    assert resp.status == status
    if body is not None:
        assert resp.body == body


@pytest.mark.asyncio
async def test_unmatched_groups_respect_the_handler_annotation():
    app = BlackBull()

    @app.route(path=re.compile(r'^/n(?:/(?P<n>\d+))?$'))
    async def number(n: Annotated[int, Gt(0)]):
        return str(n)

    @app.route(path=re.compile(r'^/s(?:/(?P<s>\w+))?$'))
    async def text(s: str):
        return repr(s)

    @app.route(path=re.compile(r'^/raw(?:/(?P<tag>\w+))?$'))
    async def raw(tag):
        return repr(tag)

    assert (await native.get(app, '/n?n=1')).status == 404
    assert (await native.get(app, '/s')).status == 404
    assert (await native.get(app, '/raw')).body == b'None'


def test_regex_route_has_no_reverse_template():
    app = BlackBull()

    @app.route(path=re.compile(r'^/items/(?P<n>\d+)$'), name='item')
    async def item(n: int):
        return str(n)

    with pytest.raises(ValueError, match='regex'):
        app.url_path_for('item', n=1)


@pytest.mark.asyncio
async def test_full_handler_still_reads_conn_path_params():
    app = BlackBull()

    @app.route(path=re.compile(r'^/raw/(?P<id>\d+)$'))
    async def raw(conn, receive, send):
        await send(conn.path_params['id'].encode())

    assert (await native.get(app, '/raw/9')).body == b'9'


@pytest.mark.parametrize(('path', 'text'), [('/ws/lobby/12', 'lobby 12'), ('/ws/hall', 'hall None')])
def test_websocket_handler_binds_named_groups(path, text):
    app = BlackBull()

    @app.route(path=re.compile(r'^/ws/(?P<room>\w+)(?:/(?P<seat>\d+))?$'), scheme=Scheme.websocket)
    async def chat(ws: WebSocket, room: str, seat: int | None):
        await ws.accept()
        await ws.send_text(f'{room} {seat!r}')
        await ws.close()

    with TestClient(app) as client, client.websocket_connect(path) as ws:
        assert ws.receive_text() == text


def test_openapi_leaves_out_regex_routes(app):
    spec = generate_spec(app)
    assert list(spec['paths']) == ['/plain/{item_id}']
    osv = pytest.importorskip('openapi_spec_validator')
    osv.validate(spec)
