"""What one HTTP/2 stream sends arrives whole and in order, or the stream is reset."""
import asyncio
import sys
import time
from unittest.mock import patch

import pytest
from hpack import Decoder, Encoder

from blackbull import BlackBull, WebSocketDisconnect
from blackbull.env import reset_settings_cache
from blackbull.native import NativeResponse
from blackbull.request import ClientDisconnected
from blackbull.utils import Scheme
from blackbull.server.sender import AsyncioWriter, FlowControlStalled
from tests.harness import WebSocketWire, read_h2_frame, served
from tests.integration.test_connection_close import LOOPS

pytestmark = pytest.mark.integration

DATA, HEADERS, RST_STREAM, SETTINGS, WINDOW_UPDATE = 0, 1, 3, 4, 8
INITIAL_WINDOW_SIZE, MAX_FRAME_SIZE = 4, 5
INTERNAL_ERROR, CANCEL = 2, 8
WINDOW = 65_535
frame = WebSocketWire.h2_frame


@pytest.fixture
def time_limit(monkeypatch):
    def set_to(seconds, name='BB_WRITE_TIMEOUT'):
        monkeypatch.setenv(name, str(seconds))
        reset_settings_cache()
    yield set_to
    monkeypatch.undo()
    reset_settings_cache()


class Client:
    """Reads what each stream receives; credit is given only when asked."""

    def __init__(self, wire):
        self._wire = wire
        self._reader = getattr(wire, 'reader', wire)
        self._encoder, self._decoder = Encoder(), Decoder()
        self.heads: dict[int, dict] = {}
        self.body: dict[int, bytearray] = {}
        self.largest = 0                            # DATA payload
        self.trailers: dict[int, dict] = {}
        self.ends: dict[int, str | int] = {}        # 'end', or the code of RST_STREAM
        self.credit = 0                             # given back to the connection
        self.stopped: set[int] = set()              # NO_ERROR behind a whole response

    async def start(self, *paths: str, window: int = WINDOW) -> None:
        await self._wire.send(b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n')
        await self.set(INITIAL_WINDOW_SIZE, window)
        for at, path in enumerate(paths):
            await self.get(2 * at + 1, path)

    async def set(self, setting: int, value: int) -> None:
        await self._wire.send(frame(SETTINGS, 0, 0, setting.to_bytes(2, 'big')
                                    + value.to_bytes(4, 'big')))

    async def get(self, stream: int, path: str, *, end: bool = True,
                  method: str = 'GET', fields=()) -> None:
        block = self._encoder.encode([(':method', method), (':scheme', 'http'),
                                      (':path', path), (':authority', 'a'), *fields])
        await self._wire.send(frame(HEADERS, 4 | end, stream, block))

    async def post(self, stream: int, path: str, body: bytes, *, fields=()) -> None:
        await self.get(stream, path, end=False, method='POST', fields=fields)
        await self.data(stream, body, end=True)

    async def data(self, stream: int, body: bytes, *, end: bool = False) -> None:
        await self._wire.send(frame(DATA, end, stream, body))

    async def end(self, stream: int, *trailers: tuple[str, str]) -> None:
        await self._wire.send(frame(HEADERS, 5, stream, self._encoder.encode(trailers)))

    async def allow(self, stream: int, octets: int) -> None:
        await self._wire.send(frame(WINDOW_UPDATE, 0, stream, octets.to_bytes(4, 'big')))

    async def reset(self, stream: int) -> None:
        await self._wire.send(frame(RST_STREAM, 0, stream, CANCEL.to_bytes(4, 'big')))

    async def read(self, until) -> None:
        while not until():
            kind, flags, stream, payload = await read_h2_frame(self._reader)
            if kind == DATA:
                assert stream not in self.ends, 'DATA after the end of the stream'
                self.body.setdefault(stream, bytearray()).extend(payload)
                self.largest = max(self.largest, len(payload))
            elif kind == HEADERS:
                fields = dict(self._decoder.decode(payload))
                (self.heads if ':status' in fields else self.trailers)[stream] = fields
            elif kind == WINDOW_UPDATE and stream == 0:
                self.credit += int.from_bytes(payload, 'big')
            elif kind == RST_STREAM and self.ends.get(stream) == 'end' and not any(payload):
                self.stopped.add(stream)
            elif kind == RST_STREAM:
                assert stream not in self.ends, 'RST_STREAM after the end of the stream'
                self.ends[stream] = int.from_bytes(payload, 'big')
            if kind in (DATA, HEADERS) and flags & 1:
                self.ends[stream] = 'end'

    async def finish(self, stream: int) -> str | int:
        await self.read(lambda: stream in self.ends)
        return self.ends[stream]


def _app():
    app, events = BlackBull(), []
    for name in ('request_completed', 'request_disconnected', 'error'):
        @app.on(name, blocking=True)
        async def record(event, name=name):
            if event.detail['conn'].path != '/other':
                events.append(name)
    return app, events


def _own(coro):
    """A task of the application's own, whose failure is nobody's to report."""
    task = asyncio.ensure_future(coro)
    task.add_done_callback(lambda done: done.cancelled() or done.exception())
    return task


def _contended(app, rest, header=()):
    """``/`` sends its first chunk just as ``/other`` takes the connection's credit."""
    taken, ready = asyncio.Event(), asyncio.Event()

    @app.route(path='/other')
    async def other(conn, receive, send):
        ready.set()
        await taken.wait()
        await send(bytes(WINDOW))

    @app.route(path='/')
    async def slow(conn, receive, send):
        await ready.wait()
        await send(NativeResponse(status=200, header=[*header], expects_trailers=True))
        taken.set()             # wakes /other before anything this send starts
        await send(NativeResponse(body=b'a' * 10_000, more_body=True))
        await rest(conn, send)


# -- order --------------------------------------------------------------------

@LOOPS
@pytest.mark.parametrize('chunks', [0, 1, 2])
def test_a_chunk_that_waits_for_credit_is_not_overtaken(run, chunks):
    async def rest(conn, send):
        await conn.body()
        for _ in range(chunks):
            await send(NativeResponse(body=b'b' * 100, more_body=True))
        await send(NativeResponse(trailers=[(b'x-end', b'1')]))

    async def main():
        app, events = _app()
        _contended(app, rest)
        async with served(app) as server:
            wire = await server.wire(alpn=['h2'])
            client = Client(wire)
            await client.start()
            await client.get(1, '/', end=False)
            await client.get(3, '/other')
            await client.read(lambda: sum(map(len, client.body.values())) == WINDOW)
            await asyncio.sleep(0.05)
            # Both at once: the application goes on in the moment the credit comes.
            await wire.send(frame(DATA, 1, 1)
                            + frame(WINDOW_UPDATE, 0, 0, WINDOW.to_bytes(4, 'big')))
            assert await client.finish(1) == 'end'
            assert client.body[1] == b'a' * 10_000 + b'b' * 100 * chunks
            assert client.trailers[1] == {'x-end': '1'}
        assert events == ['request_completed']

    run(main())


@LOOPS
@pytest.mark.parametrize('header, broken', [
    ((), NativeResponse(status=500, header=[], body=b'late')),
    (((b'content-length', b'10050'),), NativeResponse(body=b'b' * 100, more_body=True)),
], ids=['a second head', 'more than the stated length'])
def test_a_reset_comes_after_the_chunk_that_waited(run, header, broken):
    async def rest(_, send):
        await send(broken)

    async def main():
        app, _ = _app()
        _contended(app, rest, header)
        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/', '/other')
            await client.read(lambda: sum(map(len, client.body.values())) == WINDOW)
            await asyncio.sleep(0.05)
            await client.allow(0, WINDOW)
            assert await client.finish(1) == INTERNAL_ERROR
            assert client.body[1] == b'a' * 10_000

    run(main())


@LOOPS
def test_two_tasks_that_send_do_not_mix(run):
    event, ping = b'data: ' + b'x' * 1_500_000 + b'\n\n', b': ping\n\n'

    async def main():
        app, _ = _app()

        @app.route(path='/')
        async def stream(conn, receive, send):
            async def heartbeat():
                for _ in range(20):
                    await asyncio.sleep(0.005)
                    await send(NativeResponse(body=ping, more_body=True))

            await send(NativeResponse(status=200, header=[]))
            beats = asyncio.create_task(heartbeat())
            for _ in range(3):
                await send(NativeResponse(body=event, more_body=True))
            await beats
            await send(NativeResponse(body=b'', more_body=False))

        async with served(app) as server:
            wire = await server.lazy_wire(alpn=['h2'], rcvbuf=65_536)       # reads late
            client = Client(wire)
            await client.start(window=1 << 24)
            await client.allow(0, 1 << 24)
            await client.get(1, '/')
            await asyncio.sleep(0.2)
            assert await client.finish(1) == 'end'
            assert client.body[1].count(event) == 3
            assert client.body[1].count(ping) == 20

    run(main())


@LOOPS
def test_the_end_of_a_response_waits_for_the_send_underway(run):
    async def main():
        app, _ = _app()

        @app.route(path='/')
        async def answer(conn, receive, send):
            await send(NativeResponse(status=200, header=[]))
            big = _own(send(NativeResponse(body=bytes(100_000), more_body=True)))
            await asyncio.sleep(0.05)
            await send(NativeResponse(body=b'', more_body=False))
            await big

        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/')
            await client.read(lambda: len(client.body.get(1, b'')) == WINDOW)
            await asyncio.sleep(0.1)
            await client.allow(0, WINDOW)
            await client.allow(1, WINDOW)
            assert await client.finish(1) == 'end'
            assert len(client.body[1]) == 100_000

    run(main())


# -- a send that does not go out whole ----------------------------------------

@LOOPS
@pytest.mark.parametrize('trailers', [False, True])
def test_a_send_cut_by_the_application_does_not_end_normally(run, trailers):
    async def main():
        app, _ = _app()

        @app.route(path='/')
        async def answer(conn, receive, send):
            await send(NativeResponse(status=200, header=[], expects_trailers=trailers))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(
                    send(NativeResponse(body=bytes(100_000), more_body=True)), 0.05)
            await send(NativeResponse(body=b'more', more_body=trailers))
            if trailers:
                await send(NativeResponse(trailers=[(b'x-end', b'1')]))

        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/')
            await client.read(lambda: len(client.body.get(1, b'')) == WINDOW)
            await asyncio.sleep(0.1)
            await client.allow(0, WINDOW)
            await client.allow(1, WINDOW)
            assert await client.finish(1) != 'end'

    run(main())


@LOOPS
def test_a_send_cut_by_the_request_timeout_resets_the_stream_once(run, time_limit):
    time_limit(0.3, 'BB_REQUEST_TIMEOUT')

    async def main():
        app, _ = _app()

        @app.route(path='/')
        async def answer():
            return bytes(100_000)

        @app.route(path='/ok')
        async def ok():
            return b''

        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/')
            assert await client.finish(1) == CANCEL
            await client.get(3, '/ok')
            assert await client.finish(3) == 'end'

    run(main())


@LOOPS
def test_a_reset_that_waits_for_the_socket_does_not_hold_back_credit(run):
    async def main():
        app, _ = _app()
        cut, read = asyncio.Event(), asyncio.Event()

        @app.route(path='/')
        async def answer(conn, receive, send):
            await send(NativeResponse(status=200, header=[]))
            sending = _own(send(NativeResponse(body=bytes(100_000))))
            await cut.wait()
            sending.cancel()
            await asyncio.wait([sending])

        @app.route(path='/fill')
        async def fill():
            return bytes(6_000_000)

        @app.route(path='/up', methods=['POST'])
        async def up(conn):
            await conn.body()
            read.set()
            return b''

        async with served(app) as server:
            wire = await server.lazy_wire(alpn=['h2'], rcvbuf=65_536)
            client = Client(wire)
            await client.start('/')
            await client.read(lambda: len(client.body.get(1, b'')) == WINDOW)
            await client.allow(0, 1 << 25)
            await client.get(3, '/fill')
            await client.allow(3, 1 << 25)
            await asyncio.sleep(0.3)        # the socket takes no more
            cut.set()
            await asyncio.sleep(0.1)
            await client.post(5, '/up', bytes(10_000))
            await read.wait()
            async with asyncio.timeout(5):
                await client.read(lambda: 1 in client.ends and 5 in client.ends
                                  and client.credit == 10_000)
            assert client.ends[1] == CANCEL

    run(main())


@LOOPS
def test_a_first_chunk_is_not_lost_when_credit_comes_late(run, time_limit):
    time_limit(0.3)

    async def rest(_, send):
        await asyncio.sleep(0.6)
        await send(NativeResponse(body=b'b' * 100, more_body=True))
        await send(NativeResponse(trailers=[(b'x-end', b'1')]))

    async def main():
        app, _ = _app()
        _contended(app, rest)
        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/', '/other')
            await asyncio.sleep(0.5)
            await client.allow(0, WINDOW)
            assert await client.finish(1) == 'end'
            assert client.body[1] == b'a' * 10_000 + b'b' * 100

    run(main())


@LOOPS
def test_a_first_chunk_that_cannot_be_sent_resets_the_stream(run, time_limit):
    time_limit(0.3)

    async def main():
        app, _ = _app()

        @app.route(path='/')
        async def answer(conn, receive, send):
            await send(NativeResponse(status=200, header=[], expects_trailers=True))
            chunk = _own(send(NativeResponse(body=b'lost', more_body=True)))
            await asyncio.wait([chunk])
            await asyncio.sleep(0.6)
            await send(NativeResponse(trailers=[(b'x-end', b'1')]))

        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/', window=0)
            assert await client.finish(1) == CANCEL
            assert 1 not in client.trailers

    run(main())


def test_a_reset_that_comes_as_the_wait_expires_is_not_answered(time_limit):
    time_limit(0.3)

    async def main():
        app, _ = _app()

        @app.route(path='/')
        async def answer(conn, receive, send):
            # The reset cancels the handler, not a task of the application's own.
            await asyncio.wait([_own(send(bytes(100_000)))])

        @app.route(path='/hold')
        async def hold():
            await client.reset(1)
            time.sleep(0.5)         # the loop finds the reset and the timeout together
            return b'held'

        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/')
            await client.read(lambda: len(client.body.get(1, b'')) == WINDOW)
            await client.allow(0, WINDOW)
            for stream in (3, 5):
                await client.get(stream, '/hold' if stream == 3 else '/none')
                assert await client.finish(stream) == 'end'
            assert 1 not in client.ends

    asyncio.run(main())             # asyncio reads the socket before it runs the timers


# -- frames and writes --------------------------------------------------------

@LOOPS
def test_a_body_that_waited_keeps_to_the_frame_size_the_client_allows_now(run):
    body = bytes(range(250)) * 240

    async def main():
        app, _ = _app()

        @app.route(path='/')
        async def answer():
            return body

        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start(window=0)
            await client.set(MAX_FRAME_SIZE, 65_536)
            await client.get(1, '/')
            await client.read(lambda: 1 in client.heads)
            await client.set(MAX_FRAME_SIZE, 16_384)
            await client.allow(1, len(body))
            assert await client.finish(1) == 'end'
            assert client.body[1] == body
            assert client.largest == 16_384

    run(main())


@LOOPS
def test_a_body_and_its_trailers_are_one_write_after_an_interim_head(run):
    async def main():
        app, _ = _app()

        @app.route(path='/')
        async def answer(conn, receive, send):
            await send(NativeResponse(status=103, header=[]))
            await send(NativeResponse.with_trailers(200, [], b'Hi', [(b'x-end', b'1')]))

        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            with patch.object(AsyncioWriter, 'write', autospec=True,
                              side_effect=AsyncioWriter.write) as write:
                await client.start('/')
                assert await client.finish(1) == 'end'
            assert (client.body[1], client.trailers[1]) == (b'Hi', {'x-end': '1'})
            last, kinds = write.call_args.args[1], []
            while last:
                kinds.append(last[3])
                last = last[9 + int.from_bytes(last[:3], 'big'):]
            assert kinds == [HEADERS, DATA, HEADERS]

    run(main())


@LOOPS
def test_a_large_body_arrives_whole_and_lets_another_response_through(run):
    size = 17 * 1024 * 1024         # more than the length field of a frame can say

    async def main():
        app, _ = _app()

        @app.route(path='/')
        async def large():
            return bytes(size)

        @app.route(path='/other')
        async def small():
            return b'ok'

        async with served(app) as server:
            client = Client(await server.lazy_wire(alpn=['h2'], rcvbuf=65_536))
            await client.start('/', window=1 << 25)
            await client.allow(0, 1 << 25)
            await asyncio.sleep(0.3)        # the socket takes no more
            await client.get(3, '/other')
            assert await client.finish(3) == 'end'
            assert len(client.body[1]) < size // 2
            assert await client.finish(1) == 'end'
            assert len(client.body[1]) == size
            assert client.largest == 16_384

    run(main())


@LOOPS
def test_a_stall_resets_the_stream_while_the_handler_waits(run, time_limit):
    time_limit(0.3)
    heard = []

    async def main():
        app, _ = _app()

        @app.route(path='/')
        async def answer(conn, receive, send):
            async def produce():
                await send(NativeResponse(status=200, header=[]))
                await send(NativeResponse(body=bytes(100_000), more_body=True))

            sent = asyncio.create_task(produce())
            await receive()
            heard.append((await receive())['type'])
            for attempt in (sent, send(NativeResponse(body=b'more'))):
                with pytest.raises(FlowControlStalled):
                    await attempt
                heard.append('stalled')

        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/')
            async with asyncio.timeout(2):
                assert await client.finish(1) == CANCEL
        assert heard == ['http.disconnect', 'stalled', 'stalled']

    run(main())


@LOOPS
def test_a_stall_ends_a_websocket(run, time_limit, monkeypatch):
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
    time_limit(0.3)
    ended = []

    async def main():
        app, _ = _app()

        @app.route(path='/ws', scheme=Scheme.websocket)
        async def serve(ws):
            await ws.accept()
            try:
                await ws.receive()
                await ws.send(bytes(100_000))
                await ws.send('more')
            finally:
                ended.append(sys.exception())

        async with served(app) as server:
            ws = await server.websocket(http2=True)
            await ws.send(1, b'go')
            body, kind = b'', DATA
            async with asyncio.timeout(2):
                while kind != RST_STREAM:
                    kind, flags, _, payload = await read_h2_frame(ws.wire.reader)
                    if kind == DATA:
                        assert not flags & 1
                        body += payload
            assert int.from_bytes(payload, 'big') == CANCEL
            assert len(body) == WINDOW
        assert isinstance(ended[0], WebSocketDisconnect)

    run(main())


@LOOPS
def test_a_send_of_which_nothing_left_can_be_repeated(run):
    async def main():
        app, _ = _app()

        @app.route(path='/')
        async def answer(conn, receive, send):
            await send(NativeResponse(status=200, header=[(b'content-length', b'100')]))
            body = NativeResponse(body=b'x' * 100)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(send(body), 0.05)
            await send(body)

        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/', window=0)
            await asyncio.sleep(0.2)
            await client.allow(1, 100)
            assert await client.finish(1) == 'end'
            assert client.body[1] == b'x' * 100

    run(main())


# -- waiting for credit -------------------------------------------------------

@LOOPS
def test_only_the_progress_of_the_stream_extends_its_deadline(run, time_limit):
    time_limit(0.5)

    async def main():
        app, _ = _app()

        @app.route(path='/')
        async def answer():
            return bytes(2 * WINDOW)

        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/')
            await client.read(lambda: len(client.body.get(1, b'')) == WINDOW)

            async def connection_credit():
                while True:
                    await client.allow(0, 100)
                    await asyncio.sleep(0.2)

            giving = asyncio.create_task(connection_credit())
            async with asyncio.timeout(2):
                assert await client.finish(1) == CANCEL
            giving.cancel()

    run(main())


@LOOPS
@pytest.mark.parametrize('leaves', [False, True], ids=['reset', 'disconnect'])
def test_a_first_chunk_that_waits_ends_with_its_stream(run, leaves):
    went_on = []

    async def main():
        app, events = _app()

        @app.route(path='/')
        async def answer(conn, receive, send):
            await send(NativeResponse(status=200, header=[], expects_trailers=True,
                                      body=b'a' * 100, more_body=True))
            went_on.append(conn)

        @app.route(path='/later')
        async def later():
            return bytes(WINDOW)

        async with served(app) as server:
            wire = await server.wire(alpn=['h2'])
            client = Client(wire)
            await client.start('/', window=0)
            await asyncio.sleep(0.1)
            if leaves:
                wire.writer.close()
            else:
                await client.reset(1)
                await client.get(3, '/later')
                await client.allow(3, WINDOW)
                assert await client.finish(3) == 'end'
                assert 1 not in client.body
            await asyncio.sleep(0.1)
        assert not went_on
        assert events != ['request_completed']

    run(main())


@LOOPS
def test_a_closed_stream_takes_no_credit_of_the_connection(run):
    async def main():
        app, _ = _app()
        sends = []

        @app.route(path='/')
        async def answer(conn, receive, send):
            sends.append(_own(send(bytes(4 * WINDOW))))
            await asyncio.shield(sends[0])

        @app.route(path='/other')
        async def other():
            return bytes(WINDOW)

        async with served(app) as server:
            wire = await server.wire(alpn=['h2'])
            client = Client(wire)
            await client.start('/')
            await client.read(lambda: len(client.body.get(1, b'')) == WINDOW)
            credit = WINDOW.to_bytes(4, 'big')
            await wire.send(frame(WINDOW_UPDATE, 0, 0, credit) + frame(WINDOW_UPDATE, 0, 1, credit)
                            + frame(RST_STREAM, 0, 1, CANCEL.to_bytes(4, 'big')))
            await client.get(3, '/other')
            async with asyncio.timeout(2):
                assert await client.finish(3) == 'end'
            assert len(client.body[1]) + len(client.body[3]) == 2 * WINDOW
            assert len(client.body[1]) == WINDOW

    run(main())


@LOOPS
@pytest.mark.parametrize('final', [
    (NativeResponse(status=200, header=[(b'x-final', b'1')], body=b'hi'),),
    (b'hi', 200, [(b'x-final', b'1')]),
], ids=['native', 'bytes'])
def test_a_head_of_a_stream_reset_meanwhile_leaves_the_header_table_alone(run, final):
    async def main():
        app, _ = _app()
        full, sent = asyncio.Event(), asyncio.Event()

        @app.route(path='/')
        async def answer(conn, receive, send):
            await send(NativeResponse(status=103, header=[(b'link', b'</a>')]))
            await full.wait()
            sending = _own(send(*final))     # the reset cancels the handler only
            sending.add_done_callback(lambda _: sent.set())
            await asyncio.wait([sending])

        @app.route(path='/fill')
        async def fill():
            return bytes(6_000_000)

        @app.route(path='/next')
        async def after(conn, receive, send):
            await sent.wait()
            await send(NativeResponse(status=200, header=[(b'x-final', b'1')], body=b'ok'))

        async with served(app) as server:
            wire = await server.lazy_wire(alpn=['h2'], rcvbuf=65_536)
            client = Client(wire)
            await client.start('/', '/fill')
            await client.allow(0, 1 << 25)
            await client.allow(3, 1 << 25)
            await asyncio.sleep(0.3)        # the socket takes no more
            full.set()
            await asyncio.sleep(0.1)        # the interim head waits for it
            await client.reset(1)
            await client.get(5, '/next')
            assert await client.finish(5) == 'end'
            assert client.heads[5].get('x-final') == '1'
            assert client.heads[1][':status'] == '103'      # its final head never left

    run(main())


@LOOPS
def test_trailers_of_a_stream_reset_while_its_body_waits_leave_the_header_table_alone(run):
    async def main():
        app, _ = _app()
        sent = []

        @app.route(path='/')
        async def answer(conn, receive, send):
            sent.append(_own(send(NativeResponse.with_trailers(200, [], b'x', [(b'x-end', b'1')]))))
            await asyncio.wait(sent)

        @app.route(path='/next')
        async def after(conn, receive, send):
            await asyncio.wait(sent)
            await send(NativeResponse(status=200, header=[(b'x-end', b'1')], body=b''))

        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/', window=0)
            await asyncio.sleep(0.05)
            await client.reset(1)
            await client.get(3, '/next')
            assert await client.finish(3) == 'end'
            assert client.heads[3]['x-end'] == '1'
            assert isinstance(sent[0].exception(), ClientDisconnected)

    run(main())


@LOOPS
def test_a_reset_by_the_client_is_not_answered_by_a_failing_cleanup(run):
    async def main():
        app, _ = _app()
        started, failed = asyncio.Event(), asyncio.Event()

        @app.use
        async def cleans_up(conn, receive, send, call_next):
            try:
                await call_next(conn, receive, send)
            finally:
                if conn.path == '/':
                    failed.set()
                    raise RuntimeError('clean-up')

        @app.route(path='/')
        async def answer():
            started.set()
            await asyncio.sleep(10)

        @app.route(path='/ok')
        async def ok():
            return b''

        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/')
            await started.wait()
            await client.reset(1)
            await failed.wait()
            await client.get(3, '/ok')
            assert await client.finish(3) == 'end'
            assert 1 not in client.ends

    run(main())
