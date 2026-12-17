"""RFC 9110 §9.1 and §15.5.6: an unrecognized method is 501, a recognized one
the target does not allow is 405 with Allow; the same on HTTP/1.1 and HTTP/2."""
import pytest

from blackbull import BlackBull
from blackbull.client import HTTP1Client, HTTP2Client
from tests.harness import served


def _app():
    app = BlackBull()

    @app.route(path='/doc', methods=['GET'])
    async def doc():
        return 'doc'

    @app.route(path='/cache', methods=['PURGE'])
    async def purge():
        return 'purged'

    return app


CASES = [
    # (method, path, status, allow)
    ('FOO', '/doc', 501, None),
    ('FOO', '/missing', 501, None),
    ('DELETE', '/doc', 405, b'GET, HEAD'),
    ('PURGE', '/doc', 405, b'GET, HEAD'),  # recognized: a route registers it
    ('PURGE', '/cache', 200, None),
    ('DELETE', '/missing', 404, None),
]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize('client_cls', [HTTP1Client, HTTP2Client])
@pytest.mark.parametrize('method, path, status, allow', CASES)
async def test_an_unrecognized_method_is_501(client_cls, method, path, status, allow):
    async with served(_app()) as server:
        async with client_cls('127.0.0.1', server.server.port) as client:
            response = await client.request(method, path)
    assert response.status == status
    assert (response.headers.get(b'allow') or None) == allow
