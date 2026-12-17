"""The binder accepts what the generated OpenAPI schema describes, on HTTP/1.1
and HTTP/2, and every typed text input reads numbers the same way."""
import dataclasses
import json
from typing import Annotated
from urllib.parse import quote

import jsonschema
import pytest
from annotated_types import Ge

from blackbull import BlackBull, Connection
from blackbull.client import HTTP1Client, HTTP2Client
from blackbull.openapi import generate_spec
from tests.harness import served

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@dataclasses.dataclass
class Line:
    sku: str
    quantity: Annotated[int, Ge(1)]


@dataclasses.dataclass
class Order:
    lines: list[Line]
    note: str | None = None
    priority: int = 0
    weight: float = 0.0


@dataclasses.dataclass
class Numbers:
    n: int
    x: float = 0.0


def _app():
    app = BlackBull()

    @app.route(path='/orders', methods=['POST'])
    async def create(order: Order):
        return {'ok': True}

    @app.route(path='/form', methods=['POST'])
    async def form(conn: Connection):
        await conn.form(Numbers)
        return {'ok': True}

    @app.route(path='/query')
    async def query(n: int, x: float = 0.0):
        return {'ok': True}

    @app.route(path='/bare/{n}')
    async def bare(n: int):
        return {'ok': True}

    @app.route(path='/typed/{n:int}')
    async def typed(n: int):
        return {'ok': True}

    return app


_LINE = {'sku': 'a', 'quantity': 1}
BODIES = [
    {'lines': [_LINE]},
    {'lines': [], 'note': None, 'priority': 2, 'weight': 1},
    {'lines': [{'sku': 'a', 'quantity': 0}]},          # below the minimum
    {'lines': [{'sku': 'a', 'quantity': '1'}]},        # a numeric string is not a number
    {'lines': [{'sku': 'a', 'quantity': True}]},
    {'lines': [{**_LINE, 'colour': 'red'}]},           # unknown key, nested
    {'lines': [], 'coupon': 'x'},                      # unknown key, top level
    {'lines': None},
    {'lines': [], 'priority': None},                   # null where None is not allowed
    {},
]
# JSON Schema calls 1.0 an integer; the binder wants the int the annotation names.
STRICTER_THAN_SCHEMA = [{'lines': [{'sku': 'a', 'quantity': 1.0}]}]


def _request_schema(app) -> jsonschema.Validator:
    body = generate_spec(app)['paths']['/orders']['post']['requestBody']
    return jsonschema.Draft202012Validator(body['content']['application/json']['schema'])


@pytest.mark.parametrize('client_cls', [HTTP1Client, HTTP2Client])
async def test_the_binder_accepts_exactly_what_the_schema_describes(client_cls):
    app = _app()
    schema = _request_schema(app)
    async with (served(app) as server,
                client_cls('127.0.0.1', server.server.port) as client):
        for body in BODIES + STRICTER_THAN_SCHEMA:
            response = await client.request(
                'POST', '/orders', headers=[(b'content-type', b'application/json')],
                body=json.dumps(body).encode())
            accepted = response.status == 200
            assert response.status in (200, 422), (body, response.status)
            stricter = any(body is s for s in STRICTER_THAN_SCHEMA)  # 1 == 1.0 in Python
            expected = schema.is_valid(body) and not stricter
            assert accepted == expected, (body, response.status)


INTEGERS = [('5', True), ('-5', True), ('007', True), ('+5', False), (' 5', False),
            ('1_000', False), ('٣', False), ('5.0', False), ('', False)]
FLOATS = [('1.5', True), ('-2', True), ('1e3', True), ('2.5E-1', True), ('nan', False),
          ('inf', False), ('1e999', False), ('1_0.5', False), (' 2', False), ('.5', False)]


async def _statuses(client, raw_int: str, raw_float: str) -> dict[str, int]:
    form = f'n=1&x={quote(raw_float)}' if raw_int == '1' else f'n={quote(raw_int)}'
    return {
        'query': (await client.request(
            'GET', f'/query?n={quote(raw_int)}&x={quote(raw_float)}')).status,
        'bare': (await client.request('GET', f'/bare/{quote(raw_int)}')).status,
        'typed': (await client.request('GET', f'/typed/{quote(raw_int)}')).status,
        'form': (await client.request(
            'POST', '/form', body=form.encode(),
            headers=[(b'content-type', b'application/x-www-form-urlencoded')])).status,
    }


@pytest.mark.parametrize('client_cls', [HTTP1Client, HTTP2Client])
async def test_every_text_input_reads_numbers_alike(client_cls):
    async with (served(_app()) as server,
                client_cls('127.0.0.1', server.server.port) as client):
        for raw, ok in INTEGERS:
            got = await _statuses(client, raw, '0')
            if raw == '':
                got.pop('bare'), got.pop('typed')  # an empty segment routes nowhere
            assert all((status == 200) == ok for status in got.values()), (raw, got)
        for raw, ok in FLOATS:
            got = await _statuses(client, '1', raw)
            del got['bare'], got['typed']
            assert all((status == 200) == ok for status in got.values()), (raw, got)
