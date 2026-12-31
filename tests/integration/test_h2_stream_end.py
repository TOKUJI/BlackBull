"""How a response and its HTTP/2 stream end: once, for both sides, and with the clean-up of the handler."""
import asyncio
import contextlib

import pytest

from blackbull import BlackBull
from blackbull.grpc import GrpcServiceRegistry, encode_message
from blackbull.native import NativeResponse
from blackbull.request import ClientDisconnected
from tests.harness import served
from tests.integration.test_connection_close import LOOPS
from tests.integration.test_h2_send_order import (CANCEL, DATA, INTERNAL_ERROR, WINDOW, Client,
                                                  frame, time_limit)  # noqa: F401
from tests.integration.test_request_failures import HTTP2

pytestmark = pytest.mark.integration

PRIORITY = 2
PROTOCOL_ERROR, FLOW_CONTROL_ERROR, STREAM_CLOSED, REFUSED_STREAM = 1, 3, 5, 7


def _head(**fields):
    return NativeResponse(status=200, header=[], more_body=True, body=b'part', **fields)


def _app():
    app = BlackBull()

    @app.route(path='/ok')
    async def ok():
        return b'ok'

    return app


async def _answered(client, stream):
    """``/ok`` on *stream* of the same connection."""
    await client.get(stream, '/ok')
    assert await client.finish(stream) == 'end'
    assert client.heads[stream][':status'] == '200'


# -- a stream the server resets ----------------------------------------------

async def _wrong_length(conn, send):
    await send(NativeResponse(status=200, header=[(b'content-length', b'9')], body=b'part',
                              more_body=True))
    await send(NativeResponse(body=b'end'))


async def _second_head(conn, send):
    await send(_head())
    await send(_head())


async def _fails(conn, send):
    await send(_head())
    raise RuntimeError('boom')


async def _reads_on(conn, send):
    await send(_head())
    async for _ in conn.stream():
        pass


RESETS = pytest.mark.parametrize('handler,fields,code', [
    (_wrong_length, [], INTERNAL_ERROR),
    (_second_head, [], INTERNAL_ERROR),
    (_fails, [], INTERNAL_ERROR),
    (_reads_on, [('content-length', '1000')], PROTOCOL_ERROR),
    (_reads_on, [('x-limit', 'size')], None),
    (_reads_on, [('x-limit', 'time')], CANCEL),
], ids=['response length', 'second head', 'failure', 'request length', 'BB_MAX_BODY_SIZE',
        'BB_REQUEST_TIMEOUT'])


@RESETS
@pytest.mark.parametrize('late', ['data', 'trailers', 'credit', 'priority', 'reset'])
def test_what_arrives_after_a_reset_of_ours_is_ignored(handler, fields, code, late, time_limit):  # noqa: F811
    """RFC 9113 section 5.1: the peer sent it before it could know."""
    time_limit(5000, 'BB_MAX_BODY_SIZE')
    if ('x-limit', 'time') in fields:
        time_limit(0.3, 'BB_REQUEST_TIMEOUT')
    app = _app()

    @app.route(path='/', methods=['POST'])
    async def upload(conn, receive, send):
        await handler(conn, send)

    async def main():
        async with served(app) as server:
            wire = await server.wire(alpn=['h2'])
            client = Client(wire)
            await client.start()
            await client.get(1, '/', end=False, method='POST', fields=fields)
            sent = 0
            if handler is _reads_on and ('x-limit', 'time') not in fields:
                for _ in range(30):
                    await wire.send(frame(DATA, 0, 1, bytes(200)))
                sent = 6000
            ended = await client.finish(1)
            assert ended == code or code is None and isinstance(ended, int)
            if late == 'data':
                for _ in range(60):
                    await wire.send(frame(DATA, 0, 1, bytes(200)))
                sent += 12_000
            elif late == 'trailers':
                await client.end(1, ('x-end', '1'))
            elif late == 'credit':
                await client.allow(1, 100)
            elif late == 'priority':
                await wire.send(frame(PRIORITY, 0, 1, bytes(4) + b'\1'))
            else:
                await client.reset(1)
            await _answered(client, 3)          # a second RST_STREAM or a GOAWAY fails it
            await client.read(lambda: client.credit >= sent)
            await _answered(client, 5)
            assert client.credit == sent

    asyncio.run(main())


@pytest.mark.parametrize('refused', ['malformed', 'past the limit'])
def test_what_arrives_after_the_refusal_of_a_new_stream_is_ignored(refused, time_limit):  # noqa: F811
    if refused == 'past the limit':
        time_limit(1, 'BB_H2_MAX_CONCURRENT_STREAMS')
    app, done = _app(), asyncio.Event()

    @app.route(path='/')
    async def handler():
        await done.wait()
        return b'done'

    async def main():
        async with served(app) as server:
            wire = await server.wire(alpn=['h2'])
            client = Client(wire)
            await client.start('/')
            await client.get(3, '/', end=False, method='POST',
                             fields=[('connection', 'close')] if refused == 'malformed' else [])
            await wire.send(frame(DATA, 1, 3, b'body'))
            assert await client.finish(3) == (PROTOCOL_ERROR if refused == 'malformed' else REFUSED_STREAM)
            done.set()
            assert await client.finish(1) == 'end'
            await _answered(client, 5)
            assert client.credit == 4

    asyncio.run(main())


def test_data_behind_the_end_of_a_stream_is_refused_each_time():
    async def main():
        async with served(_app()) as server:
            wire = await server.wire(alpn=['h2'])
            client = Client(wire)
            await client.start('/ok')
            assert await client.finish(1) == 'end'
            for _ in range(3):
                del client.ends[1]
                await wire.send(frame(DATA, 0, 1, b'late'))
                assert await client.finish(1) == STREAM_CLOSED
            await _answered(client, 3)
            assert client.credit == 12

    asyncio.run(main())


def test_a_peer_that_breaks_the_window_gets_one_reset(time_limit):  # noqa: F811
    app, ended = _app(), []

    @app.route(path='/', methods=['POST'])
    async def upload(conn, receive, send):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            ended.append('cancelled')
            raise

    async def main():
        async with served(app) as server:
            wire = await server.wire(alpn=['h2'])
            client = Client(wire)
            await client.start()
            await client.get(1, '/', end=False, method='POST')
            await client.allow(0, WINDOW)
            for _ in range(5):
                await wire.send(frame(DATA, 0, 1, bytes(16_000)))
            assert await client.finish(1) == FLOW_CONTROL_ERROR
            await _answered(client, 3)
            assert ended == ['cancelled']

    asyncio.run(main())


@LOOPS
@pytest.mark.parametrize('handler', [_wrong_length, _second_head, _fails])
def test_a_reset_upload_leaves_its_place_at_once(run, handler, time_limit):  # noqa: F811
    time_limit(10, 'BB_H2_ACTIVE_STREAMS_1W')
    app = _app()

    @app.route(path='/', methods=['POST'])
    async def upload(conn, receive, send):
        await handler(conn, send)

    async def main():
        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start()
            for round_ in range(3):
                streams = range(20 * round_ + 1, 20 * round_ + 21, 2)
                for stream in streams:
                    await client.get(stream, '/', end=False, method='POST')
                for stream in streams:
                    assert await client.finish(stream) == INTERNAL_ERROR
            await asyncio.wait_for(_answered(client, 101), 2)

    run(main())


@LOOPS
@pytest.mark.parametrize('how', ['timeout', 'handler', 'middleware', 'length'])
def test_failures_of_the_server_do_not_end_the_connection(run, how, time_limit):  # noqa: F811
    """Only resets the peer provoked count towards BB_FRAME_RATE_LIMIT (CVE-2019-9514)."""
    if how == 'timeout':
        time_limit(0.3, 'BB_REQUEST_TIMEOUT')
    app = _app()
    started = asyncio.Event()

    if how == 'middleware':
        @app.use
        async def failing(conn, receive, send, call_next):
            await (_fails(conn, send) if conn.path == '/' else call_next(conn, receive, send))

    @app.route(path='/')
    async def failing_handler(conn, receive, send):
        if how == 'timeout':
            await send(_head())
            await asyncio.sleep(30)
        await (_wrong_length if how == 'length' else _fails)(conn, send)

    @app.route(path='/slow')
    async def slow(conn, receive, send):
        await send(_head())
        started.set()
        await asyncio.sleep(0.2)
        await send(NativeResponse(body=b'end'))

    async def main():
        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/slow')
            for stream in range(3, 83, 2):
                await client.get(stream, '/')
            await client.read(lambda: len(client.ends) == 41)
            assert client.ends.pop(1) == 'end'
            assert set(client.ends.values()) == {CANCEL if how == 'timeout' else INTERNAL_ERROR}
            await _answered(client, 101)

    run(main())


# -- a send behind the end ----------------------------------------------------

@LOOPS
@pytest.mark.parametrize('by', ['the client', 'the server'])
def test_a_send_to_a_reset_stream_says_that_the_client_left(run, by, time_limit):  # noqa: F811
    """A task that goes on sending must end: with no other await it would stop the server."""
    if by == 'the server':
        time_limit(0.3, 'BB_REQUEST_TIMEOUT')
    app, ended = _app(), []

    @app.route(path='/')
    async def handler(conn, receive, send):
        async def pump():
            try:
                for _ in range(200_000):
                    await send(NativeResponse(body=b'x', more_body=True))
                    if not ended:
                        await asyncio.sleep(0)
            except ClientDisconnected as exc:
                ended.append(exc)

        await send(_head())
        await asyncio.shield(asyncio.ensure_future(pump()))

    async def main():
        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/')
            await client.read(lambda: 1 in client.heads)
            if by == 'the client':
                await client.reset(1)
            else:
                await client.allow(0, 1 << 24)
                await client.allow(1, 1 << 24)
                assert await client.finish(1) == CANCEL
            async with asyncio.timeout(3):
                while not ended:
                    await asyncio.sleep(0.01)

    run(main())


def _big(app, begin):
    """``/big`` fills the connection once *begin* is set, so that later writes wait."""
    @app.route(path='/big')
    async def big(conn, receive, send):
        await begin.wait()
        await send(NativeResponse(status=200, header=[], body=bytes(8_000_000)))


_LAST = {
    'the last chunk': NativeResponse(body=b'last'),
    'the last chunk and trailers': NativeResponse(body=b'last', trailers=[(b'x-end', b'1')]),
    'trailers': NativeResponse(trailers=[(b'x-end', b'1')]),
    'a whole response': NativeResponse(status=200, header=[], body=b'last'),
    'a whole response with trailers': NativeResponse.with_trailers(
        200, [], b'last', [(b'x-end', b'1')]),
}


@pytest.mark.parametrize('kind', _LAST)
def test_the_end_of_a_response_is_sent_once_though_its_send_is_cancelled(kind):
    app, begin = _app(), asyncio.Event()
    _big(app, begin)

    @app.route(path='/')
    async def handler(conn, receive, send):
        if 'whole' not in kind:
            await send(NativeResponse(status=200, header=[], body=b'a', more_body=True,
                                      expects_trailers='trailers' in kind))
        begin.set()
        await asyncio.sleep(0.05)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(send(_LAST[kind]), 0.2)
        await send(_LAST[kind])

    async def main():
        async with served(app) as server:
            client = Client(await server.lazy_wire(rcvbuf=65_536))
            await client.start(window=1 << 30)
            await client.allow(0, 1 << 30)
            await client.get(1, '/big')
            await client.get(3, '/')
            await asyncio.sleep(0.4)
            await client.read(lambda: {1, 3} <= client.ends.keys())
            assert client.ends == {1: 'end', 3: 'end'}
            assert client.body[3] == (b'' if 'whole' in kind else b'a') + (
                b'last' if kind != 'trailers' else b'')
            assert (3 in client.trailers) == ('trailers' in kind)
            await _answered(client, 5)

    asyncio.run(main())


@pytest.mark.parametrize('kind,whole', [
    ('the last chunk', True), ('a whole response', True), ('a whole response as bytes', True),
    ('another chunk', True), ('the last chunk and trailers', False)])
def test_what_a_cancelled_send_has_written_is_not_written_again_on_http1(kind, whole):
    """The whole of a message is out before its send waits, its trailers excepted."""
    app, body = _app(), bytes(6_000_000)
    first = {'the last chunk': NativeResponse(body=body),
             'another chunk': NativeResponse(body=body, more_body=True),
             'the last chunk and trailers': NativeResponse(body=body, trailers=[(b'x-end', b'1')]),
             'a whole response': NativeResponse(status=200, header=[], body=body),
             'a whole response as bytes': body}[kind]
    then = NativeResponse(body=b'') if kind == 'another chunk' else first

    @app.route(path='/')
    async def handler(conn, receive, send):
        if 'whole' not in kind:
            await send(NativeResponse(status=200, header=[], body=b'a', more_body=True,
                                      expects_trailers='trailers' in kind))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(send(first), 0.2)
        await send(then)

    async def main():
        async with served(app) as server:
            wire = await server.lazy_wire(rcvbuf=65_536)
            await wire.send(b'GET / HTTP/1.1\r\nhost: a\r\nte: trailers\r\n\r\n'
                            b'GET /ok HTTP/1.1\r\nhost: a\r\nconnection: close\r\n\r\n')
            await asyncio.sleep(0.4)
            got = await wire.recv_all()
            assert got.count(b'\0') == len(body)
            assert got.count(b'HTTP/1.1 200') == 1 + whole
            assert got.endswith(b'ok') == whole

    asyncio.run(main())


@pytest.mark.parametrize('force_asgi', ['0', '1'])
@pytest.mark.parametrize('client_streaming', [False, True])
@pytest.mark.parametrize('streaming', [False, True])
def test_a_grpc_deadline_that_expires_while_the_response_waits_sends_no_second_one(
        streaming, client_streaming, force_asgi, time_limit, caplog):  # noqa: F811
    """The message is out; its status is too only where both are one send: unary, not as ASGI events."""
    status = '4' if streaming or force_asgi == '1' else '0'
    time_limit(force_asgi, 'BB_FORCE_ASGI_SCOPE')
    app, registry, begin = _app(), GrpcServiceRegistry(), asyncio.Event()
    _big(app, begin)

    async def unary(request, context):
        if client_streaming:
            assert [message async for message in request] == [b'']
        begin.set()
        await asyncio.sleep(0.05)
        return b'hello'

    async def stream(request, context):
        yield await unary(request, context)

    registry.add_method('/s.S/M', stream if streaming else unary, client_streaming=client_streaming)
    app.enable_grpc(registry)

    async def main():
        async with served(app) as server:
            client = Client(await server.lazy_wire(rcvbuf=65_536))
            await client.start(window=1 << 30)
            await client.allow(0, 1 << 30)
            await client.get(1, '/big')
            await client.post(3, '/s.S/M', encode_message(b''), fields=[
                ('content-type', 'application/grpc'), ('grpc-timeout', '400m')])
            await asyncio.sleep(0.8)
            await client.read(lambda: {1, 3} <= client.ends.keys())
            assert client.ends == {1: 'end', 3: 'end'}
            assert (len(client.body[1]), client.body[3]) == (8_000_000, encode_message(b'hello'))
            assert client.trailers[3]['grpc-status'] == status
            await _answered(client, 5)

    asyncio.run(main())
    assert 'END_STREAM already sent' not in caplog.text


@pytest.mark.parametrize('first,reason', [
    (_second_head, 'second final head'), (_wrong_length, 'Content-Length')])
def test_a_send_behind_the_applications_own_error_names_that_error(first, reason, caplog):
    app, raised = _app(), []

    @app.route(path='/')
    async def handler(conn, receive, send):
        with contextlib.suppress(ValueError):
            await first(conn, send)
        try:
            await send(NativeResponse(body=b'more', more_body=True))
        except Exception as exc:
            raised.append((str(exc), conn.disconnected))
            raise

    async def main():
        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/')
            assert await client.finish(1) == INTERNAL_ERROR
            await _answered(client, 3)

    asyncio.run(main())
    [(text, disconnected)] = raised
    assert reason in text and not disconnected
    [report] = [r for r in caplog.records if r.levelname == 'ERROR']
    assert reason in str(report.exc_info[1])


@LOOPS
def test_a_send_in_the_clean_up_of_a_reset_stream_raises(run):
    app, ended = _app(), []

    @app.route(path='/')
    async def handler(conn, receive, send):
        await send(_head())
        try:
            await asyncio.sleep(30)
        finally:
            for _ in range(10_000):
                try:
                    await send(NativeResponse(body=b'x', more_body=True))
                except ClientDisconnected:
                    ended.append(conn.disconnected)
                    break

    async def main():
        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/')
            await client.read(lambda: 1 in client.heads)
            await client.reset(1)
            await _answered(client, 3)
            assert ended == [True]

    run(main())


# -- the clean-up of a handler ------------------------------------------------

@LOOPS
@HTTP2
@pytest.mark.parametrize('leaves', ['closes', 'resets the connection', 'resets the stream'])
def test_the_clean_up_behind_a_whole_response_runs_to_its_end(run, http2, leaves):
    if leaves == 'resets the stream' and not http2:
        pytest.skip('HTTP/1.1 has no streams')
    app, done = _app(), []

    @app.route(path='/')
    async def handler(conn, receive, send):
        try:
            await send(NativeResponse(status=200, header=[], body=b'saved'))
        finally:
            await asyncio.sleep(0.2)
            done.append('released')

    async def main():
        async with served(app) as server:
            wire = await server.wire(alpn=['h2'] if http2 else None)
            if http2:
                client = Client(wire)
                await client.start('/')
                assert await client.finish(1) == 'end'
            else:
                await wire.send(b'GET / HTTP/1.1\r\nhost: a\r\n\r\n')
                assert (await wire.response()).body == b'saved'
            if leaves == 'resets the stream':
                await client.reset(1)
                await _answered(client, 3)
            else:
                if leaves == 'resets the connection':
                    wire.reset()
                else:
                    wire.writer.close()
            await asyncio.sleep(0.4)
            assert done == ['released']

    run(main())


@pytest.mark.parametrize('then', ['connection stays', 'connection is lost'])
def test_a_handler_is_interrupted_once(then):
    app, seen = _app(), []

    @app.route(path='/')
    async def handler(conn, receive, send):
        try:
            await send(_head())
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            seen.append('interrupted')
            raise
        finally:
            await asyncio.sleep(0.2)
            seen.append('released')

    async def main():
        async with served(app) as server:
            wire = await server.wire(alpn=['h2'])
            client = Client(wire)
            await client.start('/')
            await client.read(lambda: 1 in client.heads)
            await client.reset(1)
            await _answered(client, 3)
            if then == 'connection is lost':
                wire.reset()
            await asyncio.sleep(0.4)
            assert seen == ['interrupted', 'released']

    asyncio.run(main())


def test_work_behind_the_response_that_meets_the_request_timeout_resets_nothing(time_limit):  # noqa: F811
    time_limit(0.2, 'BB_REQUEST_TIMEOUT')
    app, seen = _app(), []

    @app.route(path='/')
    async def handler(conn, receive, send):
        await send(NativeResponse(status=200, header=[], body=b'saved'))
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            seen.append('interrupted')
            raise

    async def main():
        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/')
            assert await client.finish(1) == 'end'
            await asyncio.sleep(0.5)
            await _answered(client, 3)          # a RST_STREAM behind the end fails it
            assert seen == ['interrupted']

    asyncio.run(main())
