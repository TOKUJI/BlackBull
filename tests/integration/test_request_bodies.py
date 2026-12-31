"""What a request body is taken for, and what is refused."""
from dataclasses import dataclass
from typing import Annotated

import pytest

from blackbull import BlackBull, Cookie, Form, UploadFile
from blackbull.env import reset_settings_cache
from tests.harness import exchange

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@dataclass
class Item:
    a: str = ''


def _post(path, body, content_type=None):
    fields = b'' if content_type is None else b'Content-Type: ' + content_type + b'\r\n'
    return (b'POST ' + path + b' HTTP/1.1\r\nHost: a\r\nCookie: user=me\r\nContent-Length: %d\r\n' % len(body)
            + fields + b'\r\n' + body)


# -- JSON ---------------------------------------------------------------------

@pytest.mark.parametrize('content_type,status', [
    (b'application/json', 200), (b'Application/JSON ; charset=utf-8', 200),
    (b'application/problem+json', 200), (b'application/vnd.api+json;v=1', 200),
    (None, 415), (b'', 415), (b'text/plain', 415), (b'text/plain; x=application/json', 415),
    (b'text/plain;+json', 415), (b'application/x-www-form-urlencoded', 415),
    (b'multipart/form-data; boundary=+json', 415), (b'application/jsonx', 415), (b'json', 415),
])
async def test_a_dataclass_body_is_read_only_from_json(content_type, status):
    """A page of another site can send the others with the user's cookies, unasked."""
    app, seen = BlackBull(), []

    @app.route(path='/', methods=['POST'])
    async def create(item: Item, user: Annotated[str, Cookie()]):
        seen.append((item.a, user))
        return 'ok'

    @app.route(path='/by-hand', methods=['POST'])
    async def by_hand(conn):
        return await conn.json()

    body = b'{"a": "b"}'
    typed, own = await exchange(app, _post(b'/', body, content_type), _post(b'/by-hand', body, content_type))
    assert (typed.status, seen) == (status, [('b', 'me')] if status == 200 else [])
    assert (own.status, own.body) == (200, b'{"a": "b"}')


# -- forms --------------------------------------------------------------------

@pytest.fixture
def max_fields(monkeypatch):
    def set_to(value):
        monkeypatch.setenv('BB_FORM_MAX_FIELDS', str(value))
        reset_settings_cache()
    yield set_to
    monkeypatch.undo()
    reset_settings_cache()


@pytest.mark.parametrize('path', [b'/form', b'/model'])
@pytest.mark.parametrize('limit,fields,status', [
    (None, 1000, 200), (None, 1001, 413), (3, 3, 200), (3, 4, 413), (0, 5000, 200)])
async def test_a_form_has_no_more_fields_than_the_limit(path, limit, fields, status, max_fields):
    if limit is not None:
        max_fields(limit)
    app = BlackBull()

    @app.route(path='/form', methods=['POST'])
    async def form(conn):
        return str(len(await conn.form()))

    @app.route(path='/model', methods=['POST'])
    async def model(item: Annotated[Item, Form()]):
        return item.a

    urlencoded = b'application/x-www-form-urlencoded'
    body = b'&'.join(b'a%d=1' % n for n in range(fields - 1)) + b'&a=x'
    answer, after = await exchange(app, _post(path, body, urlencoded), _post(path, b'a=b', urlencoded))
    assert answer.status == status
    if status == 200:
        assert answer.body == (str(fields).encode() if path == b'/form' else b'x')
    assert after.status == 200


async def test_the_query_string_has_no_field_limit(max_fields):
    max_fields(2)
    app = BlackBull()

    @app.route(path='/')
    async def count(conn):
        return str(len(conn.query))

    [answer] = await exchange(app, b'GET /?a=1&b=2&c=3 HTTP/1.1\r\nHost: a\r\n\r\n')
    assert (answer.status, answer.body) == (200, b'3')


@pytest.mark.parametrize('written', [b'image/png', b'  image/png', b'image/png ', b'image/png\t', b'\timage/png \t '])
async def test_the_type_of_an_upload_has_no_space_around_it(written):
    app = BlackBull()

    @app.route(path='/', methods=['POST'])
    async def upload(file: UploadFile):
        return repr((file.content_type, file.filename))

    body = (b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.png" \r\nContent-Type:' + written
            + b'\r\n\r\nx\r\n--b--\r\n')
    [answer] = await exchange(app, _post(b'/', body, b'multipart/form-data; boundary=b'))
    assert (answer.status, answer.body) == (200, b"('image/png', 'a.png')")
