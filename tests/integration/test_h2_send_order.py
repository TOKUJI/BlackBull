"""What one HTTP/2 stream sends arrives whole and in order, or the stream is reset."""
import asyncio

import pytest
from hpack import Decoder, Encoder

from blackbull import BlackBull
from blackbull.env import reset_settings_cache
from blackbull.native import NativeResponse
from tests.harness import WebSocketWire, read_h2_frame, served
from tests.integration.test_connection_close import LOOPS

pytestmark = pytest.mark.integration

DATA, HEADERS, RST_STREAM, SETTINGS, WINDOW_UPDATE = 0, 1, 3, 4, 8
CANCEL = 8
WINDOW = 65_535
frame = WebSocketWire.h2_frame


@pytest.fixture
def write_timeout(monkeypatch):
    def set_to(seconds):
        monkeypatch.setenv('BB_WRITE_TIMEOUT', str(seconds))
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
        self.body: dict[int, bytes] = {}
        self.trailers: dict[int, dict] = {}
        self.ends: dict[int, str | int] = {}        # 'end', or the code of RST_STREAM

    async def start(self, *paths: str, window: int = WINDOW) -> None:
        settings = b'\x00\x04' + window.to_bytes(4, 'big')
        await self._wire.send(b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n' + frame(SETTINGS, 0, 0, settings))
        for at, path in enumerate(paths):
            await self.get(2 * at + 1, path)

    async def get(self, stream: int, path: str, *, end: bool = True) -> None:
        block = self._encoder.encode([(':method', 'GET'), (':scheme', 'http'),
                                      (':path', path), (':authority', 'a')])
        await self._wire.send(frame(HEADERS, 4 | end, stream, block))

    async def allow(self, stream: int, octets: int) -> None:
        await self._wire.send(frame(WINDOW_UPDATE, 0, stream, octets.to_bytes(4, 'big')))

    async def read(self, until) -> None:
        while not until():
            kind, flags, stream, payload = await read_h2_frame(self._reader)
            if kind == DATA:
                assert stream not in self.ends, 'DATA after the end of the stream'
                self.body[stream] = self.body.get(stream, b'') + payload
            elif kind == HEADERS:
                fields = dict(self._decoder.decode(payload))
                if ':status' not in fields:
                    self.trailers[stream] = fields
            elif kind == RST_STREAM:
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


def _contended(app, rest):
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
        await send(NativeResponse(status=200, header=[], expects_trailers=True))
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
            big = asyncio.create_task(send(NativeResponse(body=bytes(100_000), more_body=True)))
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
        app, events = _app()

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
        assert 'request_completed' not in events

    run(main())


@LOOPS
def test_a_first_chunk_that_gets_no_credit_resets_the_stream(run, write_timeout):
    write_timeout(0.3)
    told = []

    async def rest(_, send):
        await asyncio.sleep(0.6)
        try:
            await send(NativeResponse(body=b'b' * 100, more_body=True))
            await send(NativeResponse(trailers=[(b'x-end', b'1')]))
        except Exception as exc:
            told.append(exc)
            raise

    async def main():
        app, events = _app()
        _contended(app, rest)
        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/', '/other')
            assert await client.finish(1) == CANCEL
            assert 1 not in client.trailers
        assert 'request_completed' not in events

    run(main())


# -- waiting for credit -------------------------------------------------------

@LOOPS
def test_only_the_progress_of_the_stream_extends_its_deadline(run, write_timeout):
    write_timeout(0.5)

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
def test_a_closed_stream_takes_no_credit_of_the_connection(run):
    async def main():
        app, _ = _app()
        sends = []

        @app.route(path='/')
        async def answer(conn, receive, send):
            sends.append(asyncio.ensure_future(send(bytes(4 * WINDOW))))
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
