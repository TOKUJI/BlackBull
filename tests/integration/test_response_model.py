"""``response_model`` limits and validates what a simplified handler sends, on
HTTP/1.1 and HTTP/2, and the generated OpenAPI describes exactly that."""
import dataclasses
import datetime
import json
from typing import Annotated

import jsonschema
import pytest
from annotated_types import Ge

from blackbull import BlackBull, Response, ValidationError, WebSocket
from blackbull.client import HTTP1Client, HTTP2Client
from blackbull.openapi import generate_spec
from blackbull.utils import Scheme
from tests.harness import served

pytestmark = pytest.mark.integration

SECRET = 'hunter2'


@dataclasses.dataclass
class Tag:
    name: str


@dataclasses.dataclass
class Public:
    id: Annotated[int, Ge(1)]
    tags: list[Tag] = dataclasses.field(default_factory=list)
    nick: str | None = None


@dataclasses.dataclass
class Row:
    id: int
    internal: str
    tags: list[Tag]
    nick: str | None = None


@dataclasses.dataclass
class Normalised:
    n: int

    def __post_init__(self):
        self.n = str(self.n)


@dataclasses.dataclass
class Refusing:
    n: int

    def __post_init__(self):
        raise ValidationError({SECRET: 'taken'})


@dataclasses.dataclass
class Node:
    name: str
    children: list['Node'] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Bag:
    items: dict[str, list[Tag]]


async def _passthrough(conn, receive, send, call_next):
    await call_next(conn, receive, send)


def _app():
    app = BlackBull()

    @app.route(path='/dict', response_model=Public)
    async def from_dict():
        return {'id': 1, 'internal': SECRET, 'tags': [{'name': 'a', 'internal': SECRET}]}

    @app.route(path='/object', response_model=Public)
    def from_object():
        return Row(id=2, internal=SECRET, tags=[Tag('b')], nick='n')

    @app.route(path='/list', response_model=list[Public], middlewares=[_passthrough])
    async def many():
        return [{'id': 3, 'internal': SECRET}, Row(4, SECRET, [])]

    @app.group([_passthrough]).route(path='/group', response_model=Public)
    async def grouped():
        return {'id': 5, 'internal': SECRET}

    @app.route(path='/post-init', response_model=Normalised)
    async def post_init():
        return {'n': 6}

    @app.route(path='/tree', response_model=Node)
    async def tree():
        return {'name': 'a', 'internal': SECRET,
                'children': [{'name': 'b', 'children': [{'name': 'c', 'internal': SECRET}]}]}

    @app.route(path='/list-wrong', response_model=list[Public])
    async def list_wrong():
        return [{'id': SECRET}]

    @app.route(path='/refusing', response_model=list[Refusing])
    async def refusing():
        return [{'n': 1}]

    @app.route(path='/bag', response_model=Bag)
    async def bag():
        return {'items': {f'x.{SECRET}': [{'name': 1}, {'name': 2}]}}

    @app.route(path='/missing', response_model=Public)
    async def missing():
        return {'internal': SECRET}

    @app.route(path='/wrong-type', response_model=Public)
    async def wrong_type():
        return {'id': SECRET}

    @app.route(path='/below-minimum', response_model=Public)
    async def below_minimum():
        return {'id': 0, 'nick': SECRET}

    @app.route(path='/nested-wrong', response_model=Public)
    async def nested_wrong():
        return {'id': 1, 'tags': [{'name': 7}], 'nick': SECRET}

    @app.route(path='/response', response_model=Public)
    async def explicit_response():
        return Response(json.dumps({'id': 1, 'internal': SECRET}).encode())

    @app.route(path='/text', response_model=Public)
    async def text():
        return SECRET

    @app.route(path='/none', response_model=Public)
    async def nothing():
        return None

    @app.route(path='/stream', response_model=Public)
    async def stream():
        yield SECRET.encode()

    @app.route(path='/annotated')
    async def annotated() -> Public:
        return {'id': 1, 'internal': SECRET}

    return app


SENT = {
    '/dict': {'id': 1, 'tags': [{'name': 'a'}], 'nick': None},
    '/object': {'id': 2, 'tags': [{'name': 'b'}], 'nick': 'n'},
    '/list': [{'id': 3, 'tags': [], 'nick': None}, {'id': 4, 'tags': [], 'nick': None}],
    '/group': {'id': 5, 'tags': [], 'nick': None},
    '/post-init': {'n': 6},
    '/tree': {'name': 'a', 'children': [{'name': 'b', 'children': [{'name': 'c', 'children': []}]}]},
}
REFUSED = ['/list-wrong', '/refusing', '/bag', '/missing', '/wrong-type', '/below-minimum', '/nested-wrong',
           '/response', '/text', '/none', '/stream']


def _response_schema(spec, path):
    content = spec['paths'][path]['get']['responses']['200']['content']
    return jsonschema.Draft202012Validator(content['application/json']['schema'])


@pytest.mark.asyncio
@pytest.mark.parametrize('client_cls', [HTTP1Client, HTTP2Client])
async def test_only_the_model_fields_are_sent_and_described(client_cls):
    app = _app()
    spec = generate_spec(app)
    async with (served(app) as server,
                client_cls('127.0.0.1', server.server.port) as client):
        for path, expected in SENT.items():
            response = await client.request('GET', path)
            assert response.status == 200, path
            body = json.loads(response.body)
            assert body == expected, path
            assert _response_schema(spec, path).is_valid(body), path
            assert SECRET.encode() not in response.body


@pytest.mark.asyncio
@pytest.mark.parametrize('client_cls', [HTTP1Client, HTTP2Client])
async def test_a_result_that_does_not_fit_is_never_sent(client_cls, caplog):
    async with (served(_app()) as server,
                client_cls('127.0.0.1', server.server.port) as client):
        for path in REFUSED:
            response = await client.request('GET', path)
            assert response.status == 500, path
            assert SECRET.encode() not in response.body, path
    logged = caplog.text
    assert 'at: items, items' not in logged
    assert all(f'at: {where}' in logged for where in ('items', '0.id', '0.<object>'))
    assert SECRET not in logged


@pytest.mark.asyncio
@pytest.mark.parametrize('client_cls', [HTTP1Client, HTTP2Client])
async def test_an_annotation_alone_keeps_sending_the_result(client_cls):
    async with (served(_app()) as server,
                client_cls('127.0.0.1', server.server.port) as client):
        response = await client.request('GET', '/annotated')
        assert json.loads(response.body) == {'id': 1, 'internal': SECRET}


def test_response_model_replaces_the_annotation_in_the_spec():
    app = BlackBull()

    @app.route(path='/p', response_model=Public)
    async def p() -> dict:
        return {'id': 1}

    schema = generate_spec(app)['paths']['/p']['get']['responses']['200']
    assert schema['content']['application/json']['schema']['title'] == 'Public'


@dataclasses.dataclass
class Stamped:
    at: datetime.datetime


@dataclasses.dataclass
class Loose:
    items: list


@dataclasses.dataclass
class Derived:
    n: int
    double: int = dataclasses.field(init=False)


@dataclasses.dataclass
class Either:
    value: Tag | Public


async def _full(conn, receive, send):
    pass


async def _ws(ws: WebSocket):
    pass


async def _simple():
    return {}


@pytest.mark.parametrize('register', [
    lambda app: app.route(path='/f', response_model=Public)(_full),
    lambda app: app.route(path='/w', scheme=Scheme.websocket, response_model=Public)(_ws),
    lambda app: app.route(path='/t', response_model=Stamped)(_simple),
    lambda app: app.route(path='/l', response_model=Loose)(_simple),
    lambda app: app.route(path='/u', response_model=Either)(_simple),
    lambda app: app.route(path='/s', response_model=str)(_simple),
    lambda app: app.route(path='/d', response_model=list[Derived])(_simple),
    lambda app: app.route(path='/i', response_model=list[int])(_simple),
], ids=['full-handler', 'websocket', 'unchecked-type', 'unchecked-items',
        'ambiguous-union', 'not-a-dataclass', 'init-false-field', 'list-of-scalars'])
def test_a_model_that_cannot_be_enforced_is_refused_at_registration(register):
    with pytest.raises(TypeError):
        register(BlackBull())
