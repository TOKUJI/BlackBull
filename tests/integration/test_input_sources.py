"""Header, Cookie, repeated query and urlencoded form parameters are bound from
the source their declaration names, on HTTP/1.1, HTTP/2 and WebSocket, and the
generated OpenAPI describes the same source, name and requirement."""
import dataclasses
import json
import time
from typing import Annotated

import pytest
from annotated_types import Ge, MinLen

from blackbull import BlackBull, Cookie, Depends, Form, Header, Query, WebSocket
from blackbull.client import HTTP1Client, HTTP2Client
from blackbull.openapi import generate_spec
from blackbull.testing import TestClient
from blackbull.testing import native
from blackbull.utils import Scheme
from tests.harness import served

pytestmark = pytest.mark.integration


@dataclasses.dataclass
class Login:
    user: str
    age: int
    remember: bool = False


def _app():
    app = BlackBull()

    @app.route(path='/orders')
    async def orders(tenant: Annotated[str, Header('X-Tenant')],
                     session: Annotated[str | None, Cookie()] = None,
                     tag: list[str] = [],  # noqa: B006 — each request gets a copy
                     page: int = 1):
        tag.append('mutated')
        return {'tenant': tenant, 'session': session, 'tag': tag[:-1], 'page': page}

    @app.route(path='/ids')
    async def ids(ids: Annotated[list[int], Query('id')],
                  trace_id: Annotated[int | None, Header()] = None):
        return {'ids': ids, 'trace': trace_id}

    @app.route(path='/via')
    async def via(via: Annotated[list[str], Header()],
                  name: Annotated[str, Header('X-Name'), MinLen(2)]):
        return {'via': via, 'name': name}

    @app.route(path='/outer-optional')
    async def outer_optional(session: Annotated[str, Cookie()] | None = None,
                             tenant: Annotated[str, Header('X-Tenant')] | None = None,
                             ids: Annotated[list[int], Query('i')] | None = None):
        return {'session': session, 'tenant': tenant, 'ids': ids}

    @app.route(path='/etags')
    async def etags(tags: Annotated[list[str], Header('If-Match')]):
        return {'tags': tags}

    @app.route(path='/spaced')
    async def spaced(first: Annotated[str, Query('first name')], tag: Annotated[list[str], Query('a+b')] = []):  # noqa: B006
        return {'first': first, 'tag': tag}

    @app.route(path='/renamed')
    async def renamed(n: Annotated[int, Query('page-no'), Ge(1)]):
        return {'n': n}

    @app.route(methods=['POST'], path='/login')
    async def login(form: Annotated[Login, Form()], tenant: Annotated[str, Header('X-Tenant')]):
        return {'login': dataclasses.asdict(form), 'tenant': tenant}

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws(ws: WebSocket, tenant: Annotated[str, Header('X-Tenant')],
                 tag: Annotated[list[str], Query('t')]):
        await ws.accept()
        await ws.send_json({'tenant': tenant, 'tag': tag})
        await ws.close()

    return app


FORM = [(b'content-type', b'application/x-www-form-urlencoded')]
TENANT = [(b'x-tenant', b't1')]

SENT = [
    ('GET', '/orders', TENANT, b'', 200,
     {'tenant': 't1', 'session': None, 'tag': [], 'page': 1}),
    ('GET', '/orders?tag=b&page=2&tag=a', TENANT + [(b'cookie', b'session=s0; session=s1')], b'', 200,
     {'tenant': 't1', 'session': 's1', 'tag': ['b', 'a'], 'page': 2}),
    ('GET', '/orders', [(b'X-Tenant', b't0'), (b'x-tenant', b't2')], b'', 200,
     {'tenant': 't0', 'session': None, 'tag': [], 'page': 1}),
    ('GET', '/orders', [], b'', 400, None),
    ('GET', '/ids?id=2&id=1', [(b'trace-id', b'7')], b'', 200, {'ids': [2, 1], 'trace': 7}),
    ('GET', '/ids', [], b'', 400, None),
    ('GET', '/ids?id=1&id=x', [], b'', 400, None),
    ('GET', '/ids?id=1', [(b'trace-id', b'x')], b'', 400, None),
    ('GET', '/via', [(b'via', b'a'), (b'via', b'b'), (b'x-name', b'ok')], b'', 200,
     {'via': ['a', 'b'], 'name': 'ok'}),
    ('GET', '/via', [(b'via', b'a,, b'), (b'via', b'c'), (b'x-name', b'ok')], b'', 200,
     {'via': ['a', 'b', 'c'], 'name': 'ok'}),
    ('GET', '/via', [(b'via', b'a'), (b'x-name', b'k')], b'', 422, {'errors': {'X-Name': 'length must be at least 2'}}),
    ('GET', '/outer-optional?i=1&i=2&session=q', TENANT + [(b'cookie', b'session=c')], b'', 200,
     {'session': 'c', 'tenant': 't1', 'ids': [1, 2]}),
    ('GET', '/outer-optional', [], b'', 200, {'session': None, 'tenant': None, 'ids': None}),
    ('GET', '/etags', [(b'if-match', b'"a,b", "c"'), (b'if-match', b'W/"d\\",e"')], b'', 200,
     {'tags': ['"a,b"', '"c"', 'W/"d\\",e"']}),
    # A quoted string left open runs to the end of its field.
    ('GET', '/etags', [(b'if-match', b'a, "b, c'), (b'if-match', b'd"e, f'), (b'if-match', b'"g\\')], b'', 200,
     {'tags': ['a', '"b, c', 'd"e, f', '"g\\']}),
    ('GET', '/spaced?first+name=Al', [], b'', 200, {'first': 'Al', 'tag': []}),
    ('GET', '/spaced?first%20name=Al&a%2Bb=x&a+b=y', [], b'', 200, {'first': 'Al', 'tag': ['x']}),
    ('GET', '/renamed?page-no=0', [], b'', 422, None),
    ('GET', '/renamed', [], b'', 400, None),
    ('POST', '/login', FORM + TENANT, b'user=a&age=3&user=b', 200,
     {'login': {'user': 'b', 'age': 3, 'remember': False}, 'tenant': 't1'}),
    ('POST', '/login', FORM + TENANT, b'user=a', 422, None),
    ('POST', '/login', FORM + TENANT, b'user=a&age=x', 422, None),
    ('POST', '/login', FORM + TENANT, b'user=a&age=', 422, None),
    ('POST', '/login', [(b'content-type', b'application/json')] + TENANT, b'{"user": "a", "age": 3}', 415, None),
    ('POST', '/login', FORM, b'user=a&age=3', 400, None),
]


@pytest.mark.asyncio
@pytest.mark.parametrize('client_cls', [HTTP1Client, HTTP2Client])
async def test_each_parameter_is_bound_from_its_declared_source(client_cls):
    async with (served(_app()) as server,
                client_cls('127.0.0.1', server.server.port) as client):
        for method, path, headers, body, status, expected in SENT:
            response = await client.request(method, path, headers=headers, body=body)
            assert response.status == status, (path, headers, body, response.body)
            if expected is not None:
                assert json.loads(response.body) == expected, (path, headers, body)
            if path == '/renamed?page-no=0':
                assert list(json.loads(response.body)['errors']) == ['page-no']


@pytest.mark.asyncio
@pytest.mark.parametrize('unit', [b'\\"', b'"\\'])
async def test_an_unclosed_quote_is_split_in_linear_time(unit):
    value = b'"' + unit * 15_000
    async with (served(_app()) as server,
                HTTP2Client('127.0.0.1', server.server.port) as client):
        started = time.process_time()
        response = await client.request('GET', '/etags', headers=[(b'if-match', value)])
        assert time.process_time() - started < 1
    assert response.status == 200


def test_invalid_form_model_fails_at_registration():
    @dataclasses.dataclass
    class Invalid:
        ids: list[int]

    with pytest.raises(TypeError, match='Invalid.ids'):
        @BlackBull().route(path='/', methods=['POST'])
        async def search(form: Annotated[Invalid, Form()]):
            pass


@pytest.mark.asyncio
async def test_form_validation_precedes_dependencies():
    app = BlackBull()
    calls = []

    def provider():
        calls.append('called')

    @app.route(path='/', methods=['POST'])
    async def login(form: Annotated[Login, Form()], dep=Depends(provider)):
        return form.user

    assert (await native.post(app, '/')).status == 415
    assert (await native.post(app, '/', headers=FORM, body=b'age=x')).status == 422
    assert calls == []
    assert (await native.post(app, '/', headers=FORM, body=b'user=a&age=1')).body == b'a'
    assert calls == ['called']


@pytest.mark.asyncio
async def test_constraint_errors_distinguish_sources_with_the_same_name():
    app = BlackBull()

    @app.route(path='/')
    async def check(q: Annotated[str, Query('key'), MinLen(2)],
                    h: Annotated[str, Header('key'), MinLen(3)],
                    c: Annotated[str, Cookie('query.key'), MinLen(4)]):
        return 'ok'

    result = await native.get(app, '/?key=x', headers={'key': 'a', 'cookie': 'query.key=b'})
    assert result.status == 422
    assert set(json.loads(result.body)['errors']) == {'header.key', 'query.key', 'cookie.query.key'}


def test_reserved_openapi_headers_are_not_ordinary_parameters():
    app = BlackBull()

    @app.route(path='/')
    async def check(auth: Annotated[str, Header('Authorization')],
                    accept: Annotated[str, Header()], content_type: Annotated[str, Header()]):
        return 'ok'

    assert not generate_spec(app)['paths']['/']['get'].get('parameters')


def test_a_websocket_handler_binds_headers_and_repeated_queries():
    with (TestClient(_app()) as client,
          client.websocket_connect('/ws?t=x&t=y', headers=[('x-tenant', 't1')]) as ws):
        assert ws.receive_json() == {'tenant': 't1', 'tag': ['x', 'y']}


def test_the_spec_describes_each_source():
    paths = generate_spec(_app())['paths']
    params = {(p['in'], p['name']): p for p in paths['/orders']['get']['parameters']}
    assert params[('header', 'X-Tenant')]['required'] is True
    assert params[('cookie', 'session')]['required'] is False
    assert params[('query', 'tag')]['schema'] == {'type': 'array', 'items': {'type': 'string'}}
    assert params[('query', 'page')]['required'] is False
    ids = {(p['in'], p['name']): p for p in paths['/ids']['get']['parameters']}
    assert ids[('query', 'id')]['required'] is True
    assert ids[('query', 'id')]['schema'] == {'type': 'array', 'items': {'type': 'integer'}}
    assert ('header', 'trace-id') in ids
    via = {(p['in'], p['name']): p for p in paths['/via']['get']['parameters']}
    assert via[('header', 'X-Name')]['schema']['minLength'] == 2
    login = paths['/login']['post']
    assert list(login['requestBody']['content']) == ['application/x-www-form-urlencoded']
    schema = login['requestBody']['content']['application/x-www-form-urlencoded']['schema']
    assert schema['title'] == 'Login'
    assert schema['required'] == ['user', 'age']
    assert 'additionalProperties' not in schema
    assert {'415', '422'} <= set(login['responses'])


def _cfg():
    return 'c'


def _register(app, fn, **kwargs):
    app.route(path='/x/{item}', **kwargs)(fn)


async def _form_not_dataclass(form: Annotated[dict, Form()]): ...
async def _cookie_list(c: Annotated[list[str], Cookie()]): ...
async def _marker_and_depends(h: Annotated[str, Header()] = Depends(_cfg)): ...
async def _marker_on_path(item: Annotated[str, Header()]): ...
async def _two_bodies(body: bytes, form: Annotated[Login, Form()]): ...
async def _list_of_dicts(q: list[dict]): ...
async def _form_on_websocket(ws: WebSocket, form: Annotated[Login, Form()]): ...
async def _item_constraint(ids: list[Annotated[int, Ge(1)]]): ...
async def _marked_item_constraint(ids: Annotated[list[Annotated[int, Ge(1)]], Header()] | None = None): ...
async def _same_query_key(a: Annotated[int, Query('x')] = 1, b: Annotated[int, Query('x')] = 2): ...
async def _query_key_shadows_name(b: int = 0, a: Annotated[int, Query('b')] = 1): ...
async def _same_header(a: Annotated[str, Header('X-A')], b: Annotated[str, Header('x-a')]): ...
async def _same_cookie(a: Annotated[str, Cookie('s')], s: Annotated[str, Cookie()]): ...


def _provided():
    return [1]


def test_a_dependency_is_not_a_request_input():
    @BlackBull().route(path='/d')
    async def d(ids: list[Annotated[int, Ge(1)]] = Depends(_provided)):
        return ids


@pytest.mark.parametrize(('fn', 'kwargs'), [
    (_form_not_dataclass, {}),
    (_cookie_list, {}),
    (_marker_and_depends, {}),
    (_marker_on_path, {}),
    (_two_bodies, {'methods': ['POST']}),
    (_list_of_dicts, {}),
    (_form_on_websocket, {'scheme': Scheme.websocket}),
    (_item_constraint, {}),
    (_marked_item_constraint, {}),
    (_same_query_key, {}),
    (_query_key_shadows_name, {}),
    (_same_header, {}),
    (_same_cookie, {}),
], ids=['form-not-dataclass', 'cookie-list', 'marker-and-depends', 'marker-on-path',
        'two-bodies', 'list-of-dicts', 'form-on-websocket', 'item-constraint', 'marked-item-constraint',
        'same-query-key', 'query-key-shadows-name', 'same-header', 'same-cookie'])
def test_a_declaration_that_cannot_hold_is_refused_at_registration(fn, kwargs):
    with pytest.raises(TypeError):
        _register(BlackBull(), fn, **kwargs)
