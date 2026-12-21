"""A simplified handler on a compiled-regex route binds the pattern's named groups,
as an HTTP/1.1, HTTP/2 or WebSocket client sees it."""
import re
from typing import Annotated

import pytest
from annotated_types import Gt

from blackbull import BlackBull, Response, WebSocket
from blackbull.client import HTTP1Client, HTTP2Client
from blackbull.client.websocket import WebSocketClient
from blackbull.utils import Scheme
from tests.harness import served

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _app():
    app = BlackBull()

    @app.route(path=re.compile(r'^/items/(?P<item_id>\d+)$'))
    async def item(item_id):
        return f'{type(item_id).__name__}={item_id}'

    @app.route(path=re.compile(r'^/typed/(?P<n>[^/]+)$'))
    async def typed(n: int):
        return f'{type(n).__name__}={n}'

    @app.route(path=re.compile(r'^/positive/(?P<n>-?\d+)$'))
    async def positive(n: Annotated[int, Gt(0)]):
        return str(n)

    @app.route(path=re.compile(r'^/opt(?:/(?P<tag>\w+))?$'))
    async def optional(tag: str | None):
        return repr(tag)

    @app.route(path=re.compile(r'^/mixed/(?P<slug>\w+)$'))
    async def mixed(slug: str, page: int = 1):
        return f'{slug}:{page}'

    @app.route(path=re.compile(r'^/n(?:/(?P<n>\d+))?$'))
    async def number(n: Annotated[int, Gt(0)]):
        return str(n)

    @app.route(path=re.compile(r'^/s(?:/(?P<s>\w+))?$'))
    async def text(s: str):
        return repr(s)

    @app.route(path=re.compile(r'^/raw(?:/(?P<tag>\w+))?$'))
    async def raw(tag):
        return repr(tag)

    @app.route(path=re.compile(r'^/full/(?P<id>\d+)$'))
    async def full(conn, receive, send):
        await send(Response(conn.path_params['id'].encode()))

    @app.route(path=re.compile(r'^/ws/(?P<room>\w+)(?:/(?P<seat>\d+))?$'), scheme=Scheme.websocket)
    async def chat(ws: WebSocket, room: str, seat: int | None):
        await ws.accept()
        await ws.send_text(f'{room} {seat!r}')
        await ws.close()

    return app


@pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client])
async def test_named_groups_bind_like_placeholders(client_type):
    cases = [
        ('/items/42', 200, b'str=42'),
        ('/typed/7', 200, b'int=7'),
        ('/typed/seven', 404, None),
        ('/positive/3', 200, b'3'),
        ('/positive/-3', 422, None),
        ('/opt/red', 200, b"'red'"),
        ('/opt', 200, b'None'),
        ('/mixed/news?page=2', 200, b'news:2'),
        ('/mixed/news', 200, b'news:1'),
        # An unmatched group binds None only where the annotation allows it.
        ('/n?n=1', 404, None),
        ('/s', 404, None),
        ('/raw', 200, b'None'),
        ('/full/9', 200, b'9'),
    ]
    async with served(_app()) as server, client_type('127.0.0.1', server.server.port) as client:
        for path, status, body in cases:
            reply = await client.request('GET', path)
            assert reply.status == status, path
            if body is not None:
                assert reply.body == body, path


@pytest.mark.parametrize(('path', 'text'), [('/ws/lobby/12', 'lobby 12'), ('/ws/hall', 'hall None')])
async def test_websocket_handler_binds_named_groups(path, text):
    async with served(_app()) as server, WebSocketClient('127.0.0.1', server.server.port) as client:
        ws = await client.connect(path)
        assert await ws.receive() == text
