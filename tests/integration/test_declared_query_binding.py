"""Declared query parameters bind as the full ``parse_qsl`` parse did, end to
end: only the declared names are read, the last occurrence wins, and a value
that does not coerce is a 400 naming the decoded value."""
import pytest

from blackbull import BlackBull
from blackbull.env import reset_settings_cache
from tests.harness import exchange

pytestmark = pytest.mark.asyncio


def _app() -> BlackBull:
    app = BlackBull()

    @app.route(path='/int')
    async def as_int(page: int):
        return str(page)

    @app.route(path='/str')
    async def as_str(q: str):
        return q

    return app


async def _get(target: bytes) -> tuple[int, bytes]:
    [response] = await exchange(_app(), b'GET ' + target + b' HTTP/1.1\r\nHost: a\r\n\r\n')
    return response.status, response.body


@pytest.mark.parametrize('target,body', [
    (b'/str?%71=hello', b'hello'),
    (b'/str?q=hello&unused=%zz', b'hello'),
    (b'/str?q=a&q=b', b'b'),
    (b'/int?page=7', b'7'),
    (b'/int?page=-7', b'-7'),
    (b'/int?page=%37', b'7'),
], ids=['percent-encoded name', 'an extra field is not decoded', 'the last occurrence wins',
        'digits', 'leading minus', 'percent-encoded digit'])
async def test_a_declared_name_binds_as_the_full_parse_did(target, body):
    assert await _get(target) == (200, body)


@pytest.mark.parametrize('target', [b'/int?page=1+2', b'/int?page=', b'/int?page=x%20y',
                                    b'/int?page=+7', b'/int?page=%2B7', b'/int?page=1_0',
                                    b'/int?page=7%20'],
                         ids=['plus-separated digits', 'blank', 'not a number', 'leading space',
                              'leading plus', 'underscore', 'trailing space'])
async def test_a_value_that_does_not_coerce_is_400(target):
    assert (await _get(target))[0] == 400


async def test_the_400_names_the_decoded_value(monkeypatch):
    monkeypatch.setenv('BLACKBULL_ENV', 'development')
    reset_settings_cache()
    status, body = await _get(b'/int?page=x%20y')
    assert status == 400 and b'x y' in body and b'x%20y' not in body
