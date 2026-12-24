"""Cache reuses a response only for a request that would have got the same one."""
import logging
import tracemalloc

import pytest

from blackbull import BlackBull, Connection, Response
from blackbull.client import HTTP1Client, HTTP2Client
from blackbull.env import reset_settings_cache
from blackbull.headers import Headers
from blackbull.middleware import Cache, TrustedProxy, as_middleware
from tests.harness import exchange, served

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
CLIENTS = pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client], ids=['h1', 'h2'])


@pytest.fixture(params=['0', '1'], ids=['native', 'asgi-scope'])
def scope_lane(request, monkeypatch):
    monkeypatch.setenv('BB_FORCE_ASGI_SCOPE', request.param)
    reset_settings_cache()


def _app(render, *inner, path='/r', methods=('GET',), vary=None, **cache):
    """*render(conn)* gives the page; its number tells a fresh one from a replay."""
    app = BlackBull()
    for middleware in (Cache(max_age=60, **cache), *inner):
        app.use(middleware)
    rendered = []

    @app.route(path=path, methods=list(methods))
    async def page(conn):
        rendered.append(1)
        return Response(render(conn, await conn.body()) + b':%d' % len(rendered),
                        headers=[(b'vary', vary)] if vary else [])

    return app, rendered


async def _pages(app, client_type, *requests):
    """The page each ``(method, path, headers, body)`` gets, in turn."""
    async with served(app) as server, client_type('127.0.0.1', server.server.port) as client:
        return [(await client.request(method, path, headers=headers, body=body)).body
                for method, path, headers, body in requests]


def _get(*headers, path='/r'):
    return 'GET', path, list(headers), b''


@CLIENTS
async def test_every_line_of_a_varying_field_counts(client_type):
    app, _ = _app(lambda conn, _: b' '.join(v for _, v in conn.headers.getlist(b'accept-language')),
                  vary=b'Accept-Language')
    french, german, english = ((b'accept-language', v) for v in (b'fr', b'de', b'en'))
    assert await _pages(app, client_type, _get(french, english), _get(french, german),
                        _get(french, english)) == [b'fr en:1', b'fr de:2', b'fr en:1']


@CLIENTS
async def test_a_cookie_on_two_lines_counts_as_a_whole(client_type):
    app, _ = _app(lambda conn, _: conn.cookies['session'].encode(), vary=b'Cookie')
    split = lambda user: _get((b'cookie', b'theme=dark'), (b'cookie', b'session=' + user))
    assert await _pages(app, client_type, split(b'alice'), split(b'bob'),
                        split(b'alice')) == [b'alice:1', b'bob:2', b'alice:1']


@CLIENTS
async def test_an_absent_field_differs_from_an_empty_one(client_type):
    app, _ = _app(lambda conn, _: b'yes' if b'x-flag' in conn.headers else b'no', vary=b'X-Flag')
    assert await _pages(app, client_type, _get((b'x-flag', b'')), _get(),
                        _get((b'x-flag', b''))) == [b'yes:1', b'no:2', b'yes:1']


@CLIENTS
async def test_two_lines_differ_from_one_that_joins_them(client_type):
    """A handler that reads the first line sees another value."""
    app, _ = _app(lambda conn, _: conn.headers.get(b'x-tenant'), vary=b'X-Tenant')
    name = b'x-tenant'
    assert await _pages(app, client_type, _get((name, b'alice'), (name, b'bob')),
                        _get((name, b'alice, bob'))) == [b'alice:1', b'alice, bob:2']


async def test_a_zone_keeps_its_case():
    app, _ = _app(lambda conn, _: conn.headers.get(b'host'))
    assert await _pages(app, HTTP1Client, _get((b'host', b'[fe80::1%25ethA]')),
                        _get((b'host', b'[fe80::1%25etha]'))) == [
        b'[fe80::1%25ethA]:1', b'[fe80::1%25etha]:2']


async def test_an_unreadably_long_port_is_not_the_default_one():
    app, _ = _app(lambda conn, _: conn.headers.get(b'host')[:4])
    assert await _pages(app, HTTP1Client, _get((b'host', b'a:' + b'1' * 4301)),
                        _get((b'host', b'a'))) == [b'a:11:1', b'a:2']


@CLIENTS
@pytest.mark.parametrize('method', ['GET', 'POST', 'QUERY'])
async def test_a_request_with_a_body_always_reaches_the_handler(client_type, method):
    app, _ = _app(lambda _, body: body or b'none', methods=[method],
                  cacheable_methods={'GET', method})
    send = lambda body: (method, '/r', [(b'content-type', b'text/plain'),
                                        (b'content-length', b'%d' % len(body))], body)
    assert await _pages(app, client_type, send(b''), send(b'alice'), send(b'bob'), send(b'alice'),
                        send(b'')) == [b'none:1', b'alice:2', b'bob:3', b'alice:4', b'none:1']


@pytest.mark.usefixtures('scope_lane')
async def test_http2_can_tell_that_there_is_no_body_without_a_length():
    app, _ = _app(lambda _, body: body, methods=['POST'], cacheable_methods={'POST'})
    assert await _pages(app, HTTP2Client, ('POST', '/r', [], b''), ('POST', '/r', [], b'x'),
                        ('POST', '/r', [], b'')) == [b':1', b'x:2', b':1']


async def test_a_warm_up_body_always_reaches_the_handler():
    app, rendered = _app(lambda _, body: body, methods=['POST'], cacheable_methods={'POST'})
    conn = Connection(method='POST', path='/r', raw_path=b'/r', headers=Headers([(b'host', b'a')]))
    await app.warm_request(conn, body=b'x', n=2)
    assert len(rendered) == 2


@CLIENTS
@pytest.mark.usefixtures('scope_lane')
@pytest.mark.parametrize('outer', ['reads the body', 'drops its length'])
async def test_a_body_an_outer_middleware_handled_still_counts(client_type, outer):
    app = BlackBull()

    @as_middleware
    async def handles(conn, receive, send, call_next):
        if outer == 'reads the body':
            await conn.body()
        else:
            conn.headers = Headers([f for f in conn.headers if f[0] != b'content-length'])
        await call_next(conn, receive, send)

    app.use(handles)
    app.use(Cache(max_age=60, cacheable_methods={'POST'}))

    @app.route(path='/r', methods=['POST'])
    async def echo(conn):
        return await conn.body()

    post = lambda body: ('POST', '/r', [], body)
    assert await _pages(app, client_type, post(b'alice'), post(b'bob')) == [b'alice', b'bob']


async def test_a_chunked_request_always_reaches_the_handler():
    app, _ = _app(lambda _, body: body, methods=['POST'], cacheable_methods={'POST'})
    post = (b'POST /r HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: chunked\r\n\r\n'
            b'3\r\n%b\r\n0\r\n\r\n')
    replies = await exchange(app, post % b'ann', post % b'bob')
    assert [r.body for r in replies] == [b'ann:1', b'bob:2']


@CLIENTS
async def test_a_forwarded_prefix_has_its_own_entry(client_type):
    app = BlackBull(trusted_proxies=['127.0.0.1'])
    app.use(Cache(max_age=60))

    @app.route(path='/r')
    async def page(conn):
        return conn.root_path

    prefix = lambda value: _get((b'x-forwarded-prefix', value))
    assert await _pages(app, client_type, prefix(b'/a'), prefix(b'/b')) == [b'/a', b'/b']


@CLIENTS
async def test_paths_that_only_decode_alike_have_their_own_entries(client_type):
    app, _ = _app(lambda conn, _: conn.raw_path, path='/{name}')
    pages = await _pages(app, client_type, _get(path='/caf%E9'), _get(path='/caf%E8'),
                         _get(path='/caf%E9'))
    assert pages == [b'/caf%E9:1', b'/caf%E8:2', b'/caf%E9:1']


@CLIENTS
async def test_an_inner_middleware_that_takes_the_cookie_away_does_not_share_its_page(client_type):
    @as_middleware
    async def session(conn, receive, send, call_next):
        conn.state['user'] = conn.cookies.get('session', 'guest')
        conn.headers = Headers(f for f in conn.headers if f[0] != b'cookie')
        await call_next(conn, receive, send)

    app, _ = _app(lambda conn, _: conn.state['user'].encode(), session, vary=b'Cookie')
    alice = _get((b'cookie', b'session=alice'))
    assert await _pages(app, client_type, alice, _get(), alice) == [b'alice:1', b'guest:2', b'alice:1']


@CLIENTS
async def test_headers_an_inner_middleware_adds_are_not_the_requests(client_type):
    @as_middleware
    async def add(conn, receive, send, call_next):
        conn.headers.append([(b'cookie', b'seen=1'), (b'if-none-match', b'*')])
        await call_next(conn, receive, send)

    app, _ = _app(lambda *_: b'page', add, vary=b'Cookie')
    alice = _get((b'cookie', b'session=alice'))
    assert await _pages(app, client_type, alice, alice) == [b'page:1', b'page:1']


async def test_long_varying_values_are_not_kept(monkeypatch):
    """100 clients with 40 kB of Accept-Language each must not leave 4 MB."""
    monkeypatch.setattr(logging.root.manager, 'disable', logging.CRITICAL)  # pytest keeps records
    app, rendered = _app(lambda *_: b'x', path='/{n}', vary=b'Accept-Language')
    requests = [_get(*[(b'accept-language', b'%d' % n + b'a' * 7900)] * 5, path=f'/{n}')
                for n in range(100)]
    async with served(app) as server, HTTP1Client('127.0.0.1', server.server.port) as client:
        async def visit():
            for method, path, headers, _ in requests:
                await client.request(method, path, headers=headers)
        tracemalloc.start()
        try:
            await visit()
            kept = tracemalloc.get_traced_memory()[0]
        finally:
            tracemalloc.stop()
        await visit()
    assert len(rendered) == 100
    assert kept < 1_500_000


@CLIENTS
@pytest.mark.parametrize('edit', [
    lambda lines: lines.pop(),
    lambda lines: lines.reverse(), lambda lines: lines.sort(reverse=True), lambda lines: lines.clear(),
], ids=['pop', 'reverse', 'sort', 'clear'])
@pytest.mark.parametrize('read', [
    lambda headers, name: headers.getlist(name), lambda headers, name: headers[name],
], ids=['getlist', 'index'])
async def test_editing_a_returned_list_does_not_change_the_request(client_type, edit, read):
    app = BlackBull()

    @as_middleware
    async def outer(conn, receive, send, call_next):
        for name in (b'x-forwarded-for', b'cookie'):
            edit(read(conn.headers, name))
        await call_next(conn, receive, send)

    app.use(outer)
    app.use(TrustedProxy(['127.0.0.1']))

    @app.route(path='/r')
    async def seen(conn):
        return f'{conn.client[0]} {sorted(conn.cookies)}'

    assert await _pages(app, client_type, _get(
        (b'x-forwarded-for', b'6.6.6.6'), (b'x-forwarded-for', b'8.8.8.8'),
        (b'cookie', b'a=1'), (b'cookie', b'b=2'))) == [b"8.8.8.8 ['a', 'b']"]
