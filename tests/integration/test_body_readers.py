"""One request body: every octet once, whoever reads it, to one outcome."""
import asyncio
import contextlib
import importlib.util
import socket
import struct

import pytest
from hpack import Encoder

from blackbull import BlackBull, HTTPException, Response, StreamingResponse
from blackbull.env import reset_settings_cache
from blackbull.middleware import as_middleware
from blackbull.request import ClientDisconnected, read_body
from blackbull.server.deadline import TICK_S
from blackbull.utils import Scheme
from tests.harness import read_h2_frame, served

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PROTOCOLS = pytest.mark.parametrize('protocol', ['length', 'chunked', 'h2'])


# -- a request on the wire, one DATA frame or chunk per piece -------------------

def _h2(kind, flags, stream, payload=b''):
    return (len(payload).to_bytes(3, 'big') + bytes((kind, flags))
            + stream.to_bytes(4, 'big') + payload)


def _head(protocol, length, path=b'/r'):
    if protocol == 'h2':
        return b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n' + _h2(4, 0, 0) + _h2(1, 4, 1, Encoder().encode([
            (':method', 'POST'), (':scheme', 'http'), (':path', path.decode()), (':authority', 'x')]))
    framing = b'Transfer-Encoding: chunked' if protocol == 'chunked' else b'Content-Length: %d' % length
    return b'POST %b HTTP/1.1\r\nHost: x\r\n%b\r\n\r\n' % (path, framing)


def _piece(protocol, data, last=False):
    if protocol == 'h2':
        return _h2(0, int(last), 1, data)
    if protocol == 'chunked':
        return (b'%x\r\n%b\r\n' % (len(data), data) if data else b'') + (b'0\r\n\r\n' if last else b'')
    return data


async def _answer(protocol, wire):
    """``(status, body)`` of the response, or ``None`` when the connection ends first."""
    if protocol != 'h2':
        try:
            response = await wire.response()
        except (EOFError, ConnectionError):
            return None
        return response.status, response.body
    from hpack import Decoder
    status, body = 0, b''
    with contextlib.suppress(EOFError, ConnectionError):
        while True:
            kind, flags, stream, payload = await read_h2_frame(wire.reader)
            if stream != 1:
                continue
            if kind == 1 and not status:
                status = int(dict(Decoder().decode(payload))[':status'])
            elif kind == 0:
                body += payload
            elif kind == 3:
                return None
            if flags & 1 and kind in (0, 1):
                return status, body
    return None


# -- several readers of one body ------------------------------------------------

def _reads_twice(app, how, seen):
    """*how* a second reader joins the handler's own ``conn.body()``."""
    if how == 'observer':
        @app.on('request_received')
        async def observe(event):
            seen.append(await event.detail['conn'].body())

    @as_middleware
    async def reads_beside(conn, receive, send, call_next):
        async def read():
            seen.append(await conn.body())
        task = asyncio.create_task(read())
        await call_next(conn, receive, send)
        await task

    if how == 'middleware':
        app.use(reads_beside)

    @app.route(path='/r', methods=['POST'])
    async def handler(conn):
        if how == 'gather':
            one, two = await asyncio.gather(conn.body(), conn.body())
            seen.append(one)
            return two
        if how == 'task':
            task = asyncio.create_task(conn.body())
            await asyncio.sleep(0)
            body = await conn.body()
            seen.append(await task)
            return body
        return await conn.body()


@PROTOCOLS
@pytest.mark.parametrize('how', ['observer', 'middleware', 'gather', 'task'])
async def test_every_reader_of_a_body_gets_all_of_it(protocol, how):
    app, seen = BlackBull(), []
    _reads_twice(app, how, seen)
    pieces = [b'one,', b'two,', b'three']
    async with served(app) as server:
        wire = await server.wire()
        await wire.send(_head(protocol, 13))
        for i, piece in enumerate(pieces):
            await asyncio.sleep(0.02)
            await wire.send(_piece(protocol, piece, last=i == 2))
        assert await _answer(protocol, wire) == (200, b'one,two,three')
    assert seen == [b'one,two,three']


@pytest.mark.parametrize('protocol', ['length', 'chunked'])
@pytest.mark.parametrize('how', ['observer', 'middleware', 'task'])
async def test_the_rest_of_a_body_is_never_a_request(protocol, how):
    app, seen, admin = BlackBull(), [], []
    _reads_twice(app, how, seen)

    @app.route(path='/admin')
    async def _admin():
        admin.append(1)
        return 'secret'

    body = b'GET /admin HTTP/1.1\r\nHost: x\r\n\r\n' * 14_000
    async with served(app) as server:
        for _ in range(3):
            wire = await server.wire()
            wire.writer.write(_head(protocol, len(body)) + _piece(protocol, body, last=True))
            status, echoed = await _answer(protocol, wire)
            assert (status, len(echoed)) == (200, len(body))
            await wire.send(b'GET /none HTTP/1.1\r\nHost: x\r\n\r\n')
            assert (await wire.response()).status == 404        # the connection goes on
    assert not admin


@PROTOCOLS
async def test_two_readers_of_the_channel_share_the_chunks(protocol):
    app = BlackBull()

    @app.route(path='/r', methods=['POST'])
    async def handler(conn, receive, send):
        one, two = await asyncio.gather(read_body(receive), read_body(receive))
        await send(Response(b'%d' % len(one + two)))

    async with served(app) as server:
        wire = await server.wire()
        await wire.send(_head(protocol, 30))
        for i in range(3):
            await asyncio.sleep(0.02)
            await wire.send(_piece(protocol, b'0123456789', last=i == 2))
        assert await _answer(protocol, wire) == (200, b'30')


@PROTOCOLS
@pytest.mark.parametrize('how', ['receive', 'body', 'read_body'])
async def test_a_second_reader_ends_with_the_request_too(protocol, how):
    app, seen = BlackBull(), []

    @app.route(path='/r', methods=['POST'])
    async def leaves(conn, receive, send):
        for _ in range(2):
            asyncio.create_task(_read(conn, receive, how)).add_done_callback(
                lambda task: seen.append(task.result()))
        await asyncio.sleep(0.02)
        await send(Response(b'left'))

    @app.route(path='/next', methods=['POST'])
    async def follows(conn):
        return await conn.body()

    async with served(app) as server:
        wire = await server.wire()
        await wire.send(_head(protocol, 10) + _piece(protocol, b'12345'))
        if protocol != 'h2':
            assert (await wire.response()).body == b'left'
            if protocol == 'length':        # an open chunked body ends the connection
                await wire.send(b'67890' + _head(protocol, 4, b'/next') + b'next')
                assert (await wire.response()).body == b'next'
        async with asyncio.timeout(5):
            while len(seen) < 2:
                await asyncio.sleep(0.005)
    assert seen == ['gone', 'gone']


# -- a body that failed stays failed ----------------------------------------------

async def _read(conn, receive, how):
    """What one read of the body gives; the kind of failure if it fails."""
    try:
        if how == 'body':
            return await conn.body()
        if how == 'read_body':
            return await read_body(receive)
        if how == 'stream':
            return b''.join([chunk async for chunk in conn.stream()])
        while (event := await asyncio.wait_for(receive(), 2))['type'] == 'http.request':
            if not event['more_body']:
                return b'complete'
        return 'gone'
    except ClientDisconnected:
        return 'gone'
    except HTTPException as exc:
        return int(exc.status)


_CHUNKED = _head('chunked', 0)
_FAILURES = {
    'a broken size line': (_CHUNKED + b'3\r\nabc\r\nzz\r\n5\r\nhello\r\n0\r\n\r\n', 400),
    'a broken chunk end': (_CHUNKED + b'3\r\nabcXX5\r\nhello\r\n0\r\n\r\n', 400),
    'a broken trailer': (_CHUNKED + b'3\r\nabc\r\n0\r\nno colon\r\n\r\n5\r\nhello\r\n0\r\n\r\n', 400),
    'too long a size line': (_CHUNKED + b'3\r\nabc\r\n' + b'0' * 9000 + b'\r\n\r\n', 400),
    'too large': (_CHUNKED + b'5\r\nhello\r\n' * 5 + b'0\r\n\r\n', 413),
    'a silent peer': (_head('length', 10) + b'abc', 'gone'),
}


@pytest.mark.parametrize('first, second', [
    (first, second) for first in ('body', 'receive', 'read_body')
    for second in ('body', 'receive', 'read_body', 'stream')
    if (first, second) != ('body', 'stream')])      # a RuntimeError
@pytest.mark.parametrize('failure', _FAILURES)
async def test_a_body_that_failed_fails_the_same_way_again(failure, first, second, monkeypatch):
    monkeypatch.setenv('BB_BODY_TIMEOUT', '0.1')
    monkeypatch.setenv('BB_MAX_BODY_SIZE', '20')
    reset_settings_cache()
    app, seen = BlackBull(), []

    @app.route(path='/r', methods=['POST'])
    async def handler(conn, receive, send):
        for how in first, second, second:
            seen.append(await _read(conn, receive, how))
            if how == 'stream':
                break
        await send(Response(b'ok'))

    wire_bytes, outcome = _FAILURES[failure]
    async with served(app) as server:
        wire = await server.wire()
        await wire.send(wire_bytes)
        await wire.recv_all()          # and the connection is not used again
    assert set(seen) == {outcome}


@pytest.mark.parametrize('protocol, how', [
    ('length', 'closes'), ('length', 'resets'), ('chunked', 'closes'), ('chunked', 'resets'),
    ('h2', 'resets')])
@pytest.mark.parametrize('first', ['body', 'receive'])
async def test_a_client_that_left_stays_gone(protocol, how, first):
    app, seen, read = BlackBull(), [], asyncio.Event()

    @app.route(path='/r', methods=['POST'])
    async def handler(conn, receive, send):
        try:
            for reader in first, 'receive', 'body':
                seen.append(await _read(conn, receive, reader))
        except asyncio.CancelledError:
            for reader in first, 'receive', 'body':
                seen.append(await _read(conn, receive, reader))
            raise
        finally:
            read.set()

    async with served(app) as server:
        wire = await server.wire()
        await wire.send(_head(protocol, 10) + _piece(protocol, b'abc'))
        await asyncio.sleep(0.05)
        if how == 'resets':
            wire.writer.get_extra_info('socket').setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
        wire.writer.close()
        await asyncio.wait_for(read.wait(), 5)
    assert set(seen) == {'gone'}


@pytest.mark.parametrize('kind', ['too large', 'a broken size line'])
async def test_an_error_handler_that_reads_the_failed_body_still_answers(kind, monkeypatch):
    monkeypatch.setenv('BB_MAX_BODY_SIZE', '20')
    reset_settings_cache()
    app = BlackBull()
    wire_bytes, status = _FAILURES[kind]

    @app.on_error(status)
    async def answer(conn, receive, send):
        await conn.body()
        await send(Response(b'custom', status=status))

    @app.route(path='/r', methods=['POST'])
    async def handler(conn):
        return await conn.body()

    async with served(app) as server:
        wire = await server.wire()
        await wire.send(wire_bytes)
        assert (await wire.response()).status == status


async def test_an_error_handler_that_reads_the_failed_body_too_late_sends_one_head(monkeypatch):
    monkeypatch.setenv('BB_MAX_BODY_SIZE', '4')
    reset_settings_cache()
    app = BlackBull()

    @app.on_error(413)
    async def answer(conn, receive, send):
        async def parts():
            yield b'custom '
            yield await conn.body()

        await send(StreamingResponse(parts(), status=413))

    @app.route(path='/r', methods=['POST'])
    async def handler(conn):
        return await conn.body()

    async with served(app) as server:
        wire = await server.wire()
        await wire.send(_head('chunked', None) + _piece('chunked', b'0123456789', True))
        raw = await asyncio.wait_for(wire.recv_all(), 10)
        assert raw.count(b'HTTP/1.1 ') == 1


async def test_a_host_that_reports_the_disconnect_once_is_enough():
    app, seen = BlackBull(), []

    @app.route(path='/r', methods=['POST'])
    async def handler(conn):
        for _ in range(2):
            seen.append(await _read(conn, None, 'body'))

    events = [{'type': 'http.request', 'body': b'abc', 'more_body': True}, {'type': 'http.disconnect'}]

    async def receive():
        return events.pop(0)

    async def send(event):
        pass

    await app({'type': 'http', 'method': 'POST', 'path': '/r', 'headers': []}, receive, send)
    assert seen == ['gone', 'gone']


# -- a read that is given up loses nothing ------------------------------------------

class _Impatient:
    """A reader that gives up a read that has to wait, and calls it again."""

    def __init__(self):
        self.gave_up = asyncio.Event()

    async def __call__(self, read):
        while True:
            task = asyncio.ensure_future(read())
            done, _ = await asyncio.wait({task}, timeout=0.003)
            if done:
                return task.result()
            task.cancel()
            try:
                return await task
            except asyncio.CancelledError:
                self.gave_up.set()

    async def body(self, conn, receive, how='receive'):
        if how == 'body':
            return await self(conn.body)
        data = b''
        while True:
            event = await self(receive)
            assert event['type'] == 'http.request'
            data += event['body']
            if not event['more_body']:
                return data


async def _send_in_two(wire, reader, first, rest):
    """*rest* follows once *reader* has given up a read of what *first* began."""
    await wire.send(first)
    await asyncio.sleep(0.005)
    reader.gave_up.clear()
    await asyncio.wait_for(reader.gave_up.wait(), 5)
    await wire.send(rest)


@pytest.mark.parametrize('how', ['receive', 'body'])
@pytest.mark.parametrize('protocol, body', [
    ('length', b'1234567890'),
    ('chunked', b'3\r\n123\r\n7\r\n4567890\r\n0\r\n\r\n'),
    ('chunked', b'a\r\n1234567890\r\n0\r\na: 1\r\nb: 2\r\n\r\n'),
    ('h2', _piece('h2', b'123') + _piece('h2', b'4567890', last=True)),
], ids=['length', 'chunked', 'trailers', 'h2'])
async def test_a_read_given_up_anywhere_loses_nothing(protocol, body, how):
    app = BlackBull()
    readers = [_Impatient() for _ in body]

    @app.route(path='/r/{at:int}', methods=['POST'])
    async def handler(conn, receive, send):
        at = conn.path_params['at']
        await send(Response(await readers[at].body(conn, receive, how)))

    async def split(server, at):
        wire = await server.wire()
        await _send_in_two(wire, readers[at], _head(protocol, 10, b'/r/%d' % at) + body[:at], body[at:])
        answer = await _answer(protocol, wire)
        if protocol != 'h2':
            await wire.send(b'GET /none HTTP/1.1\r\nHost: x\r\n\r\n')
            assert (await wire.response()).status == 404
        return at, answer

    async with served(app) as server:
        answers = await asyncio.gather(*[split(server, at) for at in range(len(body))])
    assert [a for a in answers if a[1] != (200, b'1234567890')] == []


async def test_a_read_given_up_while_it_returns_credit_loses_nothing():
    """The peer does not read its responses, so the WINDOW_UPDATE has to wait."""
    app, got = BlackBull(), asyncio.get_running_loop().create_future()

    @app.route(path='/big')
    async def big():
        return b'x' * 1_000_000

    @app.route(path='/r', methods=['POST'])
    async def handler(conn, receive, send):
        await asyncio.sleep(0.1)            # until the write side is full
        reader = _Impatient()
        body = [(await reader(receive))['body'] for _ in range(10)]
        got.set_result((b''.join(body), reader.gave_up.is_set()))

    encoder = Encoder()
    fields = lambda method, path: encoder.encode([
        (':method', method), (':scheme', 'http'), (':path', path), (':authority', 'x')])
    async with served(app) as server:
        wire = await server.wire()
        wire.writer.transport.pause_reading()
        await wire.send(b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n'
                        + _h2(4, 0, 0, b'\x00\x04' + (1 << 30).to_bytes(4, 'big'))
                        + _h2(8, 0, 0, (1 << 30).to_bytes(4, 'big'))
                        + _h2(1, 4, 1, fields('POST', '/r'))
                        + b''.join(_h2(0, 0, 1, b'%d' % i * 16) for i in range(10))
                        + b''.join(_h2(1, 5, 3 + 2 * i, fields('GET', '/big')) for i in range(20)))
        body, gave_up = await asyncio.wait_for(got, 5)
        wire.writer.transport.resume_reading()
        credit = {0: 0, 1: 0}
        while min(credit.values()) < 160:
            kind, _, stream, payload = await read_h2_frame(wire.reader)
            if kind == 8 and stream in credit:
                credit[stream] += int.from_bytes(payload, 'big')
    assert body == b''.join(b'%d' % i * 16 for i in range(10))
    assert gave_up and credit == {0: 160, 1: 160}


async def test_a_body_read_after_the_reset_returns_its_credit_once():
    app, got = BlackBull(), asyncio.get_running_loop().create_future()

    @app.route(path='/r', methods=['POST'])
    async def handler(conn, receive, send):
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            got.set_result([(await receive())['body'] for _ in range(2)])
            raise

    async with served(app) as server:
        wire = await server.wire()
        await wire.send(_head('h2', 0) + _h2(0, 0, 1, b'a' * 1000) + _h2(0, 0, 1, b'b' * 1000))
        await asyncio.sleep(0.05)
        await wire.send(_h2(3, 0, 1, (8).to_bytes(4, 'big')))
        assert await asyncio.wait_for(got, 5) == [b'a' * 1000, b'b' * 1000]
        await wire.send(_h2(6, 0, 0, b'the last'))
        credit = kind = flags = 0
        while (kind, flags) != (6, 1):
            kind, flags, stream, payload = await read_h2_frame(wire.reader)
            if (kind, stream) == (8, 0):
                credit += int.from_bytes(payload, 'big')
    assert credit == 2000


def _ws_frame(opcode, payload, fin=True):
    head = bytes((opcode | (0x80 if fin else 0),))
    length = (bytes((0x80 | len(payload),)) if len(payload) < 126
              else bytes((0x80 | 126,)) + len(payload).to_bytes(2, 'big'))
    return head + length + bytes(4) + payload


@pytest.mark.parametrize('protocol', ['h1', 'h2'])
async def test_a_websocket_receive_given_up_anywhere_loses_nothing(protocol, monkeypatch):
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
    reset_settings_cache()
    app = BlackBull()
    long = 'y' * 130
    frames = (_ws_frame(1, b'one') + _ws_frame(9, b'ping') + _ws_frame(1, b'tw', fin=False)
              + _ws_frame(0, b'o') + _ws_frame(1, long.encode()) + _ws_frame(8, b'\x0f\xa0'))
    readers = [_Impatient() for _ in frames]
    results = [[] for _ in frames]

    @app.route(path='/ws/{at:int}', scheme=Scheme.websocket)
    async def handler(conn, receive, send):
        at = conn.path_params['at']
        await receive()
        await send({'type': 'websocket.accept'})
        seen = results[at]
        while not seen or isinstance(seen[-1], str):
            event = await readers[at](receive)
            seen.append(event['text'] if event['type'] == 'websocket.receive' else event['code'])

    async def split(server, at):
        wire = await _websocket(server, protocol, f'/ws/{at}')
        parts = frames[:at], frames[at:]
        if protocol == 'h2':
            parts = [_h2(0, 0, 1, part) for part in parts]
        await _send_in_two(wire, readers[at], *parts)
        async with asyncio.timeout(5):
            while not results[at] or isinstance(results[at][-1], str):
                await asyncio.sleep(0.005)

    async with served(app) as server:
        for start in range(0, len(frames), 40):
            await asyncio.gather(*[split(server, at) for at in range(start, min(start + 40, len(frames)))])
    assert [at for at, seen in enumerate(results) if seen != ['one', 'two', long, 4000]] == []


async def _websocket(server, protocol='h1', path='/ws'):
    wire = await server.wire()
    if protocol == 'h1':
        await wire.send(b'GET %b HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                        b'Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n'
                        % path.encode())
        await wire.recv_until()
    else:
        await wire.send(b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n' + _h2(4, 0, 0) + _h2(1, 4, 1, Encoder().encode([
            (':method', 'CONNECT'), (':protocol', 'websocket'), (':scheme', 'http'),
            (':path', path), (':authority', 'x'), ('sec-websocket-version', '13')])))
    return wire


def _websocket_app(handler):
    app, seen = BlackBull(), asyncio.get_running_loop().create_future()

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def route(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})
        try:
            seen.set_result(await handler(receive, send))
        except Exception as exc:
            seen.set_exception(exc)

    return app, seen


@pytest.mark.parametrize('protocol, ahead', [('h1', 0), ('h1', 4), ('h2', 0)])
async def test_readers_of_a_websocket_take_a_message_each_and_all_see_the_end(
        protocol, ahead, monkeypatch):
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
    reset_settings_cache()
    waiting = asyncio.Event()

    async def handler(receive, send):
        reads = [asyncio.ensure_future(receive()) for _ in range(5)]
        await asyncio.sleep(0)
        waiting.set()
        events = await asyncio.gather(*reads) + [await receive() for _ in range(6)]
        return [event.get('text', event.get('code')) for event in events]

    app, seen = _websocket_app(handler)
    async with served(app, ws_queue_depth=ahead) as server:
        wire = await _websocket(server, protocol)
        await waiting.wait()
        frames = _ws_frame(1, b'one') + _ws_frame(1, b'two') + _ws_frame(8, b'\x0f\xa0')
        for part in frames[:5], frames[5:]:
            await wire.send(part if protocol == 'h1' else _h2(0, 0, 1, part))
            await asyncio.sleep(0.02)
        assert await asyncio.wait_for(seen, 5) == ['one', 'two'] + 9 * [4000]


async def test_the_rest_of_a_frame_given_up_is_not_taken_for_a_ping():
    """The idle watchdog reads the control frames an application leaves waiting."""
    payload, resumed = b'0123456789', asyncio.Event()

    async def handler(receive, send):
        read = asyncio.ensure_future(receive())
        await asyncio.sleep(0.02)
        read.cancel()
        await asyncio.sleep(2 * TICK_S + 0.1)
        asyncio.get_running_loop().call_later(0.02, resumed.set)
        return (await receive())['bytes']

    app, seen = _websocket_app(handler)
    async with served(app) as server:
        wire = await _websocket(server)
        # The masking key looks like the header of a masked PING.
        key = b'\x89\x80\0\0'
        masked = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
        await wire.send(_ws_frame(9, b'') + bytes((0x82, 0x80 | len(payload))) + key)
        await asyncio.sleep(0.05)
        await wire.send(masked[:4])
        await resumed.wait()
        await wire.send(masked[4:])
        assert await asyncio.wait_for(seen, 5) == payload


async def test_a_message_an_interceptor_held_is_not_lost():
    reader = _Impatient()
    app, seen = _websocket_app(lambda receive, send: reader(receive))

    @app.intercept('websocket_message')
    async def slow(event):
        await asyncio.sleep(0.02)

    async with served(app) as server:
        wire = await _websocket(server)
        await wire.send(_ws_frame(1, b'one'))
        assert (await asyncio.wait_for(seen, 5))['text'] == 'one'
    assert reader.gave_up.is_set()


@pytest.mark.parametrize('frame, end', [
    (_ws_frame(8, b'\x0f\xa0'), 4000), (_ws_frame(3, b''), 1002),
    (_ws_frame(1, b'\xff'), 'ProtocolError')], ids=['close', 'unknown opcode', 'not UTF-8'])
async def test_a_read_given_up_while_it_answers_the_end_still_ends(frame, end):
    """The peer does not read, so sending the CLOSE has to wait; a second is not answered."""
    reader = _Impatient()

    async def handler(receive, send):
        flood = asyncio.ensure_future(send({'type': 'websocket.send', 'bytes': bytes(20_000_000)}))
        await asyncio.sleep(0.05)
        try:
            return (await reader(receive))['code']
        except Exception as exc:
            return type(exc).__name__
        finally:
            await asyncio.sleep(2 * TICK_S + 0.1)
            flood.cancel()

    app, seen = _websocket_app(handler)
    async with served(app) as server:
        wire = await _websocket(server)
        wire.writer.transport.pause_reading()
        await wire.send(frame + _ws_frame(8, b'\x03\xe8'))
        assert await asyncio.wait_for(seen, 5) == end
        wire.writer.transport.resume_reading()
        assert (await wire.recv_all()).count(b'\x88\x02') == 1
    assert reader.gave_up.is_set()


# -- a silent peer ends the read that waits for it --------------------------------------

@pytest.mark.parametrize('framing', ['length', 'chunked'])
async def test_a_body_timeout_reaches_the_task_that_reads(framing, monkeypatch):
    monkeypatch.setenv('BB_BODY_TIMEOUT', '0.1')
    reset_settings_cache()
    app, seen = BlackBull(), asyncio.get_running_loop().create_future()

    async def work():
        await asyncio.sleep(0.4)
        return 'worked'

    @app.route(path='/r', methods=['POST'])
    async def handler(conn):
        seen.set_result(await asyncio.gather(conn.body(), work(), return_exceptions=True))

    async with served(app) as server:
        wire = await server.wire()
        await wire.send(_head(framing, 10) + _piece(framing, b'abc'))
        body, worked = await asyncio.wait_for(seen, 5)
        assert await wire.closed()
    assert isinstance(body, ClientDisconnected) and body.partial == b'abc'
    assert worked == 'worked'
