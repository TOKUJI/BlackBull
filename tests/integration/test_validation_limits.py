import json
import time
from dataclasses import dataclass

import pytest

from blackbull import BlackBull
from blackbull.client import HTTP1Client, HTTP2Client
from blackbull.testing import native
from tests.harness import served

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@dataclass
class Labels:
    labels: dict[str, list[str]]


@dataclass
class Choice:
    items: list[str] | list[int]


@pytest.fixture
def app():
    app = BlackBull()

    @app.route(path='/labels', methods=['POST'])
    async def labels(body: Labels):
        return str(sum(map(len, body.labels.values())))

    @app.route(path='/choice', methods=['POST'])
    async def choice(body: Choice):
        return str(len(body.items))

    return app


async def test_valid_items_do_not_copy_the_parent_key(app):
    async def cost(key, first):
        payload = json.dumps({'labels': {key: [first] + ['ok'] * 16000}}).encode()
        samples = []
        for _ in range(3):
            start = time.perf_counter()
            reply = await native.post(app, '/labels', body=payload)
            samples.append(time.perf_counter() - start)
            assert (reply.status, reply.body) == (200, b'16001')
        return min(samples)

    # Same body size and item count, only the position of the long string changes.
    long = 'x' * 262144
    short_key = await cost('a', long)
    assert await cost(long, 'a') < 5 * short_key


@pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client])
async def test_validation_limits(app, client_type):
    async with served(app) as server, client_type('127.0.0.1', server.server.port) as client:
        async def post(key, items):
            return await client.request('POST', '/labels', body=json.dumps(
                {'labels': {key: items}}).encode())

        exact = await post('a', [1] * 100)
        assert exact.status == 422
        assert json.loads(exact.body)['errors'] == {
            f'labels.a.{i}': 'must be a string' for i in range(100)}

        unknown = await client.request('POST', '/labels', body=json.dumps(
            {'labels': {}, '😀' * 6000: 1}).encode())
        assert unknown.status == 422
        assert json.loads(unknown.body)['errors'] == {'': 'additional errors omitted'}

        for key, count in [('a', 101), ('😀' * 1000, 8), ('x' * 66000, 1)]:
            invalid = await post(key, [1] * count)
            assert invalid.status == 422
            assert len(invalid.body) <= 65536
            assert json.loads(invalid.body)['errors'][''] == 'additional errors omitted'


@pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client])
async def test_rejected_union_branch_does_not_consume_the_error_budget(app, client_type):
    async with served(app) as server, client_type('127.0.0.1', server.server.port) as client:
        reply = await client.request('POST', '/choice', body=json.dumps({'items': [1] * 200}).encode())
        assert (reply.status, reply.body) == (200, b'200')
