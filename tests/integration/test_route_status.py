"""``route(status=...)`` is the one place a simplified handler's success status
is declared: the response sent on HTTP/1.1 and HTTP/2 and the generated
OpenAPI agree, and the request body is described only when it is read."""
import dataclasses
from http import HTTPStatus

import pytest

from blackbull import BlackBull, HTTPException, Response, WebSocket
from blackbull.client import HTTP1Client, HTTP2Client
from blackbull.openapi import generate_spec
from blackbull.utils import Scheme
from tests.harness import served

pytestmark = pytest.mark.integration


@dataclasses.dataclass
class Accepted:
    id: int


@dataclasses.dataclass
class Order:
    qty: int


class Money:
    def __init__(self, cents):
        self.cents = cents


class Wrapped:
    pass


async def _passthrough(conn, receive, send, call_next):
    await call_next(conn, receive, send)


def _app():
    app = BlackBull()
    app.register_converter(Money, lambda m: {'cents': m.cents})
    app.register_converter(Wrapped, lambda w: Money(1))

    @app.route(methods=['POST'], path='/accepted', status=HTTPStatus.CREATED)
    async def accepted() -> Accepted:
        return Accepted(id=1)

    @app.route(methods=['POST'], path='/model', status=HTTPStatus.CREATED,
               response_model=Accepted, middlewares=[_passthrough])
    async def model():
        return {'id': 2, 'internal': 'x'}

    @app.route(path='/text', status=HTTPStatus.ACCEPTED)
    def text():
        return 'queued'

    @app.route(path='/stream', status=HTTPStatus.ACCEPTED)
    async def stream():
        yield b'a'
        yield b'b'

    @app.route(path='/converted', status=HTTPStatus.CREATED)
    async def converted():
        return Money(5)

    @app.route(path='/converted-twice', status=HTTPStatus.CREATED)
    async def converted_twice():
        return Wrapped()

    @app.route(path='/explicit', status=HTTPStatus.CREATED)
    async def explicit():
        return Response(b'seen', status=HTTPStatus.SEE_OTHER)

    @app.route(path='/refused', status=HTTPStatus.CREATED)
    async def refused():
        raise HTTPException(HTTPStatus.CONFLICT, 'taken')

    @app.route(methods=['DELETE', 'GET'], path='/gone', status=HTTPStatus.NO_CONTENT)
    async def gone():
        return None

    @app.route(path='/empty', status=HTTPStatus.CREATED)
    async def empty():
        return None

    @app.route(path='/body-on-204', status=HTTPStatus.NO_CONTENT)
    async def body_on_204():
        return {'id': 3}

    @app.route(methods=['POST'], path='/undeclared')
    async def undeclared(body: bytes):
        return body

    return app


SENT = {
    ('POST', '/accepted'): (201, b'{"id": 1}'),
    ('POST', '/model'): (201, b'{"id": 2}'),
    ('GET', '/text'): (202, b'queued'),
    ('GET', '/stream'): (202, b'ab'),
    ('GET', '/converted'): (201, b'{"cents": 5}'),
    ('GET', '/explicit'): (303, b'seen'),
    ('DELETE', '/gone'): (204, b''),
    ('GET', '/empty'): (201, b''),
    ('HEAD', '/text'): (202, b''),
    ('HEAD', '/gone'): (204, b''),
    ('POST', '/undeclared'): (200, b'raw'),
}


@pytest.mark.asyncio
@pytest.mark.parametrize('client_cls', [HTTP1Client, HTTP2Client])
async def test_the_declared_status_is_sent(client_cls):
    async with (served(_app()) as server,
                client_cls('127.0.0.1', server.server.port) as client):
        for (method, path), (status, body) in SENT.items():
            response = await client.request(method, path, body=b'raw' if method == 'POST' else b'')
            assert (response.status, response.body) == (status, body), (method, path)
            if status == 204:
                assert b'content-length' not in response.headers
        refused = await client.request('GET', '/refused')
        assert refused.status == 409
        for path in ('/body-on-204', '/converted-twice'):
            assert (await client.request('GET', path)).status == 500, path


def test_the_spec_describes_the_declared_status_and_only_a_read_body():
    app = _app()

    @app.route(methods=['POST'], path='/order')
    async def order(o: Order):
        return {}

    @app.route(methods=['POST'], path='/manual')
    async def manual(conn):
        return await conn.body()

    @app.route(methods=['POST'], path='/full')
    async def full(conn, receive, send):
        pass

    paths = generate_spec(app)['paths']
    accepted = paths['/accepted']['post']
    assert 'requestBody' not in accepted
    assert list(accepted['responses']) == ['201']
    assert accepted['responses']['201']['description'] == 'Created'
    assert accepted['responses']['201']['content']['application/json']['schema']['title'] == 'Accepted'
    assert list(paths['/model']['post']['responses']) == ['201']
    assert paths['/gone']['delete']['responses'] == {'204': {'description': 'No Content'}}
    assert paths['/text']['get']['responses'] == {'202': {'description': 'Accepted'}}
    order_body = paths['/order']['post']['requestBody']['content']['application/json']['schema']
    assert order_body['title'] == 'Order'
    for path in ('/undeclared', '/manual', '/full'):
        assert 'requestBody' in paths[path]['post'], path
        assert list(paths[path]['post']['responses']) == ['200'], path


async def _full(conn, receive, send):
    pass


async def _ws(ws: WebSocket):
    pass


async def _simple():
    return None


@pytest.mark.parametrize(('register', 'error'), [
    (lambda app: app.route(path='/f', status=201)(_full), TypeError),
    (lambda app: app.route(path='/w', scheme=Scheme.websocket, status=201)(_ws), TypeError),
    (lambda app: app.route(path='/m', status=204, response_model=Accepted)(_simple), TypeError),
    (lambda app: app.route(path='/r', status=302)(_simple), ValueError),
    (lambda app: app.route(path='/e', status=404)(_simple), ValueError),
    (lambda app: app.route(path='/u', status=299)(_simple), ValueError),
], ids=['full-handler', 'websocket', 'model-on-204', 'redirect', 'error', 'unknown'])
def test_a_status_that_cannot_hold_is_refused_at_registration(register, error):
    with pytest.raises(error):
        register(BlackBull())

