import pytest
from beartype.roar import BeartypeCallHintParamViolation

from blackbull import Response
from blackbull.native import NativeResponse
from blackbull.response import wrap_native_send


def test_response_snapshots_input_and_checks_edits_at_send():
    value = bytearray(b'one')
    response = Response(b'ok', headers=[('X-Test', value), (b'x-test', b'two')])
    value.clear()
    assert response.headers[1:] == [(b'X-Test', b'one'), (b'x-test', b'two')]
    response.headers.append((b'Content-Length', b'2'))
    native = response.to_native()
    response.headers[-1] = (b'Content-Length', b'2\r\n')
    with pytest.raises(ValueError):
        response.to_native()
    assert list(native.header) == [
        (b'content-type', b'text/html; charset=utf-8'),
        (b'x-test', b'one'), (b'x-test', b'two'), (b'content-length', b'2'),
    ]


@pytest.mark.parametrize('section', ['header', 'trailers'])
def test_native_response_snapshots_mutable_pairs(section):
    pair = [b'x-test', b'original']
    response = NativeResponse()
    setattr(response, section, [pair])
    pair[1] = b'changed'
    assert list(getattr(response, section)) == [(b'x-test', b'original')]


@pytest.mark.parametrize('make_pair', [
    lambda: {b'name': 1, b'value': 2}, lambda: {b'name', b'value'},
    lambda: iter((b'name', b'value')), lambda: (b'name',),
])
@pytest.mark.asyncio
async def test_rejects_non_pairs(make_pair):
    async def unexpected(event):
        pytest.fail('invalid fields reached the application')

    send = wrap_native_send(unexpected, warn_dicts=False)
    with pytest.raises(TypeError):
        Response(b'ok', headers=[make_pair()])
    for section in ('header', 'trailers'):
        with pytest.raises((TypeError, BeartypeCallHintParamViolation)):
            NativeResponse(**{section: [make_pair()]})
        response = NativeResponse(**{section: []})
        with pytest.raises(TypeError):
            getattr(response, section).append([make_pair()])
    with pytest.raises((TypeError, BeartypeCallHintParamViolation)):
        await send(b'ok', 200, [make_pair()])
    for kind in ('start', 'trailers', 'push'):
        with pytest.raises(TypeError):
            await send({'type': 'http.response.' + kind, 'headers': [make_pair()]})


@pytest.mark.parametrize('section', ['header', 'trailers'])
@pytest.mark.asyncio
async def test_asgi_edits_are_rechecked(section):
    async def unexpected(event):
        pytest.fail('invalid fields reached the application')

    event, = NativeResponse(**{section: []}).to_asgi()
    event['headers'].append((b'x-test', b'invalid\r\n'))
    with pytest.raises(ValueError):
        await wrap_native_send(unexpected, warn_dicts=False)(event)
