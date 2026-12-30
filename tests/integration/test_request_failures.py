"""However a request fails, its client gets an answer or an end, and the failure is reported once."""
import asyncio
import contextlib
import logging
import socket
import struct
import traceback

import httpx
import pytest

from blackbull import ASGIApp, BlackBull, HTTPException, JSONResponse, Response, StreamingResponse
from blackbull.asgi_app import SendAfterDisconnect
from blackbull.client import HTTP2Client
from blackbull.env import reset_settings_cache
from blackbull.grpc import GrpcServiceRegistry, encode_message
from blackbull.native import NativeResponse
from blackbull.request import ClientDisconnected
from blackbull.server import Server
from blackbull.server.listener import Listener, Tcp
from blackbull.server.warmup import run_warmup
from blackbull.utils import Scheme
from tests.harness import WebSocketWire, Wire, served
from tests.integration.test_connection_close import LOOPS
from tests.integration.test_h2_send_order import INTERNAL_ERROR, WINDOW, Client

pytestmark = pytest.mark.integration
HTTP2 = pytest.mark.parametrize('http2', [False, True], ids=['http1', 'http2'])


class Own(BaseException):
    """An exception outside ``Exception``."""


async def _cancelled():
    """A task of the application's own was cancelled; the request was not."""
    task = asyncio.create_task(asyncio.sleep(60))
    task.cancel()
    await task


async def _fail(kind):
    if kind is asyncio.CancelledError:
        await _cancelled()
    raise kind() if kind is ClientDisconnected else kind('boom')


# Types the server also uses for its own client: here they come from elsewhere.
RAISED = pytest.mark.parametrize('raised', [
    RuntimeError, asyncio.CancelledError, Own, SystemExit,
    ConnectionResetError, ClientDisconnected, SendAfterDisconnect,
], ids=lambda kind: kind.__name__)


@pytest.fixture
def reports(caplog):
    """The ERROR records, each with its traceback."""
    caplog.set_level(logging.INFO)
    def read():
        return [record.getMessage() + ''.join(traceback.format_exception(*record.exc_info))
                if record.exc_info else record.getMessage()
                for record in caplog.records if record.levelno >= logging.ERROR]
    return read


def _app():
    app, events = BlackBull(), []
    for name in ('request_completed', 'request_disconnected', 'error'):
        @app.on(name, blocking=True)
        async def record(event, name=name):
            if event.detail['conn'].path != '/ok':
                events.append((name, event.detail))

    @app.route(path='/ok')
    async def ok():
        return b'ok'

    return app, events


async def _ask(server, http2, path='/'):
    """What the client got for *path*: its status, its body and whether it ended,
    then the same of ``/ok``, sent behind it on the same connection."""
    if http2:
        client = Client(await server.wire(alpn=['h2']))
        await client.start(path, '/ok')
        await client.read(lambda: 1 in client.ends and 3 in client.ends)
        return [(int(client.heads.get(stream, {}).get(':status', 0)),
                 bytes(client.body.get(stream, b'')), client.ends[stream] == 'end')
                for stream in (1, 3)]
    wire = await server.wire()
    await wire.send(b'GET %s HTTP/1.1\r\nhost: a\r\n\r\nGET /ok HTTP/1.1\r\nhost: a\r\n'
                    b'connection: close\r\n\r\n' % path.encode())
    sent, got = await wire.recv_all(), []
    for _ in range(2):
        rest = asyncio.StreamReader()
        rest.feed_data(sent)
        rest.feed_eof()
        try:
            answer = await Wire(rest, wire.writer).response()
            got.append((answer.status, answer.body, True))
            sent = await rest.read()
        except asyncio.IncompleteReadError:
            head, _, body = sent.partition(b'\r\n\r\n')
            got.append((int(head[9:12] or 0), body, False))
            sent = b''
    return got


OK = (200, b'ok', True)
NOTHING = (0, b'', False)


def _reset(wire):
    wire.writer.get_extra_info('socket').setsockopt(
        socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
    wire.writer.transport.abort()


def _behind_a_cut(http2):
    """HTTP/1.1 can only end the connection."""
    return OK if http2 else NOTHING


# -- an exception -------------------------------------------------------------

@LOOPS
@HTTP2
@RAISED
@pytest.mark.parametrize('place', ['handler', 'route middleware', 'global middleware',
                                   'request_received', 'before_handler', 'error handler'])
def test_a_failure_before_the_response_is_answered_500(run, http2, raised, place, reports):
    app, events = _app()

    async def middleware(conn, receive, send, call_next):
        if conn.path != '/ok':
            await _fail(raised)
        await call_next(conn, receive, send)

    async def handler():
        if place in ('handler', 'error handler'):
            await _fail(raised if place == 'handler' else KeyError)
        return b'not failed'

    app.route(path='/', middlewares=[middleware] if place == 'route middleware' else [])(handler)
    if place == 'global middleware':
        app.use(middleware)
    elif place == 'error handler':
        @app.on_error(500)
        async def answer(conn, receive, send):
            await _fail(raised)
    elif place in ('request_received', 'before_handler'):
        @app.intercept(place)
        async def hook(event):
            if event.detail['conn'].path != '/ok':
                await _fail(raised)

    async def main():
        async with served(app) as server:
            (status, _, ended), after = await _ask(server, http2)
            assert (status, ended, after) == (500, True, OK)

    run(main())
    failures = ['KeyError', raised.__name__] if place == 'error handler' else [raised.__name__]
    assert len(reports()) == len(failures)
    for report, name in zip(reports(), failures):
        assert name in report and 'Traceback' in report
    assert [type(d['exception']).__name__ for name, d in events if name == 'error'] == failures
    assert [(name, d['status']) for name, d in events if name != 'error'] == [('request_completed', 500)]


@LOOPS
@HTTP2
@RAISED
@pytest.mark.parametrize('place', ['handler', 'generator', 'global middleware'])
def test_a_failure_in_the_middle_of_the_response_cuts_it(run, http2, raised, place, reports):
    app, events = _app()

    async def begin_and_fail(send):
        await send(NativeResponse(status=200, header=[], body=b'part', more_body=True))
        await _fail(raised)

    @app.route(path='/')
    async def handler(conn, receive, send):
        if place == 'generator':
            async def parts():
                yield b'part'
                await _fail(raised)
            await send(StreamingResponse(parts()))
        else:
            await begin_and_fail(send)

    if place == 'global middleware':
        @app.use
        async def middleware(conn, receive, send, call_next):
            if conn.path == '/ok':
                await call_next(conn, receive, send)
            else:
                await begin_and_fail(send)

    async def main():
        async with served(app) as server:
            (status, body, ended), after = await _ask(server, http2)
            assert (status, b'part' in body, ended) == (200, True, False)
            assert after == _behind_a_cut(http2)

    run(main())
    [report] = reports()
    assert raised.__name__ in report and 'Traceback' in report
    assert [type(d['exception']).__name__ for name, d in events if name == 'error'] == [raised.__name__]


@HTTP2
@pytest.mark.parametrize('place', ['handler', 'global middleware'])
def test_a_client_error_raised_too_late_to_be_answered_is_one_failure(http2, place, reports):
    app, events = _app()

    async def begin_and_fail(send):
        await send(NativeResponse(status=200, header=[], body=b'part', more_body=True))
        raise HTTPException(404)

    @app.route(path='/')
    async def handler(conn, receive, send):
        await begin_and_fail(send)

    if place == 'global middleware':
        @app.use
        async def middleware(conn, receive, send, call_next):
            await (call_next(conn, receive, send) if conn.path == '/ok' else begin_and_fail(send))

    async def main():
        async with served(app) as server:
            (status, _, ended), after = await _ask(server, http2)
            assert (status, ended, after) == (200, False, _behind_a_cut(http2))

    asyncio.run(main())
    [report] = reports()
    assert '404' in report
    assert [name for name, _ in events] == ['error', 'request_completed']


@LOOPS
@HTTP2
@RAISED
@pytest.mark.parametrize('place', ['handler', 'global middleware'])
def test_a_failure_after_the_response_is_only_reported(run, http2, raised, place, reports):
    app, events = _app()

    @app.route(path='/')
    async def handler(conn, receive, send):
        await send(Response(b'done'))
        if place == 'handler':
            await _fail(raised)

    if place == 'global middleware':
        @app.use
        async def middleware(conn, receive, send, call_next):
            await call_next(conn, receive, send)
            if conn.path != '/ok':
                await _fail(raised)

    async def main():
        async with served(app) as server:
            assert await _ask(server, http2) == [(200, b'done', True), OK]

    run(main())
    [report] = reports()
    assert raised.__name__ in report
    assert [(name, d.get('status')) for name, d in events] == [
        *([('error', None)]), ('request_completed', 200)]


@HTTP2
def test_the_application_can_answer_for_a_middleware(http2):
    app, _ = _app()

    @app.use
    async def middleware(conn, receive, send, call_next):
        raise RuntimeError('boom')

    @app.on_error(500)
    async def answer(conn, receive, send):
        await send(JSONResponse({'failed': str(conn.state['error_exception'])}, status=503))

    async def main():
        async with served(app) as server:
            (status, body, ended), _ = await _ask(server, http2)
            assert (status, body, ended) == (503, b'{"failed": "boom"}', True)

    asyncio.run(main())


@HTTP2
@pytest.mark.parametrize('error,status', [
    (lambda: HTTPException(401, 'no'), 401), (lambda: HTTPException(401), 401),
    (lambda: HTTPException(404, 'no'), 404), (lambda: HTTPException(503), 503),
])
@pytest.mark.parametrize('place', ['handler', 'request_received', 'global middleware'])
def test_an_http_exception_is_its_status(http2, error, status, place, reports):
    app, events = _app()

    @app.route(path='/')
    async def handler():
        raise error()

    if place == 'request_received':
        @app.intercept('request_received')
        async def hook(event):
            if event.detail['conn'].path != '/ok':
                raise error()
    elif place == 'global middleware':
        @app.use
        async def middleware(conn, receive, send, call_next):
            if conn.path != '/ok':
                raise error()
            await call_next(conn, receive, send)

    async def main():
        async with served(app) as server:
            (got, _, ended), after = await _ask(server, http2)
            assert (got, ended, after) == (status, True, OK)

    asyncio.run(main())
    failed = int(status >= 500)
    assert len(reports()) == failed
    assert [name for name, _ in events] == ['error'] * failed + ['request_completed']


def test_an_http_exception_of_an_unknown_status_is_refused_when_made():
    with pytest.raises(ValueError):
        HTTPException(299)      # ty: ignore


# -- an answer that is missing or ends early ----------------------------------

def _start(**fields):
    return NativeResponse(status=200, header=[], **fields)


@LOOPS
@HTTP2
@pytest.mark.parametrize('sent,status', [
    ([], 500),
    ([_start()], 500),
    ([NativeResponse(status=103, header=[])], 500),
    ([NativeResponse(body=b'no head')], 500),
    ([_start(body=b'part', more_body=True)], 200),
    ([_start(expects_trailers=True), NativeResponse(body=b'part')], 200),
    ([_start(body=b'part', more_body=True), NativeResponse(status=103, header=[])], 200),
], ids=['nothing', 'a head', 'an interim head', 'no head', 'part of the body', 'no trailers',
        'an interim head in the body'])
def test_a_response_the_handler_leaves_unfinished_ends(run, http2, sent, status, reports):
    app, events = _app()

    @app.route(path='/')
    async def handler(conn, receive, send):
        for event in sent:
            await send(event)

    async def main():
        async with served(app) as server:
            (got, body, ended), after = await _ask(server, http2)
            assert (got, ended) == (status, status == 500)
            assert b'no head' not in body
            assert after == (OK if status == 500 else _behind_a_cut(http2))

    run(main())
    assert len(reports()) == 1
    assert [name for name, _ in events if name == 'error'] == ['error']


@HTTP2
@pytest.mark.parametrize('then', ['fails', 'returns', 'sends again'])
def test_a_response_the_application_cut_itself_is_its_failure(http2, then, reports):
    app, events = _app()

    @app.route(path='/')
    async def handler(conn, receive, send):
        await send(_start(body=b'part', more_body=True))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(send(NativeResponse(body=bytes(20_000_000), more_body=True)), 0.05)
        if then == 'fails':
            raise ConnectionRefusedError('the upstream refused')
        if then == 'sends again':
            await send(NativeResponse(body=b'more', more_body=True))

    async def main():
        async with served(app) as server:
            wire = await server.lazy_wire(rcvbuf=65_536)
            if http2:
                client = Client(wire)
                await client.start('/')
                assert await client.finish(1) != 'end'
            else:
                await wire.send(b'GET / HTTP/1.1\r\nhost: a\r\n\r\n')
                await asyncio.sleep(0.3)
                assert not (await wire.recv_all()).endswith(b'0\r\n\r\n')

    asyncio.run(main())
    [report] = reports()
    assert ('ConnectionRefusedError' in report) == (then == 'fails')
    assert [name for name, _ in events] == ['error', 'request_completed']


@HTTP2
@pytest.mark.parametrize('status', [404, 500])
@pytest.mark.parametrize('then', ['sends again', 'returns'])
def test_an_error_handler_that_cuts_its_answer_has_failed(http2, status, then, reports):
    app, events = _app()

    @app.route(path='/')
    async def handler():
        raise HTTPException(status)

    @app.on_error(status)
    async def answer(conn, receive, send):
        await send(NativeResponse(status=status, header=[], body=b'part', more_body=True))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(send(NativeResponse(body=bytes(20_000_000), more_body=True)), 0.05)
        if then == 'sends again':
            await send(NativeResponse(body=b'more', more_body=True))
            raise RuntimeError('boom')

    async def main():
        async with served(app) as server:
            wire = await server.lazy_wire(rcvbuf=65_536)
            if http2:
                client = Client(wire)
                await client.start('/')
                assert await client.finish(1) != 'end'
            else:
                await wire.send(b'GET / HTTP/1.1\r\nhost: a\r\n\r\n')
                await asyncio.sleep(0.3)
                assert not (await wire.recv_all()).endswith(b'0\r\n\r\n')

    asyncio.run(main())
    # Of a 500 the first failure is known already; an answer left open adds nothing to it.
    failures = (status == 500) + (then == 'sends again' or status == 404)
    assert len(reports()) == failures
    assert [name for name, _ in events] == ['error'] * failures + ['request_completed']


@HTTP2
def test_a_second_answer_is_a_failure_of_the_handler(http2, reports):
    app, events = _app()

    @app.route(path='/')
    async def handler(conn, receive, send):
        await send(_start(body=b'a', more_body=True))
        await send(NativeResponse(status=201, header=[], body=b'b'))

    async def main():
        async with served(app) as server:
            (status, _, ended), after = await _ask(server, http2)
            assert (status, ended, after) == (200, False, _behind_a_cut(http2))

    asyncio.run(main())
    assert len(reports()) == 1
    assert [name for name, _ in events] == ['error', 'request_completed']


@HTTP2
@pytest.mark.parametrize('path,expected', [('/', 404), ('/', 500), ('/missing', 404)])
def test_an_error_handler_that_answers_nothing_gets_the_default(http2, path, expected, reports):
    app, events = _app()

    @app.route(path='/')
    async def handler():
        raise HTTPException(expected)

    @app.on_error(expected)
    async def only_logs(conn, receive, send):
        pass

    async def main():
        async with served(app) as server:
            (status, _, ended), after = await _ask(server, http2, path)
            assert (status, ended, after) == (expected, True, OK)

    asyncio.run(main())
    failures = expected == 500
    assert len(reports()) == failures
    assert [name for name, _ in events] == ['error'] * failures + ['request_completed']


@HTTP2
@pytest.mark.parametrize('path,first', [('/', 401), ('/', 503), ('/missing', 404)])
@pytest.mark.parametrize('then,expected', [(ConnectionRefusedError(), 500),
                                           (HTTPException(403), 403)])
def test_a_failing_error_handler_is_answered_for_its_own_error(
        http2, path, first, then, expected, reports):
    app, events = _app()

    @app.route(path='/')
    async def handler():
        raise HTTPException(first)

    @app.on_error(first)
    async def failing(conn, receive, send):
        raise then

    async def main():
        async with served(app) as server:
            (status, _, ended), after = await _ask(server, http2, path)
            assert (status, ended, after) == (expected, True, OK)

    asyncio.run(main())
    failures = (first == 503) + (expected == 500)
    assert len(reports()) == failures
    assert [name for name, _ in events] == ['error'] * failures + ['request_completed']
    assert events[-1][1]['status'] == expected


@HTTP2
def test_trailers_beside_their_head_are_sent(http2):
    app, _ = _app()

    @app.route(path='/')
    async def handler(conn, receive, send):
        await send(_start(body=b'hi', trailers=[(b'x-end', b'1')]))

    async def main():
        async with served(app) as server:
            if http2:
                client = Client(await server.wire(alpn=['h2']))
                await client.start('/')
                assert await client.finish(1) == 'end'
                assert client.trailers[1] == {'x-end': '1'}
            else:
                wire = await server.wire()
                await wire.send(b'GET / HTTP/1.1\r\nhost: a\r\nte: trailers\r\n\r\n')
                assert (await wire.response()).trailers == [(b'x-end', b'1')]

    asyncio.run(main())


@HTTP2
@pytest.mark.parametrize('kind', ['Response', 'JSONResponse'])
def test_a_global_middleware_can_answer_with_a_response(http2, kind):
    app, _ = _app()

    @app.use
    async def limit(conn, receive, send, call_next):
        if conn.path == '/ok':
            return await call_next(conn, receive, send)
        await send(Response(b'"slow"', status=429) if kind == 'Response'
                   else JSONResponse('slow', status=429))

    async def main():
        async with served(app) as server:
            assert await _ask(server, http2) == [(429, b'"slow"', True), OK]

    asyncio.run(main())


# -- what is recorded ---------------------------------------------------------

@HTTP2
@pytest.mark.parametrize('then', ['fail', 'a second answer'])
@pytest.mark.parametrize('ended', [False, True])
def test_the_record_is_of_what_was_sent(http2, then, ended, caplog):
    caplog.set_level(logging.INFO)
    app, events = _app()

    @app.route(path='/')
    async def handler(conn, receive, send):
        await send(_start(body=b'part', more_body=not ended))
        if then == 'fail':
            raise RuntimeError('boom')
        await send(NativeResponse(status=201, header=[], body=b'a second one'))

    async def main():
        async with served(app) as server:
            await _ask(server, http2)

    asyncio.run(main())
    [line] = [r.getMessage() for r in caplog.records
              if r.name == 'blackbull.access' and '/ok' not in r.getMessage()]
    assert '" 200 4 ' in line
    [detail] = [d for name, d in events if name == 'request_completed']
    assert (detail['status'], detail['response_bytes']) == (200, 4)


@HTTP2
def test_a_failing_log_filter_stays_with_its_request(http2, reports):
    class Broken(logging.Filter):
        def filter(self, record):
            if '"GET / ' in record.getMessage():
                raise RuntimeError('boom')
            return True

    app, _ = _app()

    @app.route(path='/')
    async def handler():
        return b'fine'

    @app.route(path='/slow')
    async def slow():
        await asyncio.sleep(0.3)
        return b'slow'

    log, broken = logging.getLogger('blackbull.access'), Broken()
    log.addFilter(broken)

    async def main():
        async with served(app) as server:
            if http2:
                client = Client(await server.wire(alpn=['h2']))
                await client.start('/slow', '/')
                assert [await client.finish(s) for s in (3, 1)] == ['end', 'end']
                assert client.body == {1: b'slow', 3: b'fine'}
            else:
                assert await _ask(server, http2) == [(200, b'fine', True), OK]

    try:
        asyncio.run(main())
    finally:
        log.removeFilter(broken)
    [report] = reports()
    assert 'boom' in report


# -- the client, not the application ------------------------------------------

@HTTP2
@pytest.mark.parametrize('when', ['idle', 'before the answer', 'in the answer'])
@pytest.mark.parametrize('how', ['reset', 'close', 'RST_STREAM'])
def test_a_client_that_leaves_is_no_failure(http2, when, how, reports):
    if how == 'RST_STREAM' and (not http2 or when == 'idle'):
        pytest.skip('a stream of HTTP/2')
    app, events = _app()
    started = asyncio.Event()

    @app.route(path='/')
    async def handler(conn, receive, send):
        if when == 'in the answer':
            await send(_start(body=b'part', more_body=True))
        started.set()
        await asyncio.sleep(0.05)
        if when == 'before the answer':
            await send(_start(body=b'part', more_body=True))
        while True:
            await asyncio.sleep(0.02)
            await send(NativeResponse(body=b'x', more_body=True))

    async def main():
        async with served(app) as server:
            wire = await server.wire(alpn=['h2'])
            path = '/ok' if when == 'idle' else '/'
            if http2:
                client = Client(wire)
                await client.start(path)
            else:
                await wire.send(b'GET %s HTTP/1.1\r\nhost: a\r\n\r\n' % path.encode())
            if when == 'idle':
                await (client.finish(1) if http2 else wire.response())
            else:
                await started.wait()
            if how == 'RST_STREAM':
                await client.reset(1)
                await asyncio.sleep(0.2)
            elif how == 'reset':
                wire.writer.transport.abort()
            else:
                await wire.aclose()
            await asyncio.sleep(0.3)

    asyncio.run(main())
    assert not reports()
    assert [name for name, _ in events] == ([] if when == 'idle' else ['request_disconnected'])


@pytest.mark.parametrize('foreign', [False, True])
def test_a_client_that_stops_reading_is_no_failure(foreign, monkeypatch, reports, caplog):
    monkeypatch.setenv('BB_WRITE_TIMEOUT', '0.3')
    reset_settings_cache()
    app, events = _app()
    asked = []

    async def asgi_app(scope, receive, send):
        if scope['type'] == 'http':
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': bytes(200_000)})

    @app.route(path='/')
    async def handler():
        return bytes(200_000)

    @app.on_error(500)
    async def answer(conn, receive, send):
        asked.append(conn)

    async def main():
        async with served(ASGIApp(asgi_app) if foreign else app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/')
            assert await client.finish(1) != 'end'
            assert len(client.body[1]) == WINDOW

    try:
        asyncio.run(main())
    finally:
        monkeypatch.undo()
        reset_settings_cache()
    assert not reports() and not asked
    assert [r for r in caplog.records if r.levelno == logging.WARNING]
    if not foreign:
        assert [(name, d['status']) for name, d in events] == [('request_completed', 200)]


@LOOPS
def test_a_failing_cleanup_after_the_clients_reset_is_reported_once(run, reports):
    app, events = _app()
    started = asyncio.Event()

    @app.use
    async def middleware(conn, receive, send, call_next):
        try:
            await call_next(conn, receive, send)
        finally:
            if conn.path != '/ok':
                raise RuntimeError('boom')

    @app.route(path='/')
    async def handler():
        started.set()
        await asyncio.sleep(60)

    async def main():
        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/')
            await started.wait()
            await client.reset(1)
            await client.get(3, '/ok')
            assert await client.finish(3) == 'end'
            assert 1 not in client.ends

    run(main())
    [report] = reports()
    assert 'boom' in report
    assert [name for name, _ in events] == ['error', 'request_disconnected']


def test_a_response_cut_by_the_end_of_its_connection_did_not_complete(reports):
    app, events = _app()

    @app.route(path='/')
    async def handler():
        return bytes(200_000)

    async def main():
        async with served(app) as server:
            wire = await server.wire(alpn=['h2'])
            client = Client(wire)
            await client.start('/')
            await client.read(lambda: len(client.body.get(1, b'')) == WINDOW)
            await wire.send(b'\x00\x00\x01\x06\x00\x00\x00\x00\x00x')       # a PING of one octet
            await wire.recv_all()

    asyncio.run(main())
    assert [name for name, _ in events] == ['request_disconnected']


# -- WebSocket ----------------------------------------------------------------

@LOOPS
@HTTP2
@RAISED
@pytest.mark.parametrize('accepted', [False, True])
def test_a_failing_websocket_handler_is_reported_once(run, http2, raised, accepted, reports, monkeypatch):
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
    reset_settings_cache()
    app, events = _app()

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def handler(ws):
        if accepted:
            await ws.accept()
        await _fail(raised)

    async def main():
        async with served(app) as server:
            if accepted:
                ws = await server.websocket(http2=http2)
                assert await ws.recv(complete=False) is None
            else:
                assert await WebSocketWire(await server.wire(), http2).open('/ws') == 403

    try:
        run(main())
    finally:
        monkeypatch.undo()
        reset_settings_cache()
    [report] = reports()
    assert raised.__name__ in report and 'Traceback' in report
    assert [type(d['exception']).__name__ for name, d in events if name == 'error'] == [raised.__name__]


# -- the applications of others -----------------------------------------------

@HTTP2
@RAISED
@pytest.mark.parametrize('when', ['before', 'in', 'after'])
def test_a_failing_asgi_app_is_ended_and_reported_once(http2, raised, when, reports):
    async def foreign(scope, receive, send):
        if scope['type'] != 'http':
            return
        await send({'type': 'http.response.start', 'status': 200, 'headers': []}) if (
            when != 'before' or scope['path'] == '/ok') else await _fail(raised)
        if scope['path'] == '/ok':
            return await send({'type': 'http.response.body', 'body': b'ok'})
        await send({'type': 'http.response.body', 'body': b'part', 'more_body': when == 'in'})
        await _fail(raised)

    app, errors = ASGIApp(foreign), []

    @app.on('error', blocking=True)
    async def failed(event):
        errors.append(event.detail['exception'])

    async def main():
        async with served(app) as server:
            (status, body, ended), after = await _ask(server, http2)
            assert (status, ended) == {'before': (500, True), 'in': (200, False),
                                       'after': (200, True)}[when]
            assert after == (_behind_a_cut(http2) if when == 'in' else OK)

    asyncio.run(main())
    [report] = reports()
    assert raised.__name__ in report
    assert [type(error) for error in errors] == [raised]


@pytest.mark.parametrize('answers', [True, False])
def test_an_asgi_host_gets_the_answer_of_a_global_middleware(answers, reports):
    app = BlackBull(asgi=True)

    @app.use
    async def limit(conn, receive, send, call_next):
        if not answers:
            raise RuntimeError('boom')
        await send(JSONResponse('slow', status=429))

    async def main():
        transport = httpx.ASGITransport(app=app.to_asgi())
        async with httpx.AsyncClient(transport=transport, base_url='http://a') as client:
            return (await client.get('/')).status_code

    assert asyncio.run(main()) == (429 if answers else 500)
    assert len(reports()) == (not answers)


def _on_a_host(app, send):
    """Drive *app* as an ASGI host does."""
    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    asyncio.run(app.to_asgi()({
        'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'GET',
        'scheme': 'http', 'path': '/', 'raw_path': b'/', 'query_string': b'',
        'root_path': '', 'headers': [(b'host', b'a')], 'client': ('127.0.0.1', 1),
        'server': ('127.0.0.1', 80), 'state': {}, 'extensions': {'http.response.pathsend': {}}},
        receive, send))


@pytest.mark.parametrize('cut', ['by the host in a middleware', 'by the host in a handler',
                                 'by the handler'])
def test_an_asgi_host_is_sent_no_second_answer(cut, reports):
    app, sent = BlackBull(asgi=True), []

    @app.use
    async def outer(conn, receive, send, call_next):
        await (send(JSONResponse('long')) if cut == 'by the host in a middleware'
               else call_next(conn, receive, send))

    @app.route(path='/')
    async def handler(conn, receive, send):
        await send(_start(body=b'long', more_body=cut == 'by the handler'))
        raise RuntimeError('boom')

    async def send(event):
        sent.append(event.get('status') or event['body'])
        if cut != 'by the handler' and event['type'] == 'http.response.body':
            raise RuntimeError('Response content longer than Content-Length')

    with (pytest.raises(RuntimeError, match='longer') if 'middleware' in cut
          else contextlib.nullcontext()):
        _on_a_host(app, send)
    assert [type(part) for part in sent] == [int, bytes]        # one head, one body
    [report] = reports()
    assert ('boom' if cut == 'by the handler' else 'longer') in report


@pytest.mark.parametrize('told', ['http.response.start', 'http.response.body'])
@pytest.mark.parametrize('raised', [ConnectionResetError, type('HostSaysGone', (OSError,), {})])
def test_an_asgi_host_that_says_the_client_left_ends_the_request_quietly(told, raised, reports):
    app, sent, seen, events = BlackBull(asgi=True), [], [], []

    for name in ('request_completed', 'request_disconnected', 'error'):
        @app.on(name, blocking=True)
        async def record(event, name=name):
            events.append(name)

    @app.route(path='/')
    async def handler(conn, receive, send):
        try:
            await send(_start(body=b'ok'))
        except ClientDisconnected:
            seen.append(conn.disconnected)
            raise

    async def send(event):
        sent.append(event['type'])
        if event['type'] == told:
            raise raised()

    _on_a_host(app, send)
    assert sent[-1] == told and sent.count('http.response.start') == 1
    assert (seen, reports(), events) == ([True], [], ['request_disconnected'])


@pytest.mark.parametrize('at,failures', [('http.response.start', 0), ('http.response.pathsend', 1)])
def test_an_asgi_host_that_cannot_read_a_file_does_not_say_the_client_left(at, failures, reports):
    app = BlackBull(asgi=True)

    @app.route(path='/')
    async def handler(conn, receive, send):
        await send(NativeResponse(status=200, header=[], file_path='/gone'))

    async def send(event):
        if event['type'] == at:
            raise FileNotFoundError('/gone')

    _on_a_host(app, send)
    assert len(reports()) == failures


@RAISED
@pytest.mark.parametrize('from_the_client', [False, True])
def test_a_raw_handler_fails_unless_it_only_tells_that_its_client_left(raised, from_the_client, reports):
    app, errors = BlackBull(), []

    @app.on('error', blocking=True)
    async def failed(event):
        errors.append(event.detail['exception'])

    @app.raw_handler('raw', port=0)
    async def handler(reader, writer, ctx):
        if from_the_client:
            await asyncio.sleep(0.2)
            await reader.read(1)
        await _fail(raised)

    async def main():
        async with served(app) as server:
            wire = Wire(*await asyncio.open_connection(
                '127.0.0.1', server.server.protocol_ports['raw']))
            await wire.send(b'x')
            if from_the_client:
                _reset(wire)
                await asyncio.sleep(0.5)
            else:
                assert await wire.closed()
                await wire.aclose()

    asyncio.run(main())
    quiet = from_the_client and raised in (ConnectionResetError, ClientDisconnected)
    assert len(reports()) == len(errors) == (not quiet)
    if not quiet:
        assert raised.__name__ in reports()[0] and type(errors[0]) is raised


@RAISED
def test_a_failing_grpc_method_is_answered_and_reported_once(raised, reports):
    app, events = _app()
    registry = GrpcServiceRegistry()

    @registry.method('/s.S/M')
    async def method(request, context):
        await _fail(raised)

    app.enable_grpc(registry)

    async def main():
        async with served(app) as server, HTTP2Client('127.0.0.1', server.server.port) as client:
            answer = await client.request('POST', '/s.S/M', body=encode_message(b''),
                                          headers=[('content-type', 'application/grpc')])
            assert (answer.trailers.get(b'grpc-status') or answer.headers.get(b'grpc-status')) == b'13'

    asyncio.run(main())
    [report] = reports()
    assert raised.__name__ in report
    assert [name for name, _ in events] == ['error', 'request_completed']


# -- receive() after the body -------------------------------------------------

@LOOPS
@HTTP2
@pytest.mark.parametrize('body', [b'', b'abc'])
@pytest.mark.parametrize('then', ['the client leaves', 'the answer ends', 'a half-close'])
def test_receive_after_the_body_waits_for_the_client_or_the_answer(run, http2, body, then):
    app, _ = _app()
    told, over = [], asyncio.Event()

    @app.route(path='/', methods=['POST'])
    async def handler(conn, receive, send):
        # HTTP/2 cancels the handler with its client, not a task of the application's own.
        await asyncio.wait([asyncio.create_task(listen(conn, receive, send))])

    async def listen(conn, receive, send):
        assert (await receive())['body'] == body
        waiting = asyncio.create_task(receive())
        await asyncio.sleep(0.2)
        told.append(waiting.done())
        if then != 'the client leaves':
            await send(_start(body=b'an', more_body=True))
            await asyncio.sleep(0.05)
            told.append(waiting.done())
            await send(NativeResponse(body=b'swer'))
        told.append((await asyncio.wait_for(waiting, 2))['type'])
        told.append((await receive())['type'])
        told.append(conn.disconnected)
        over.set()

    async def main():
        async with served(app) as server:
            wire = await server.wire(alpn=['h2'])
            if http2:
                client = Client(wire)
                await client.start()
                await client.post(1, '/', body)
            else:
                await wire.send(b'POST / HTTP/1.1\r\nhost: a\r\ncontent-length: %d\r\n\r\n' % len(body) + body)
            if then == 'the client leaves':
                await asyncio.sleep(0.3)
                _reset(wire)
            else:
                if then == 'a half-close':
                    wire.half_close()
                if http2:
                    assert await client.finish(1) == 'end' and client.body[1] == b'answer'
                else:
                    assert (await wire.response()).body == b'answer'
            await asyncio.wait_for(over.wait(), 3)

    run(main())
    left = then == 'the client leaves'
    assert told == [False, *([] if left else [False]), 'http.disconnect', 'http.disconnect', left]


@HTTP2
def test_receive_after_the_answer_does_not_hold_the_connection(http2):
    app, _ = _app()

    @app.route(path='/')
    async def handler(conn, receive, send):
        await receive()
        await send(Response(b'done'))
        assert (await receive())['type'] == 'http.disconnect'

    async def main():
        async with served(app) as server:
            wire = await server.wire(alpn=['h2'])
            if http2:
                client = Client(wire)
                await client.start()
            for i in range(25):
                if http2:
                    await client.get(2 * i + 1, '/')
                    assert await client.finish(2 * i + 1) == 'end'
                else:
                    await wire.send(b'GET / HTTP/1.1\r\nhost: a\r\n\r\n')
                    assert (await wire.response()).body == b'done'

    asyncio.run(main())


# -- hooks and observers ------------------------------------------------------

@pytest.mark.parametrize('blocking', [True, False])
@pytest.mark.parametrize('raised', [asyncio.CancelledError, Own], ids=lambda kind: kind.__name__)
@pytest.mark.parametrize('event', ['connection_accepted', 'request_received', 'before_handler',
                                   'after_handler', 'request_completed', 'scope_completed'])
def test_a_failing_observer_is_logged_and_stays_alone(event, raised, blocking, reports):
    app, seen = _app()[0], []

    @app.on(event, blocking=blocking)
    async def failing(_):
        await _fail(raised)

    @app.on(event, blocking=blocking)
    async def next_one(_):
        seen.append(event)

    async def main():
        async with served(app) as server:
            wire = await server.wire()
            await wire.send(b'GET /ok HTTP/1.1\r\nhost: a\r\n\r\n')
            assert (await wire.response()).body == b'ok'

    asyncio.run(main())
    assert seen == [event]
    [report] = reports()
    assert raised.__name__ in report


def test_a_warmup_hook_that_awaits_a_cancelled_task_is_skipped():
    app, ran = BlackBull(), []

    @app.on_warmup
    async def failing(app):
        await _cancelled()

    @app.on_warmup
    async def next_one(app):
        ran.append(app)

    run_warmup(app)
    assert ran == [app]


@pytest.mark.parametrize('phase', ['startup', 'shutdown'])
def test_a_lifespan_hook_that_awaits_a_cancelled_task_fails_it(phase):
    app = BlackBull(asgi=True)
    getattr(app, f'on_{phase}')(_cancelled)
    answers = []

    async def host():
        events = iter([{'type': 'lifespan.startup'}, {'type': 'lifespan.shutdown'}])

        async def receive():
            return next(events)

        async def send(event):
            answers.append(event['type'])

        await app.to_asgi()({'type': 'lifespan', 'asgi': {}}, receive, send)

    async def native():
        server = Server(app, listeners=[Listener(Tcp(0, '127.0.0.1'))])
        server.open_socket()
        running = asyncio.create_task(server.run())
        await asyncio.wait([running], timeout=0.3)
        await server.stop()
        await running

    asyncio.run(host())
    assert answers[-1] == f'lifespan.{phase}.failed'
    with pytest.raises(RuntimeError, match=phase):
        asyncio.run(native())
