"""Requests on one connection share nothing: behind a proxy each may be another user's."""
import asyncio
import contextlib
import importlib.util
import logging
from contextvars import ContextVar

import pytest
from hpack import Encoder

from blackbull import BlackBull, Response, StreamingResponse
from blackbull.client import HTTP1Client, HTTP2Client, StreamReset
from blackbull.middleware import as_middleware
from blackbull.mqtt import Message, MQTTExtension, TapActor
from blackbull.native import NativeResponse, raw_receive
from blackbull.protocol.frame_types import ErrorCodes
from blackbull.request import ClientDisconnected
from blackbull.testing.mqtt import MQTTTestBroker
from blackbull.utils import Scheme, in_own_context
from tests.harness import read_h2_frame, served

pytestmark = pytest.mark.integration
CLIENTS = pytest.mark.parametrize('client_type', [HTTP1Client, HTTP2Client], ids=['h1', 'h2'])
LOOPS = pytest.mark.parametrize('loop', ['asyncio', pytest.param('uvloop', marks=pytest.mark.skipif(
    importlib.util.find_spec('uvloop') is None, reason='uvloop not installed'))])


def _frame(kind, flags, stream, payload=b''):
    return (len(payload).to_bytes(3, 'big') + bytes((kind, flags))
            + stream.to_bytes(4, 'big') + payload)


_H2_START = b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n' + _frame(4, 0, 0)
END_STREAM, END_HEADERS = 1, 4


def _h2_head(encoder, stream, method, path, ends):
    return _frame(1, END_HEADERS | ends, stream, encoder.encode([
        (':method', method), (':scheme', 'http'), (':path', path), (':authority', 'x')]))


async def _h2_answer(wire, stream):
    """The DATA of one stream's response, once it ends."""
    data = b''
    while True:
        kind, flags, on, payload = await asyncio.wait_for(read_h2_frame(wire.reader), 5)
        if on == stream and kind == 0:
            data += payload
        if on == stream and kind in (0, 1) and flags & END_STREAM:
            return data


async def _bodies(app, client_type, *requests):
    """The response bodies of ``(method, path, body)`` requests on one connection."""
    async with served(app) as server, client_type('127.0.0.1', server.server.port) as client:
        return [(await client.request(method, path, body=body)).body
                for method, path, body in requests]


# -- a task that outlives its request -----------------------------------------

async def _read(conn, how):
    try:
        if how == 'body':
            return await conn.body()
        return b''.join([chunk async for chunk in conn.stream()])
    except ClientDisconnected:
        return 'ended'


@CLIENTS
@pytest.mark.asyncio
@pytest.mark.parametrize('how, body, reads_it, observed', [
    ('body', b'', False, b''), ('body', b'one', False, 'ended'), ('body', b'one', True, b'one'),
    ('stream', b'', False, b''), ('stream', b'one', False, 'ended')])
async def test_an_observer_reads_its_own_request_or_nothing(client_type, how, body, reads_it, observed):
    app = BlackBull()
    second_runs, done = asyncio.Event(), asyncio.Event()
    seen = []

    @app.on('request_completed')
    async def audit(event):
        if event.detail['path'] == '/first':
            await second_runs.wait()
            seen.append(await _read(event.detail['conn'], how))
            done.set()

    @app.route(path='/first', methods=['POST'])
    async def first(conn):
        if reads_it:
            await conn.body()
        return b'first'

    @app.route(path='/second', methods=['POST'])
    async def second(conn):
        second_runs.set()
        await asyncio.wait_for(done.wait(), 2)
        return await conn.body()

    assert await _bodies(app, client_type, ('POST', '/first', body),
                         ('POST', '/second', b'two')) == [b'first', b'two']
    assert seen == [observed]


@CLIENTS
@pytest.mark.asyncio
@pytest.mark.parametrize('streamed', [False, True])
@pytest.mark.parametrize('late', [
    lambda: Response(b'first', status=201),
    lambda: NativeResponse(body=b'first', more_body=True),
], ids=['response', 'chunk'])
async def test_a_task_left_behind_cannot_answer_the_next_request(client_type, late, streamed):
    app = BlackBull()
    second_runs, done = asyncio.Event(), asyncio.Event()
    left, outcome = [], []

    @app.route(path='/first')
    async def first(conn, receive, send):
        async def work():
            await second_runs.wait()
            try:
                for _ in range(100):
                    await send(late())
                outcome.append('sent')
            except ClientDisconnected:
                outcome.append('refused')
            finally:
                done.set()

        left.append(asyncio.create_task(work()))
        await asyncio.wait(left, timeout=0)
        await send(Response(b'gave up', status=504))

    @app.route(path='/second')
    async def second(conn):
        async def parts():
            yield b'sec'
            second_runs.set()
            await asyncio.wait_for(done.wait(), 2)
            yield b'ond'
        if streamed:
            return StreamingResponse(parts())
        return b''.join([part async for part in parts()])

    assert await _bodies(app, client_type, ('GET', '/first', b''),
                         ('GET', '/second', b'')) == [b'gave up', b'second']
    assert outcome == ['refused']


@CLIENTS
@pytest.mark.asyncio
async def test_a_task_left_sending_in_a_loop_stops(client_type):
    app = BlackBull()
    left, sent = [], []

    @app.route(path='/')
    async def first(conn, receive, send):
        async def work():
            await asyncio.sleep(0)
            while len(sent) < 1000:
                await send(NativeResponse(body=b'x', more_body=True))
                sent.append(1)

        left.append(asyncio.create_task(work()))
        await send(Response(b'gave up'))

    assert await _bodies(app, client_type, ('GET', '/', b'')) == [b'gave up']
    with pytest.raises(ClientDisconnected):
        await asyncio.wait_for(left[0], 2)
    assert not sent


@pytest.mark.asyncio
async def test_a_task_left_behind_keeps_the_next_request_watched():
    """It stops watching for its own client's departure, not the next one's."""
    app = BlackBull()
    second_runs, stopped, left = asyncio.Event(), asyncio.Event(), []

    @app.route(path='/first')
    async def first(conn, receive, send):
        async def parts():
            await second_runs.wait()
            return
            yield

        left.append(asyncio.create_task(StreamingResponse(parts())(conn, receive, send)))
        await asyncio.wait(left, timeout=0)
        await send(Response(b'gave up'))

    @app.route(path='/second')
    async def second(conn):
        async def parts():
            try:
                yield b'started'
                second_runs.set()
                await asyncio.Event().wait()
            finally:
                stopped.set()
        return StreamingResponse(parts())

    async with served(app, tls=True) as server:
        wire = await server.wire()
        await wire.send(b'GET /first HTTP/1.1\r\nhost: x\r\n\r\n')
        assert (await wire.response()).body == b'gave up'
        await wire.send(b'GET /second HTTP/1.1\r\nhost: x\r\n\r\n')
        await wire.recv_until(b'started')
        await asyncio.wait(left, timeout=2)
        await wire.aclose()
        await asyncio.wait_for(stopped.wait(), 2)


@pytest.mark.asyncio
@pytest.mark.parametrize('reads_it, got', [(True, None), (False, 'ended')])
@pytest.mark.parametrize('client_type, body_of', [
    (HTTP1Client, lambda receive, send: raw_receive(receive)),
    (HTTP2Client, lambda receive, send: raw_receive(receive)),
    (HTTP1Client, lambda receive, send: send.request_body)], ids=['h1', 'h2', 'h1-sender'])
async def test_a_read_prepared_in_a_request_takes_nothing_from_the_next(
        client_type, body_of, reads_it, got):
    app = BlackBull()
    second_runs, left = asyncio.Event(), []

    async def read(chunk):
        await second_runs.wait()
        try:
            return await chunk
        except ClientDisconnected:
            return 'ended'

    @app.use
    @as_middleware
    async def keeps(conn, receive, send, call_next):
        if conn.path == '/first':
            left.append(asyncio.create_task(read(body_of(receive, send).next_chunk())))
        await call_next(conn, receive, send)

    @app.route(path='/first', methods=['POST'])
    async def first(conn):
        return await conn.body() if reads_it else b''

    @app.route(path='/second', methods=['POST'])
    async def second(conn):
        second_runs.set()
        await asyncio.wait(left, timeout=2)
        return await conn.body()

    assert (await _bodies(app, client_type, ('POST', '/first', b'one'),
                          ('POST', '/second', b'two')))[1] == b'two'
    assert await asyncio.wait_for(left[0], 1) == got


# A POST with 5 of the 10 octets it declares; the rest follows the answer.
@pytest.mark.asyncio
@pytest.mark.parametrize('protocol', ['h1', 'h2'])
async def test_an_upload_left_being_read_ends_with_its_request(protocol):
    app = BlackBull()
    left = []

    @app.route(path='/upload', methods=['POST'])
    async def upload(conn):
        left.append(asyncio.create_task(_read(conn, 'body')))
        await asyncio.wait(left, timeout=0.05)
        return Response(b'gave up', status=504)

    @app.route(path='/next', methods=['POST'])
    async def following(conn):
        return await conn.body()

    async with served(app) as server:
        wire = await server.wire()
        if protocol == 'h1':
            await wire.send(b'POST /upload HTTP/1.1\r\nhost: x\r\ncontent-length: 10\r\n\r\n12345')
            assert (await wire.response()).status == 504
            await wire.send(b'67890POST /next HTTP/1.1\r\nhost: x\r\ncontent-length: 3\r\n\r\ntwo')
            assert (await wire.response()).body == b'two'
        else:
            encoder = Encoder()
            await wire.send(_H2_START + _h2_head(encoder, 1, 'POST', '/upload', 0)
                            + _frame(0, 0, 1, b'12345'))
            assert await _h2_answer(wire, 1) == b'gave up'
            await wire.send(_frame(0, END_STREAM, 1, b'67890')
                            + _h2_head(encoder, 3, 'POST', '/next', 0)
                            + _frame(0, END_STREAM, 3, b'two'))
            assert await _h2_answer(wire, 3) == b'two'
        assert await asyncio.wait_for(left[0], 1) == 'ended'


# -- values an application writes on a request --------------------------------

def _marking(mark):
    """An app whose ``/mark`` runs *mark(conn)* and whose ``/`` reports what it finds."""
    app = BlackBull()

    @app.route(path='/mark')
    async def marked(conn):
        mark(conn)
        return b''

    @app.route(path='/')
    async def report(conn):
        return repr((conn.extensions, conn.as_scope()['extensions'])).encode()

    return app


@pytest.mark.asyncio
@pytest.mark.parametrize('same_connection', [False, True])
@pytest.mark.parametrize('tls', [False, True])
@pytest.mark.parametrize('mark', [
    lambda conn: conn.extensions.update({'myapp.user': 'alice'}),
    lambda conn: conn.extensions['http.response.trailers'].update(user='alice'),
    lambda conn: conn.extensions.clear(),
    lambda conn: conn.as_scope()['extensions'].update({'myapp.user': 'alice'}),
], ids=['add', 'inner', 'clear', 'scope'])
async def test_a_change_to_extensions_stays_in_its_request(mark, tls, same_connection):
    fresh = {} if tls else {'http.response.pathsend': {}}
    fresh['http.response.trailers'] = {}
    async with served(_marking(mark), tls=tls) as server:
        reports = []
        wire = await server.wire()
        for path in ('/', '/mark', '/'):
            await wire.send(f'GET {path} HTTP/1.1\r\nhost: x\r\n\r\n'.encode())
            reports.append((await wire.response()).body)
            if not same_connection:
                wire = await server.wire()
    assert reports[2] == repr((fresh, fresh)).encode()


@CLIENTS
@pytest.mark.asyncio
async def test_a_user_set_by_a_middleware_is_not_the_next_visitor(client_type):
    app = BlackBull()

    @app.use
    @as_middleware
    async def login(conn, receive, send, call_next):
        if conn.query_string == b'token=alice':
            conn.extensions['myapp.user'] = 'alice'
        await call_next(conn, receive, send)

    @app.route(path='/')
    async def whoami(conn):
        return conn.extensions.get('myapp.user', 'anonymous')

    assert await _bodies(app, client_type, ('GET', '/', b''), ('GET', '/?token=alice', b''),
                         ('GET', '/', b'')) == [b'anonymous', b'alice', b'anonymous']


@CLIENTS
@pytest.mark.asyncio
async def test_a_change_to_the_asgi_scope_stays_in_its_request(client_type):
    app = BlackBull()
    seen = []

    with pytest.warns(DeprecationWarning, match='BBD012'):
        @as_middleware
        async def writes(scope, receive, send, call_next):
            seen.append(dict(scope['asgi']))
            scope['asgi']['user'] = 'alice'
            await call_next(scope, receive, send)
    app.use(writes)

    @app.route(path='/')
    async def page():
        return b''

    await _bodies(app, client_type, *[('GET', '/', b'')] * 2)
    assert seen[0] == seen[1] and 'user' not in seen[1]


@pytest.mark.asyncio
async def test_a_websocket_change_to_extensions_stays_in_its_connection():
    app = _marking(lambda conn: None)

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws(conn, receive, send):
        conn.extensions['myapp.user'] = 'alice'
        await receive()
        await send({'type': 'websocket.close'})

    async with served(app) as server:
        reports = []
        for request in (b'GET / HTTP/1.1\r\nhost: x\r\n\r\n', _WS_UPGRADE,
                        b'GET / HTTP/1.1\r\nhost: x\r\n\r\n'):
            wire = await server.wire()
            await wire.send(request)
            reports.append((await wire.response()).body)
    assert b'alice' not in reports[2]


@pytest.mark.asyncio
async def test_a_pushed_request_does_not_change_the_default_priority():
    app = BlackBull()
    urgencies, pushed = [], asyncio.Event()

    @app.route(path='/')
    async def page(conn, receive, send):
        urgencies.append(conn.extensions['http.response.priority']['urgency'])
        if not pushed.is_set():
            await send(NativeResponse(push='/style.css', header=[]))
            await pushed.wait()
        await send(Response(b''))

    @app.route(path='/style.css')
    async def style(conn):
        conn.extensions['http.response.priority']['urgency'] = 0
        pushed.set()
        return b''

    async with served(app) as server:
        wire, encoder = await server.wire(), Encoder()
        for stream in (1, 3):
            await wire.send((_H2_START if stream == 1 else b'')
                            + _h2_head(encoder, stream, 'GET', '/', END_STREAM))
            await _h2_answer(wire, stream)
    assert urgencies == [3, 3]


# -- context variables --------------------------------------------------------

user: ContextVar[str] = ContextVar('user', default='anonymous')
accepted: ContextVar[str] = ContextVar('accepted', default='')
_WS_UPGRADE = (b'GET /ws HTTP/1.1\r\nhost: x\r\nupgrade: websocket\r\nconnection: upgrade\r\n'
               b'sec-websocket-version: 13\r\nsec-websocket-key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n')


def _run(loop, main):
    if loop == 'uvloop':
        import uvloop
        return uvloop.run(main())
    return asyncio.run(main())


@LOOPS
@pytest.mark.parametrize('waits', [False, True])
def test_a_context_variable_ends_with_its_request(loop, waits):
    app = BlackBull()

    @app.intercept('connection_accepted')
    async def on_accept(event):
        accepted.set('yes')

    @app.use
    @as_middleware
    async def login(conn, receive, send, call_next):
        if conn.query_string:
            user.set(conn.query_string.decode())
        await call_next(conn, receive, send)

    @app.route(path='/')
    async def whoami():
        if waits:
            await asyncio.sleep(0.001)
        in_a_task = await asyncio.create_task(asyncio.to_thread(user.get))
        return f'{user.get()} {in_a_task} {accepted.get()}'

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})
        await send({'type': 'websocket.send', 'text': user.get()})

    async def main():
        async with served(app) as server:
            wire = await server.wire()
            pages = []
            for target in (b'/?alice', b'/', b'/?bob', b'/'):
                await wire.send(b'GET ' + target + b' HTTP/1.1\r\nhost: x\r\n\r\n')
                pages.append((await wire.response()).body)
            await wire.send(_WS_UPGRADE)
            await wire.recv_until()
            return pages, await wire.recv_exactly(11)

    assert _run(loop, main) == ([b'alice alice yes', b'anonymous anonymous yes',
                                 b'bob bob yes', b'anonymous anonymous yes'],
                                b'\x81\x09anonymous')


@CLIENTS
@pytest.mark.asyncio
async def test_an_exception_a_handler_dealt_with_is_not_the_context_of_the_next(client_type):
    app = BlackBull()

    @app.route(path='/')
    async def page():
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(0.001):
                await asyncio.sleep(1)
        try:
            raise ValueError
        except ValueError as exc:
            return repr(exc.__context__)

    assert await _bodies(app, client_type, ('GET', '/', b'')) == [b'None']


@CLIENTS
@pytest.mark.asyncio
async def test_the_access_log_line_is_written_in_the_requests_context(client_type):
    app = BlackBull()
    users = []

    @app.route(path='/')
    async def login(conn):
        user.set(conn.query_string.decode() or user.get())
        return b''

    class Record(logging.Handler):
        def emit(self, record):
            users.append(user.get())

    log, handler = logging.getLogger('blackbull.access'), Record()
    level = log.level
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        await _bodies(app, client_type, ('GET', '/?alice', b''), ('GET', '/', b''))
    finally:
        log.removeHandler(handler)
        log.setLevel(level)
    assert users == ['alice', 'anonymous']


@pytest.mark.asyncio
@CLIENTS
@pytest.mark.parametrize('failing_interceptor', [False, True])
async def test_a_request_that_times_out_is_cancelled_in_its_context(
        monkeypatch, client_type, failing_interceptor):
    from blackbull.env import reset_settings_cache
    monkeypatch.setenv('BB_REQUEST_TIMEOUT', '0.05')
    reset_settings_cache()
    app = BlackBull()
    users = []
    errors = []

    if failing_interceptor:
        @app.intercept('error')
        async def fail(event):
            errors.append(event.detail['exception'])
            raise RuntimeError('failed to report cancellation')

    @app.route(path='/')
    async def slow():
        user.set('alice')
        try:
            await asyncio.sleep(5)
        finally:
            await asyncio.sleep(0)
            users.append(user.get())

    async with served(app) as server, client_type('127.0.0.1', server.server.port) as client:
        if client_type is HTTP1Client:
            assert (await client.request('GET', '/')).status == 408
        else:
            with pytest.raises(StreamReset) as reset:
                await client.request('GET', '/')
            assert reset.value.error_code == ErrorCodes.CANCEL
    assert users == ['alice']
    if failing_interceptor:
        [error] = errors
        assert isinstance(error, asyncio.CancelledError)


def test_a_request_the_loop_drops_is_cleaned_up_in_its_context():
    users = []

    async def handler():
        token = user.set('alice')
        try:
            await asyncio.sleep(0)
        finally:
            user.reset(token)       # refuses a token of another context
            users.append(user.get())

    request = in_own_context(handler())
    request.send(None)
    request.close()
    assert users == ['anonymous']


@pytest.mark.asyncio
@pytest.mark.parametrize('through', ['actor', 'test broker'])
async def test_a_context_variable_ends_with_its_mqtt_message(through):
    seen, done = [], asyncio.Event()

    async def on_message(message):
        seen.append(user.get())
        user.set(message.payload.decode())
        if len(seen) == 2:
            done.set()

    if through == 'actor':
        tap = TapActor([('#', on_message)])
        running = asyncio.create_task(tap.run())
        for name in (b'alice', b'bob'):
            tap.offer(Message(topic='a', payload=name))
        await asyncio.wait_for(done.wait(), 2)
        running.cancel()
        await asyncio.wait([running])
    else:
        app = BlackBull()
        app.add_extension(MQTTExtension(port=1883)).on_message(topic='#')(on_message)
        async with MQTTTestBroker(app) as broker:
            for name in (b'alice', b'bob'):
                await broker.publish(topic='a', payload=name)
    assert seen == ['anonymous', 'anonymous']
