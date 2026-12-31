"""A foreign ASGI 3.0 application on BlackBull's server, through ASGIApp (BLA-673)."""
import asyncio
import gc
import logging
import ssl
from http import HTTPStatus

from hpack import Decoder, Encoder
import pytest

from blackbull import ASGIApp, BlackBull, Response
from blackbull.client import HTTP1Client, HTTP2Client, WebSocketClient, WebSocketH2Client
from blackbull.env import reset_settings_cache
from blackbull.router import ConfigurationError, HTTPException
from blackbull.protocol.frame_types import ErrorCodes
from blackbull.server import Server
from blackbull.protocol.http1 import ChunkedDecoder, MessageError
from blackbull.utils import Scheme
from blackbull.websocket import WebSocket
from tests.conformance.http2._harness import h2_connect, h2_section, h2_terminal
from tests.harness import served


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

CLIENTS = pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client],
                                  ids=['h1', 'h2'])


@pytest.fixture
def force_env(monkeypatch):
    def set_force(value: str):
        monkeypatch.setenv('BB_FORCE_ASGI_SCOPE', value)
        reset_settings_cache()
    yield set_force
    monkeypatch.delenv('BB_FORCE_ASGI_SCOPE', raising=False)
    reset_settings_cache()


async def _ok(scope, receive, send):
    if scope['type'] == 'lifespan':
        return
    await send({'type': 'http.response.start', 'status': 200,
                'headers': [(b'content-type', b'text/plain')]})
    await send({'type': 'http.response.body', 'body': b'ok'})


async def _get(app, path='/', client_type=HTTP1Client, **server_kwargs):
    async with served(app, **server_kwargs) as server:
        async with client_type('127.0.0.1', server.server.port) as client:
            return await asyncio.wait_for(client.request('GET', path), 5)


# --- selecting the adapter ----------------------------------------------

@CLIENTS
async def test_asgi_true_serves_a_foreign_app_an_asgi_scope(client_type):
    seen = []

    async def foreign(scope, receive, send):
        seen.append(scope)
        await _ok(scope, receive, send)

    reply = await _get(foreign, '/p?q=1', client_type, asgi=True)

    assert (reply.status, reply.body) == (200, b'ok')
    scope = seen[0]
    assert type(scope) is dict
    assert (scope['type'], scope['method'], scope['path'], scope['query_string']) == (
        'http', 'GET', '/p', b'q=1')
    assert all(type(k) is bytes and type(v) is bytes for k, v in scope['headers'])


async def test_the_env_var_selects_the_adapter(force_env):
    force_env('1')

    reply = await _get(_ok)

    assert (reply.status, reply.body) == (200, b'ok')


async def test_a_bare_native_callable_is_not_wrapped(force_env):
    force_env('0')
    seen = []

    async def native(conn, receive, send):
        seen.append(type(conn).__name__)
        await send(Response(b'native').to_native())

    reply = await _get(native)

    assert (reply.body, seen) == (b'native', ['Connection'])


def test_asgi_false_with_the_env_var_is_refused(force_env):
    force_env('1')

    with pytest.raises(ConfigurationError, match='BB_FORCE_ASGI_SCOPE'):
        Server(_ok, asgi=False)


def test_unknown_server_keywords_are_rejected():
    with pytest.raises(TypeError):
        Server(_ok, no_such_option=1)


# --- supervising the foreign app -----------------------------------------

def _misbehaving(record):
    async def foreign(scope, receive, send):
        if scope['type'] == 'lifespan':
            return
        path = scope['path']
        if path == '/raise':
            raise ValueError('boom')
        if path == '/return':
            return
        try:
            if path == '/body-first':
                await send({'type': 'http.response.body', 'body': b'x'})
            elif path == '/bogus':
                await send({'type': 'http.bogus'})
            elif path == '/twice':
                await send({'type': 'http.response.start', 'status': 200, 'headers': []})
                await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            elif path == '/after-end':
                await _ok(scope, receive, send)
                await send({'type': 'http.response.body', 'body': b'late'})
        except RuntimeError:
            record.append(path)
            if path == '/twice':
                await send({'type': 'http.response.body', 'body': b'once'})
            return
    return foreign


@CLIENTS
@pytest.mark.parametrize('path', ['/raise', '/return'])
async def test_failing_before_the_response_starts_answers_500_and_logs(
        client_type, path, caplog):
    with caplog.at_level(logging.ERROR, logger='blackbull'):
        reply = await _get(_misbehaving([]), path, client_type, asgi=True)

    assert reply.status == 500
    assert any(r.levelno == logging.ERROR for r in caplog.records)


@pytest.mark.parametrize('mounted', [False, True])
@pytest.mark.parametrize('source, expected', [('receive', 400), ('app', 500)])
async def test_only_a_transport_body_error_keeps_its_status(
        source, expected, mounted, monkeypatch, caplog):
    async def reject(decoder):
        raise MessageError('invalid body')

    async def chunks():
        yield b'abc'

    monkeypatch.setattr(ChunkedDecoder, 'next', reject)

    async def foreign(scope, receive, send):
        if scope['type'] == 'http':
            if source == 'app':
                raise HTTPException(HTTPStatus.BAD_REQUEST)
            await receive()

    if mounted:
        host = BlackBull()
        host.mount('/foreign', ASGIApp(foreign, mounted=True))
    else:
        host = ASGIApp(foreign)
    async with served(host) as server:
        async with HTTP1Client('127.0.0.1', server.server.port) as client:
            reply = await client.request('POST', '/foreign/', body=chunks())
    assert (reply.status, reply.body) == (expected, HTTPStatus(expected).phrase.encode())
    assert reply.headers.get(b'content-type') == b'text/plain; charset=utf-8'
    assert ('POST /foreign/ failed' in caplog.text) == (source == 'app')


async def test_foreign_app_reading_a_stream_over_the_body_limit_answers_413(monkeypatch):
    monkeypatch.setenv('BB_MAX_BODY_SIZE', '4')

    async def read_body(scope, receive, send):
        if scope['type'] == 'http':
            while (await receive()).get('more_body'):
                pass

    async def chunks():
        yield b'abc'
        yield b'def'

    async with served(read_body, asgi=True) as server:
        async with HTTP1Client('127.0.0.1', server.server.port) as client:
            reply = await client.request('POST', '/', body=chunks())

    assert reply.status == 413


@CLIENTS
@pytest.mark.parametrize('path, status, body', [
    ('/body-first', 500, None),
    ('/bogus', 500, None),
    ('/twice', 200, b'once'),
    ('/after-end', 200, b'ok'),
])
async def test_send_misuse_raises_runtime_error_in_the_app(client_type, path, status, body):
    record = []

    reply = await _get(_misbehaving(record), path, client_type, asgi=True)

    assert record == [path]
    assert reply.status == status
    if body is not None:
        assert reply.body == body


@CLIENTS
async def test_returning_mid_response_ends_the_exchange_without_a_hang(client_type):
    async def foreign(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'part', 'more_body': True})

    with pytest.raises(Exception) as caught:
        await _get(foreign, '/', client_type, asgi=True)

    assert not isinstance(caught.value, asyncio.TimeoutError)


async def test_send_after_disconnect_raises_an_oserror_and_closes_quietly(caplog):
    done = asyncio.Event()
    raised = []

    async def foreign(scope, receive, send):
        try:
            while (await receive())['type'] != 'http.disconnect':
                pass
            try:
                await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            except OSError as exc:
                raised.append(exc)
                raise
        finally:
            done.set()

    with caplog.at_level(logging.ERROR, logger='blackbull'):
        async with served(foreign, asgi=True) as server:
            wire = await server.wire()
            await wire.send(b'POST / HTTP/1.1\r\nhost: x\r\ncontent-length: 10\r\n\r\nab')
            await asyncio.sleep(0.05)
            await wire.aclose()
            await asyncio.wait_for(done.wait(), 5)

    assert len(raised) == 1
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@CLIENTS
async def test_a_disconnect_listener_does_not_cut_a_streaming_response(client_type):
    """Response completion must wake the listener even on a persistent connection."""
    heard = asyncio.get_running_loop().create_future()

    async def foreign(scope, receive, send):
        while (await receive()).get('more_body'):
            pass

        async def listen():
            heard.set_result((await receive())['type'])

        listener = asyncio.ensure_future(listen())
        await asyncio.sleep(0)
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        for part in (b'a', b'b'):
            await send({'type': 'http.response.body', 'body': part, 'more_body': True})
            await asyncio.sleep(0.01)
            assert not heard.done()
        await send({'type': 'http.response.body', 'body': b'c'})
        await asyncio.wait_for(listener, 5)

    async with served(foreign, asgi=True) as server:
        async with client_type('127.0.0.1', server.server.port) as client:
            reply = await asyncio.wait_for(client.request('GET', '/'), 5)
            assert reply.body == b'abc'
            assert await asyncio.wait_for(heard, 2) == 'http.disconnect'


# --- events ----------------------------------------------------------------

def _listen(app, names):
    fired = {name: [] for name in names}
    for name in names:
        @app.on(name, blocking=True)
        async def record(event, name=name):
            fired[name].append(event.detail)
    return fired


@CLIENTS
async def test_the_adapter_fires_each_request_event_once(client_type):
    app = ASGIApp(_ok)
    fired = _listen(app, ['request_received', 'before_handler', 'after_handler',
                          'request_completed', 'scope_completed'])

    reply = await _get(app, '/', client_type)

    assert reply.status == 200
    assert {name: len(details) for name, details in fired.items()} == dict.fromkeys(fired, 1)
    assert fired['request_completed'][0]['status'] == 200
    assert fired['scope_completed'][0]['exception'] is None


async def test_a_raising_app_reaches_the_terminal_events():
    app = ASGIApp(_misbehaving([]))
    fired = _listen(app, ['after_handler', 'scope_completed'])

    reply = await _get(app, '/raise')

    assert reply.status == 500
    assert isinstance(fired['after_handler'][0]['exception'], ValueError)
    assert isinstance(fired['scope_completed'][0]['exception'], ValueError)


async def test_a_request_received_interceptor_gates_the_app():
    called = []

    async def foreign(scope, receive, send):
        if scope['type'] == 'lifespan':
            return
        called.append(scope['path'])
        await _ok(scope, receive, send)

    app = ASGIApp(foreign)

    @app.intercept('request_received')
    async def deny(event):
        raise PermissionError('no')

    reply = await _get(app)

    assert reply.status == 500
    assert called == []


def _blackbull_app():
    bb = BlackBull()

    @bb.route(path='/')
    async def index(conn):
        return 'bb'

    @bb.route(path='/ws', scheme=Scheme.websocket)
    async def echo(ws: WebSocket):
        await ws.accept()
        await ws.send_text(await ws.receive_text())

    return bb


@pytest.mark.parametrize('form', ['direct', 'wrapped'])
async def test_around_a_blackbull_app_the_inner_events_fire_once(form):
    bb = _blackbull_app()
    fired = _listen(bb, ['request_received', 'request_completed'])
    if form == 'direct':
        app = bb
    else:
        async def app(scope, receive, send):
            await bb(scope, receive, send)
        app.__wrapped__ = bb

    adapter = ASGIApp(app)
    on_adapter = _listen(adapter, ['request_completed'])

    reply = await _get(adapter)

    assert reply.body == b'bb'
    assert [len(fired[n]) for n in fired] == [1, 1]
    assert len(on_adapter['request_completed']) == 1


# --- WebSocket and lifespan -----------------------------------------------

_UPGRADE = (b'GET /ws HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade\r\n'
            b'Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\n'
            b'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n')


@pytest.mark.parametrize('mode, status', [('close', 403), ('raise', 403),
                                         ('response', 429)])
@pytest.mark.parametrize('tls', [False, True])
async def test_foreign_websocket_can_deny_the_upgrade(mode, status, tls):
    async def foreign(scope, receive, send):
        assert scope['type'] == 'websocket'
        assert 'websocket.http.response' in scope['extensions']
        assert (await receive())['type'] == 'websocket.connect'
        if mode == 'close':
            await send({'type': 'websocket.close'})
        elif mode == 'raise':
            raise ValueError('refused')
        else:
            await send({'type': 'websocket.http.response.start', 'status': 429,
                        'headers': [(b'retry-after', b'10')]})
            await send({'type': 'websocket.http.response.body',
                        'body': b'try ', 'more_body': True})
            await send({'type': 'websocket.http.response.body', 'body': b'later'})

    async with served(ASGIApp(foreign, lifespan=False), tls=tls) as server:
        wire = await server.wire()
        await wire.send(_UPGRADE)
        reply = await wire.response()
        assert reply.status == status
        assert await wire.closed()
    if mode == 'response':
        assert reply.header(b'retry-after') == b'10'
        assert reply.body == b'try later'


@pytest.mark.parametrize('client_type', [WebSocketClient, WebSocketH2Client])
async def test_foreign_websocket_can_accept_and_exchange_messages(client_type, h2_ws):
    async def foreign(scope, receive, send):
        assert scope['type'] == 'websocket'
        assert scope['subprotocols'] == []
        assert (await receive())['type'] == 'websocket.connect'
        await send({'type': 'websocket.accept', 'headers': [(b'x-app', b'ws')]})
        message = await receive()
        await send({'type': 'websocket.send', 'text': message['text']})
        await send({'type': 'websocket.close', 'code': 1000})

    tls = h2_ws if client_type is WebSocketH2Client else None
    async with served(ASGIApp(foreign, lifespan=False), tls=tls is not None) as server:
        async with client_type('127.0.0.1', server.server.port, ssl=tls) as client:
            ws = await asyncio.wait_for(client.connect('/ws'), 5)
            await ws.send_text('hello')
            assert await asyncio.wait_for(ws.receive(), 5) == 'hello'


@pytest.fixture
def h2_ws(monkeypatch):
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
    reset_settings_cache()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.set_alpn_protocols(['h2'])
    yield ctx
    monkeypatch.delenv('BB_H2_ENABLE_WEBSOCKET', raising=False)
    reset_settings_cache()


@pytest.mark.parametrize('incomplete', [False, True])
@pytest.mark.parametrize('tls', [False, True])
async def test_h2_websocket_denial_leaves_the_connection_open(h2_ws, incomplete, tls):
    async def foreign(scope, receive, send):
        if scope['type'] == 'http':
            await _ok(scope, receive, send)
            return
        assert (await receive())['type'] == 'websocket.connect'
        await send({'type': 'websocket.http.response.start', 'status': 429,
                    'headers': [(b'retry-after', b'10')]})
        await send({'type': 'websocket.http.response.body', 'body': b'try later',
                    'more_body': incomplete})

    scheme = b'https' if tls else b'http'
    async with served(ASGIApp(foreign, lifespan=False), tls=tls) as server:
        wire = await h2_connect(server, alpn=['h2'])
        encoder, decoder = Encoder(), Decoder()
        await wire.send(h2_section(encoder.encode([
            (b':method', b'CONNECT'), (b':protocol', b'websocket'),
            (b':scheme', scheme), (b':path', b'/ws'), (b':authority', b'localhost'),
            (b'sec-websocket-version', b'13'),
        ]), end_stream=False))
        result = await h2_terminal(wire, 1, decoder)
        if incomplete:
            assert result == (3, ErrorCodes.INTERNAL_ERROR)
        else:
            fields, body = result
            assert (b':status', b'429') in fields
            assert (b'retry-after', b'10') in fields
            assert body == b'try later'

        await wire.send(h2_section(encoder.encode([
            (b':method', b'GET'), (b':scheme', scheme), (b':path', b'/'),
            (b':authority', b'localhost'),
        ]), sid=3))
        fields, body = await h2_terminal(wire, 3, decoder)
        assert (b':status', b'200') in fields
        assert body == b'ok'


@pytest.mark.parametrize('dual_path', [False, True])
async def test_native_websocket_can_return_an_http_response(dual_path):
    app = BlackBull()

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def denial(ws: WebSocket):
        await ws.reject(Response(b'not allowed', status=HTTPStatus.UNAUTHORIZED))

    async with served(app, asgi=True if dual_path else None) as server:
        wire = await server.wire()
        await wire.send(_UPGRADE)
        reply = await wire.response()
        assert reply.status == 401
        assert reply.body == b'not allowed'


async def test_a_wrapped_blackbull_app_keeps_its_websockets():
    bb = _blackbull_app()
    bb.available_ws_protocols = ['chat']
    async with served(bb, asgi=True) as server:
        async with WebSocketClient('127.0.0.1', server.server.port) as client:
            ws = await client.connect('/ws', subprotocols=[b'chat'])
            assert ws.subprotocol == b'chat'
            await ws.send_text('hi')
            reply = await ws.receive()
            await ws.close()

    assert reply == 'hi'


async def test_the_foreign_lifespan_runs():
    phases = []

    async def foreign(scope, receive, send):
        if scope['type'] == 'lifespan':
            while True:
                message = await receive()
                phases.append(message['type'])
                await send({'type': message['type'] + '.complete'})
                if message['type'] == 'lifespan.shutdown':
                    return
        await _ok(scope, receive, send)

    server = Server(foreign, asgi=True)
    await server.startup()
    await server.shutdown()

    assert phases == ['lifespan.startup', 'lifespan.shutdown']


@CLIENTS
async def test_each_request_sees_its_own_copy_of_the_lifespan_state(client_type):
    seen = []

    async def foreign(scope, receive, send):
        if scope['type'] == 'lifespan':
            while True:
                message = await receive()
                if message['type'] == 'lifespan.startup':
                    scope['state']['pool'] = 'db'
                await send({'type': message['type'] + '.complete'})
                if message['type'] == 'lifespan.shutdown':
                    return
        seen.append(dict(scope['state']))
        scope['state']['written'] = True
        await _ok(scope, receive, send)

    async with served(ASGIApp(foreign)) as server:
        async with client_type('127.0.0.1', server.server.port) as client:
            for _ in range(2):
                await asyncio.wait_for(client.request('GET', '/'), 5)

    assert seen == [{'pool': 'db'}, {'pool': 'db'}]


async def test_lifespan_false_never_runs_the_foreign_lifespan():
    types = []

    async def foreign(scope, receive, send):
        types.append(scope['type'])

    server = Server(ASGIApp(foreign, lifespan=False))
    await server.startup()
    await server.shutdown()

    assert types == []


async def test_an_asgi_host_cannot_drive_the_adapter():
    with pytest.raises(TypeError, match='native'):
        await ASGIApp(_ok)({'type': 'http'}, None, None)


@pytest.mark.parametrize('http2', [False, True])
async def test_the_scope_claims_the_asgi_version_whose_behaviour_it_has(monkeypatch, http2):
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
    reset_settings_cache()
    seen = {}

    async def app(scope, receive, send):
        if scope['type'] == 'lifespan':
            return
        seen[scope['type']] = scope['asgi']
        await receive()
        if scope['type'] == 'websocket':
            return await send({'type': 'websocket.accept'})
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b''})

    async with served(ASGIApp(app)) as server:
        await server.websocket(http2=http2)
        wire = await server.wire()
        await wire.send(b'GET / HTTP/1.1\r\nhost: a\r\n\r\n')
        assert (await wire.response()).status == 200
    reset_settings_cache()
    assert seen == {'http': {'version': '3.0', 'spec_version': '2.4'},
                    'websocket': {'version': '3.0', 'spec_version': '2.2'}}


async def test_a_mounted_app_sees_the_asgi_version_of_the_server_outside():
    seen = []

    async def foreign(scope, receive, send):
        if scope['type'] == 'http':
            seen.append(scope['asgi'])
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': b''})

    host = BlackBull(asgi=True)
    host.mount('/', ASGIApp(foreign, mounted=True))

    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    async def send(event):
        pass

    await host({'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.1'}, 'method': 'GET',
                'path': '/', 'headers': []}, receive, send)
    assert seen == [{'version': '3.0', 'spec_version': '2.1'}]


async def test_a_stream_that_only_sends_is_finalized_once_the_client_left():
    """As frameworks write one for ASGI 2.4: with no ``receive`` beside it."""
    finalized = asyncio.Event()

    async def body():
        try:
            while True:
                yield b'tick'
                await asyncio.sleep(0.02)
        finally:
            finalized.set()

    async def app(scope, receive, send):
        if scope['type'] == 'lifespan':
            return
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        async for chunk in body():
            await send({'type': 'http.response.body', 'body': chunk, 'more_body': True})

    gc.disable()
    try:
        async with served(ASGIApp(app)) as server:
            wire = await server.wire()
            await wire.send(b'GET / HTTP/1.1\r\nhost: a\r\n\r\n')
            await wire.recv_until(b'tick')
            await wire.aclose()
            async with asyncio.timeout(2):
                await finalized.wait()
    finally:
        gc.enable()
