"""The end of a WebSocket: the handler learns of it, whatever it was doing, and
nothing of the connection stays behind.  HTTP/1.1 and HTTP/2 alike.
"""
import asyncio
import gc
import logging
import time

import pytest
from hpack import Encoder

from blackbull import BlackBull, ClientDisconnected, WebSocket, WebSocketDisconnect
from blackbull.env import reset_settings_cache
from blackbull.server import deadline, websocket_actor
from blackbull.server.recipient import WebSocketRecipient
from blackbull.utils import Scheme
from tests.harness import WebSocketWire, read_h2_frame, served
from tests.integration.test_connection_close import LOOPS, _freed

pytestmark = pytest.mark.integration

CLOSE, PING, PONG = 8, 9, 10
TICK = 0.05

HTTP2 = pytest.mark.parametrize('http2', [False, True], ids=['http1', 'http2'])


def _ways(*every):
    return pytest.mark.parametrize('http2,how', [
        (http2, how) for http2 in (False, True) for how in every if http2 or how != 'rst_stream'
    ], ids=lambda v: v if isinstance(v, str) else f'http{1 + v}')


WAYS = _ways('close', 'eof', 'reset', 'rst_stream')


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setattr(deadline, 'TICK_S', TICK)
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')

    def set_to(**values):
        for name, value in values.items():
            monkeypatch.setenv(name, str(value))
        reset_settings_cache()
    set_to()
    yield set_to
    reset_settings_cache()


class Ends:
    """How each run of a handler ended."""

    def __init__(self):
        self._ends = asyncio.Queue()
        self.codes = []         # of the websocket_disconnected events
        self.errors = []        # of the handler, as the error event reports them

    def record(self, handler):
        async def recorded(ws: WebSocket):
            await ws.accept()
            try:
                self._ends.put_nowait(await handler(ws))
            except BaseException as exc:
                self._ends.put_nowait(exc)
                raise
        return recorded

    async def next(self, within=3.0):
        async with asyncio.timeout(within):
            return await self._ends.get()


def _app(handler, *, listener=False):
    app, ends = BlackBull(), Ends()
    app.route(path='/ws', scheme=Scheme.websocket)(ends.record(handler))

    @app.route(path='/ok')
    async def ok():
        return b'ok'

    @app.on('websocket_disconnected')
    async def disconnected(event):
        ends.codes.append(event.detail['code'])

    @app.on('error')
    async def failed(event):
        if event.detail['conn']:
            ends.errors.append(event.detail['exception'])

    if listener:
        @app.on('websocket_message')
        async def heard(event):
            pass
    return app, ends


def _ours(caplog):
    """What was logged, but for the peer's RST_STREAM itself."""
    return [m for r in caplog.records if not (m := r.getMessage()).startswith('stream_id=')]


async def _still_serves(server):
    wire = await server.wire()
    await wire.send(b'GET /ok HTTP/1.1\r\nHost: a\r\nConnection: close\r\n\r\n')
    return (await wire.response()).status == 200


async def _until(ws, opcode, within=3.0):
    """The payload of the next frame of this kind, and the frames before it."""
    before = []
    async with asyncio.timeout(within):
        while (frame := await ws.recv()) is not None:
            if frame[0] == opcode:
                return frame[1], before
            before.append(frame)
    return None, before


# -- a handler that sends -----------------------------------------------------

@LOOPS
@WAYS
@pytest.mark.parametrize('every', [0.01, 0.2])
def test_a_handler_that_only_sends_ends(run, http2, how, every, caplog):
    async def ticker(ws):
        while True:
            await ws.send('tick')
            await asyncio.sleep(every)

    async def main():
        app, ends = _app(ticker)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            await ws.recv()
            await ws.leave(how)
            end = await ends.next()
            assert isinstance(end, WebSocketDisconnect)
            assert end.code == (1000 if how == 'close' else 1006)
            if how != 'rst_stream' and not (http2 and how == 'close'):
                assert await _freed(server.server, 2.0) is not None
        assert not ends.errors

    with caplog.at_level(logging.WARNING):
        run(main())
    assert not _ours(caplog)


@LOOPS
@WAYS
def test_a_handler_that_only_looks_sees_the_end(run, http2, how):
    async def work(ws):
        while not ws.client_disconnected:
            await asyncio.sleep(TICK)
        return True

    async def main():
        app, ends = _app(work)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            await asyncio.sleep(2 * TICK)
            await ws.leave(how)
            assert await ends.next() is True

    run(main())


@pytest.mark.timeout(20)        # a handler that never waits would stop the event loop
@LOOPS
@WAYS
@pytest.mark.parametrize('read', [50, 0], ids=['read', 'unread'])
def test_a_handler_that_sends_without_a_pause_ends(run, http2, how, read, caplog):
    async def flood(ws):
        while True:
            await ws.send(bytes(4096))

    async def main():
        app, ends = _app(flood)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            for _ in range(read):
                await ws.recv()
            if not read:
                await asyncio.sleep(3 * TICK)       # until the server can send no more
            await ws.leave(how)
            if how == 'close':
                await _until(ws, CLOSE)
            assert isinstance(await ends.next(), WebSocketDisconnect)
            assert await _still_serves(server)
        assert not ends.errors

    with caplog.at_level(logging.WARNING, 'blackbull'):
        run(main())
    assert not _ours(caplog)


@_ways('eof', 'reset', 'rst_stream')
def test_close_after_a_failed_send_does_nothing(http2, how, monkeypatch):
    monkeypatch.setattr(deadline, 'TICK_S', 30.0)       # so that the send learns of it first

    async def tidy(ws):
        try:
            while True:
                await ws.send('tick')
                await asyncio.sleep(0.01)
        except WebSocketDisconnect:
            await ws.close()
        return 'closed'

    async def main():
        app, ends = _app(tidy)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            await ws.recv()
            await ws.leave(how)
            assert await ends.next() == 'closed'

    asyncio.run(main())


@HTTP2
def test_the_asgi_send_raises_client_disconnected(http2):
    ended = asyncio.Queue()

    async def app(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})
        try:
            while True:
                await send({'type': 'websocket.send', 'text': 'tick'})
                await asyncio.sleep(0.01)
        except BaseException as exc:
            await send({'type': 'websocket.close'})      # nothing is left to close
            ended.put_nowait(exc)

    async def main():
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            await ws.recv()
            await ws.leave('close')
            async with asyncio.timeout(3):
                assert isinstance(await ended.get(), ClientDisconnected)
            assert (await _until(ws, None))[1][-1][0] == CLOSE

    asyncio.run(main())


# -- a handler that receives --------------------------------------------------

@LOOPS
@WAYS
@pytest.mark.parametrize('depth', [0, 8])
@pytest.mark.parametrize('cut', [None, 1, 5], ids=['between frames', 'in a header', 'in a payload'])
def test_receive_reports_every_way_to_leave(run, http2, how, depth, cut):
    async def listen(ws):
        while True:
            await ws.receive()

    async def main():
        app, ends = _app(listen)
        async with served(app, ws_queue_depth=depth) as server:
            ws = await server.websocket(http2=http2)
            await ws.send(1, b'hello')
            if cut is not None:
                if how == 'close':
                    return
                await ws.send(1, b'hello', cut=slice(cut))
                await asyncio.sleep(0.05)
            await ws.leave(how)
            end = await ends.next()
            assert isinstance(end, WebSocketDisconnect)
            assert end.code == (1000 if how == 'close' else 1006)
        assert ends.codes == [end.code] and not ends.errors

    run(main())


@pytest.mark.parametrize('depth', [0, 8])
@pytest.mark.parametrize('how', ['close', 'eof', 'reset', 'silence'])
@HTTP2
def test_an_asgi_receive_reports_every_way_to_leave(http2, how, depth, settings):
    ended = []

    async def app(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})
        ended.append(await receive())

    async def main():
        async with served(app, ws_queue_depth=depth) as server:
            ws = await server.websocket(http2=http2)
            if how != 'silence':
                await ws.leave(how)
            async with asyncio.timeout(3):
                while not ended:
                    await asyncio.sleep(TICK)

    if how == 'silence':
        settings(BB_WS_IDLE_TIMEOUT=0.2, BB_WS_PONG_TIMEOUT=0.2)
    asyncio.run(main())
    assert ended == [{'type': 'websocket.disconnect',
                      'code': {'close': 1000, 'silence': 1001}.get(how, 1006)}]


@LOOPS
@pytest.mark.parametrize('http2,window', [(False, 0), (True, 0), (True, 1 << 24)],
                         ids=['http1', 'http2 window', 'http2 socket'])
@pytest.mark.parametrize('answer', ['close', 'bad frame'])
def test_a_close_that_comes_while_a_send_waits(run, http2, window, answer):
    async def serve(ws):
        await ws.receive()
        await ws.send(bytes(8_000_000))
        await ws.receive()

    async def main():
        app, ends = _app(serve)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            if window:
                await ws.allow(window)
            await ws.send(1, b'go')
            await asyncio.sleep(3 * TICK)
            if answer == 'close':
                await ws.send(CLOSE, (4001).to_bytes(2, 'big'))
            else:
                await ws.send(0x40 | PING, b'hi')
            await asyncio.sleep(3 * TICK)
            payload, before = await _until(ws, CLOSE, within=10)
            assert [(kind, len(data)) for kind, data in before] == [(2, 8_000_000)]
            assert int.from_bytes(payload[:2], 'big') == (4001 if answer == 'close' else 1002)
            assert await ws.recv() is None          # and the server ends it
            end = await ends.next()
            if answer == 'close':
                assert isinstance(end, WebSocketDisconnect) and end.code == 4001
            else:
                assert 'RSV1' in str(end)

    run(main())


@LOOPS
def test_a_stream_the_client_ends_while_a_send_waits(run):
    async def serve(ws):
        await ws.receive()
        await ws.send(bytes(200_000))
        await ws.send('more')

    async def main():
        app, ends = _app(serve)
        async with served(app) as server:
            ws = await server.websocket(http2=True)
            await ws.send(1, b'go')
            await asyncio.sleep(2 * TICK)               # the send has used up its credit
            await ws.wire.send(ws.h2_frame(0, 1, 1))    # END_STREAM
            await asyncio.sleep(3 * TICK)
            assert await ws.recv() == (2, bytes(200_000))
            assert await ws.recv() is None
            assert isinstance(await ends.next(), WebSocketDisconnect)
            with pytest.raises(TimeoutError):           # nothing after END_STREAM
                async with asyncio.timeout(3 * TICK):
                    while (await read_h2_frame(ws.wire.reader))[2] != 1:
                        pass

    run(main())


@LOOPS
def test_a_send_cancelled_as_its_turn_comes_does_not_keep_it(run):
    async def serve(ws):
        await ws.receive()
        waits = asyncio.create_task(ws.send('waits'))
        await ws.send(bytes(200_000))
        waits.cancel()
        await ws.send('after')

    async def main():
        app, ends = _app(serve)
        async with served(app) as server:
            ws = await server.websocket(http2=True)
            await ws.send(1, b'go')
            assert await ws.recv() == (2, bytes(200_000))
            assert await ws.recv() == (1, b'after')
            assert await ends.next() is None

    run(main())


@LOOPS
def test_a_client_that_goes_away_keeps_its_open_websocket(run):
    async def echo(ws):
        async for message in ws:
            await ws.send(message)

    async def main():
        app, ends = _app(echo)
        async with served(app) as server:
            ws = await server.websocket(http2=True)
            await ws.wire.send(ws.h2_frame(7, 0, 0, bytes(8)))      # GOAWAY
            for size in (1, 40_000, 40_000):        # the last needs credit both ways
                await asyncio.sleep(3 * TICK)
                await ws.send(2, bytes(size))
                assert await ws.recv() == (2, bytes(size))
            await ws.leave('close')
            assert (await _until(ws, CLOSE))[0][:2] == (1000).to_bytes(2, 'big')
            async with asyncio.timeout(1):
                await ws.wire.reader.read()             # nothing is open: the server ends
            assert ends.codes == [1000]

    run(main())


# -- control frames while the handler does not read ---------------------------

@LOOPS
@HTTP2
def test_small_sends_let_other_tasks_run_before_backpressure(run, http2):
    async def burst(ws):
        ready = asyncio.Event()
        asyncio.get_running_loop().call_soon(ready.set)
        for _ in range(1024):
            await ws.send(b'x')
        return ready.is_set()

    async def main():
        app, ends = _app(burst)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            assert await ends.next() is True
            for _ in range(1024):
                assert await ws.recv() == (2, b'x')

    run(main())


@LOOPS
@HTTP2
@pytest.mark.parametrize('size', [100, 4096, 100_000])
def test_a_ping_is_answered_while_a_handler_sends_without_a_pause(run, http2, size):
    async def flood(ws):
        while True:
            await ws.send(bytes(size))

    async def main():
        app, _ = _app(flood)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            for _ in range(3):
                await ws.recv()
                await ws.send(PING, b'hi')
                payload, before = await _until(ws, PONG)
                assert payload == b'hi'
                assert all(frame == (2, bytes(size)) for frame in before)

    run(main())


@LOOPS
@HTTP2
@pytest.mark.parametrize('listener', [False, True], ids=['', 'listener'])
@pytest.mark.parametrize('every', [0.01, 0.04, 0.2, None])
@pytest.mark.parametrize('unread', [0, 1])
def test_control_frames_are_answered_whatever_the_handler_does(run, http2, listener, every, unread):
    async def push(ws):
        while True:
            if every is None:
                await asyncio.sleep(60)
            await ws.send('tick')
            await asyncio.sleep(every)

    async def main():
        app, _ = _app(push, listener=listener)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            for _ in range(unread):
                await ws.send(1, b'never read')
            for i in range(4):
                await ws.send(PING, b'%d' % i)
                start = time.monotonic()
                assert (await _until(ws, PONG))[0] == b'%d' % i
                assert time.monotonic() - start < 0.5
            await ws.send(CLOSE, (4000).to_bytes(2, 'big'))
            assert (await _until(ws, CLOSE))[0] == (4000).to_bytes(2, 'big')
            assert await ws.recv() is None              # nothing follows a CLOSE

    run(main())


@HTTP2
@pytest.mark.parametrize('frame', [
    b'\x89\x01', b'\x89\xfe', b'\xc9\x80' + bytes(4), b'\x81\xff\x7f' + bytes(7),
], ids=['not masked', 'a long control frame', 'RSV1', 'over the limit'])
def test_a_bad_frame_is_refused_while_the_handler_does_not_read(http2, frame):
    async def main():
        app, _ = _app(lambda ws: asyncio.sleep(60))
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            await ws.wire.send(ws.h2_frame(0, 0, 1, frame) if http2 else frame)
            code = 1009 if frame[0] == 0x81 else 1002
            assert (await _until(ws, CLOSE))[0] == code.to_bytes(2, 'big')

    asyncio.run(main())


@LOOPS
@HTTP2
@pytest.mark.parametrize('depth', [0, 8])
@pytest.mark.parametrize('busy', [False, True], ids=['receiving', 'busy'])
def test_messages_that_come_in_pieces_arrive_whole_and_in_order(run, http2, depth, busy):
    sent = ['a' * 10, 'b' * 200, 'c' * 40_000, 'd']

    async def collect(ws):
        got = []
        while len(got) < len(sent):
            if busy:
                await asyncio.sleep(3 * TICK)
            got.append(await ws.receive())
        return got

    async def main():
        app, ends = _app(collect, listener=True)
        async with served(app, ws_queue_depth=depth) as server:
            ws = await server.websocket(http2=http2)
            for text in sent:
                for start in range(0, 14, 3):       # header and payload, a few octets a time
                    await ws.send(1, text.encode(), cut=slice(start, start + 3))
                    await asyncio.sleep(TICK / 2)
                await ws.send(1, text.encode(), cut=slice(15, None))
            assert await ends.next() == sent

    run(main())


@HTTP2
def test_read_ahead_answers_at_once(http2, monkeypatch):
    monkeypatch.setattr(deadline, 'TICK_S', 30.0)

    async def main():
        app, _ = _app(lambda ws: asyncio.sleep(60))
        async with served(app, ws_queue_depth=4) as server:
            ws = await server.websocket(http2=http2)
            await ws.send(PING, b'hi')
            assert (await _until(ws, PONG))[0] == b'hi'

    asyncio.run(main())


@LOOPS
@HTTP2
def test_a_message_larger_than_the_receive_buffer_is_read_ahead(run, http2):
    async def idle(ws):
        await asyncio.sleep(60)

    async def main():
        app, _ = _app(idle)
        heard = asyncio.Queue()

        @app.on('websocket_message')
        async def hear(event):
            heard.put_nowait(event.detail['bytes'])

        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            if http2:
                message, window = bytes(65_530), 65_535     # 8 octets of header go before it
                await ws.send(2, message, cut=slice(window))
                while (await read_h2_frame(ws.wire.reader))[::2][:2] != (8, 1):
                    pass                                    # until the stream has credit again
                await ws.send(2, message, cut=slice(window, None))
            else:
                message = bytes(300_000)
                await ws.send(2, message)
            assert await asyncio.wait_for(heard.get(), 3) == message

    run(main())


@LOOPS
@HTTP2
@pytest.mark.parametrize('waiting', [False, True], ids=['', 'waiting'])
def test_a_whole_message_does_not_wait_for_a_large_one_behind_it(run, http2, waiting):
    # The part of the large message that fills the receive buffer, and no more.
    large, part = (bytes(65_530), 65_535) if http2 else (bytes(300_000), 150_000)
    first = large if waiting else b'ready'

    async def main():
        go, got = asyncio.Event(), asyncio.Queue()

        async def serve(ws):
            await go.wait()
            async for message in ws:
                got.put_nowait(message)

        app, _ = _app(serve)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            if waiting:
                await ws.send(2, first, cut=slice(part))
                await asyncio.sleep(4 * TICK)       # it is being read
                go.set()
                await asyncio.sleep(TICK)
                await ws.send(2, first, cut=slice(part, None))
                part_2 = part - 3
            else:
                await ws.send(2, first)
                part_2 = part - 11
            await ws.send(2, large, cut=slice(part_2))
            await asyncio.sleep(4 * TICK)
            go.set()
            assert await asyncio.wait_for(got.get(), 2) == first
            await asyncio.sleep(2 * TICK)
            await ws.send(2, large, cut=slice(part_2, None))
            assert await asyncio.wait_for(got.get(), 2) == large

    run(main())


@HTTP2
@pytest.mark.parametrize('depth,unread,last', [
    (0, [b''] * 255, b''), (0, [bytes(65535)], b'x'), (8, [b''] * 8, b''),
], ids=['messages', 'octets', 'depth 8'])
def test_what_is_read_ahead_is_bounded(http2, depth, unread, last, settings):
    settings(BB_H2_INITIAL_WINDOW_SIZE=1 << 20, BB_H2_CONNECTION_WINDOW_SIZE=1 << 20)

    async def main():
        go = asyncio.Event()

        async def serve(ws):
            await go.wait()
            async for _ in ws:
                pass

        app, _ = _app(serve)
        async with served(app, ws_queue_depth=depth) as server:
            ws = await server.websocket(http2=http2)
            for message in unread:
                await ws.send(2, message)
            await ws.send(PING, b'under')
            assert (await _until(ws, PONG))[0] == b'under'
            await ws.send(2, last)
            await ws.send(PING, b'over')
            with pytest.raises(TimeoutError):
                await _until(ws, PONG, within=5 * TICK)
            go.set()
            assert (await _until(ws, PONG))[0] == b'over'

    asyncio.run(main())


# -- the liveness probe -------------------------------------------------------

@LOOPS
@HTTP2
@pytest.mark.parametrize('every', [None, 0.02], ids=['quiet', 'sending'])
@pytest.mark.parametrize('unread', [0, 1, 40, 400])
def test_a_client_that_answers_is_kept(run, http2, every, unread, settings):
    settings(BB_WS_IDLE_TIMEOUT=0.2, BB_WS_PONG_TIMEOUT=0.2)

    async def push(ws):
        while every:
            await ws.send('tick')
            await asyncio.sleep(every)
        await asyncio.sleep(60)

    async def main():
        app, _ = _app(push)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            for _ in range(unread):
                await ws.send(1, b'never read')
            probes, end = 0, time.monotonic() + 2.0
            while time.monotonic() < end:
                try:
                    kind, payload = await asyncio.wait_for(ws.recv(), 0.1)
                except TimeoutError:
                    continue
                assert kind != CLOSE, payload
                if kind == PING:
                    probes += 1
                    await ws.send(PONG, payload)
            assert probes >= 2

    run(main())


@HTTP2
def test_a_client_whose_message_waits_for_the_handler_is_kept(http2, settings):
    settings(BB_WS_IDLE_TIMEOUT=0.2, BB_WS_PONG_TIMEOUT=0.2)
    message, window = (bytes(100_000), 65535) if http2 else (bytes(8_000_000), None)

    async def serve(ws):
        await asyncio.sleep(1.5)
        return await ws.receive()

    async def main():
        app, ends = _app(serve)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            await ws.send(2, message, cut=slice(window))
            if http2:
                while (await read_h2_frame(ws.wire.reader))[0:3:2] != (8, 1):   # WINDOW_UPDATE
                    pass
                await ws.send(2, message, cut=slice(window, None))
            assert await ends.next() == message

    asyncio.run(main())


@HTTP2
@pytest.mark.parametrize('client', ['talks', 'answers with a message', 'is not asked'])
def test_no_pong_is_needed(http2, client, settings):
    settings(BB_WS_IDLE_TIMEOUT=0 if client == 'is not asked' else 0.3, BB_WS_PONG_TIMEOUT=0.2)

    async def main():
        app, _ = _app(lambda ws: asyncio.sleep(60))
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            probes, end = 0, time.monotonic() + 1.5
            while time.monotonic() < end:
                if client == 'talks':
                    await ws.send(1, b'hi')
                try:
                    kind, payload = await asyncio.wait_for(ws.recv(), 0.1)
                except TimeoutError:
                    continue
                assert kind == PING, payload
                probes += 1
                await ws.send(1, b'busy')
            assert bool(probes) is (client == 'answers with a message')

    asyncio.run(main())


@HTTP2
@pytest.mark.parametrize('form', ['object', 'raw'])
@pytest.mark.parametrize('answer', ['accept', 'refuse'])
def test_nothing_is_sent_before_the_handshake_is_answered(http2, form, answer, settings):
    settings(BB_WS_IDLE_TIMEOUT=0.1, BB_WS_PONG_TIMEOUT=0.1)

    async def main():
        app = BlackBull()

        async def slow(ws: WebSocket):
            await asyncio.sleep(0.5)
            await (ws.accept() if answer == 'accept' else ws.close())

        async def slow_raw(conn, receive, send):
            await receive()
            await asyncio.sleep(0.5)
            await send({'type': f'websocket.{"accept" if answer == "accept" else "close"}'})

        app.route(path='/ws', scheme=Scheme.websocket)(slow if form == 'object' else slow_raw)
        async with served(app) as server:
            ws = WebSocketWire(await server.wire(), http2)
            await ws.ask('/ws')
            if http2:       # the first frame of the stream is HEADERS, not DATA
                while (frame := await read_h2_frame(ws.wire.reader))[2] != 1:
                    pass
                assert frame[0] == 1
            else:
                status = b'101' if answer == 'accept' else b'403'
                assert await ws.wire.recv_exactly(12) == b'HTTP/1.1 ' + status

    asyncio.run(main())


@LOOPS
@HTTP2
@pytest.mark.parametrize('depth', [0, 8])
@pytest.mark.parametrize('handler', ['receiving', 'sending', 'busy'])
def test_a_silent_client_is_closed(run, http2, depth, handler, settings, caplog):
    settings(BB_WS_IDLE_TIMEOUT=0.2, BB_WS_PONG_TIMEOUT=0.2)

    async def handle(ws):
        if handler == 'receiving':
            async for _ in ws:
                pass
            return ws.close_code
        while handler == 'sending':
            await ws.send('tick')
            await asyncio.sleep(0.02)
        await asyncio.sleep(60)

    async def main():
        app, ends = _app(handle)
        async with served(app, ws_queue_depth=depth) as server:
            ws = await server.websocket(http2=http2)
            assert (await _until(ws, PING))[0] == b''
            code, before = await _until(ws, CLOSE)
            assert code == (1001).to_bytes(2, 'big')
            assert PING not in [kind for kind, _ in before]     # asked once
            assert await ws.recv() is None
            if handler != 'busy':
                end = await ends.next()
                assert getattr(end, 'code', end) == 1001
        assert ends.codes == [1001]

    with caplog.at_level(logging.INFO, 'blackbull'):
        run(main())
    assert len([r for r in caplog.records if 'liveness' in r.getMessage()]) == 1


@HTTP2
def test_a_silent_client_that_does_not_read_is_closed_once(http2, settings, caplog):
    settings(BB_WS_IDLE_TIMEOUT=0.2, BB_WS_PONG_TIMEOUT=0.2, BB_WRITE_TIMEOUT=2)

    async def flood(ws):
        while True:
            await ws.send(bytes(1_000_000))

    async def main():
        app, ends = _app(flood)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            tasks = len(asyncio.all_tasks())
            await asyncio.sleep(1.2)
            assert len(asyncio.all_tasks()) <= tasks + 2
            assert isinstance(await ends.next(5), WebSocketDisconnect)
            await ws.leave('eof')

    with caplog.at_level(logging.INFO, 'blackbull'):
        asyncio.run(main())
    assert len([r for r in caplog.records if 'liveness' in r.getMessage()]) == 1


# -- what a connection leaves behind ------------------------------------------

@HTTP2
@pytest.mark.parametrize('listener', [False, True], ids=['', 'listener'])
@pytest.mark.parametrize('late', ['send', 'receive'])
def test_a_socket_used_after_its_handler_keeps_nothing(http2, listener, late, caplog):
    caplog.set_level(logging.INFO, 'blackbull')     # a DEBUG record keeps the connection
    results = []

    async def hand_over(ws):
        await ws.receive()

        async def later():
            await asyncio.sleep(0.2)
            try:
                await (ws.send('late') if late == 'send' else ws.receive())
            except Exception as exc:
                results.append(type(exc))
        asyncio.get_running_loop().create_task(later())
        await asyncio.sleep(0.05)       # a PING comes while it is busy

    async def main():
        app, _ = _app(hand_over, listener=listener)
        earlier = [o for o in gc.get_objects() if issubclass(type(o), WebSocketRecipient)]
        async with served(app) as server:
            for _ in range(5):
                ws = await server.websocket(http2=http2)
                await ws.send(1, b'work')
                await ws.send(PING, b'')
                await ws.leave('eof')
            await asyncio.sleep(0.6)
            gc.collect()
            assert not [o for o in gc.get_objects() if issubclass(type(o), WebSocketRecipient)
                        and not any(o is other for other in earlier)]
        assert results == [WebSocketDisconnect] * 5

    asyncio.run(main())


@HTTP2
def test_a_connection_is_freed_without_the_garbage_collector(http2, caplog):
    caplog.set_level(logging.INFO, 'blackbull')     # a DEBUG record keeps the connection

    async def echo(ws):
        async for message in ws:
            await ws.send(message)

    async def main():
        app, ends = _app(echo)
        async with served(app) as server:
            gc.collect()
            gc.disable()
            try:
                ws = await server.websocket(http2=http2)
                await ws.send(1, b'hi')
                await ws.recv()
                await ws.leave('eof')
                await ends.next()
                await asyncio.sleep(2 * TICK)
                assert not [o for o in gc.get_objects() if issubclass(type(o), WebSocketRecipient)]
            finally:
                gc.enable()

    asyncio.run(main())


# -- a handler that does not end ----------------------------------------------

@LOOPS
@WAYS
def test_a_handler_that_ignores_the_end_is_cancelled(run, http2, how, monkeypatch, caplog):
    monkeypatch.setattr(websocket_actor, 'LEAVE_S', 0.4)

    async def deaf(ws):
        await asyncio.sleep(60)

    async def main():
        app, ends = _app(deaf)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            await ws.leave(how)
            start = time.monotonic()
            assert isinstance(await ends.next(), asyncio.CancelledError)
            assert 0.3 < time.monotonic() - start < 1.5
            if how != 'rst_stream' and not (http2 and how == 'close'):
                assert await _freed(server.server, 2.0) is not None
            assert await _still_serves(server)

    with caplog.at_level(logging.WARNING, 'blackbull'):
        run(main())
    assert ['/ws' in message for message in _ours(caplog)] == [True]


@LOOPS
@_ways('eof', 'reset', 'rst_stream')        # a CLOSE is not read before the WebSocket is open
def test_a_handler_that_has_not_accepted_when_its_client_leaves_is_cancelled(
        run, http2, how, monkeypatch, caplog):
    monkeypatch.setattr(websocket_actor, 'LEAVE_S', 0.4)

    async def main():
        app, began, ended = BlackBull(), asyncio.Event(), asyncio.Event()

        @app.route(path='/ws', scheme=Scheme.websocket)
        async def undecided(ws: WebSocket):
            began.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                ended.set()
                raise

        async with served(app) as server:
            ws = WebSocketWire(await server.wire(), http2)
            await ws.ask('/ws')
            await asyncio.wait_for(began.wait(), 3)
            await ws.leave(how)
            await asyncio.wait_for(ended.wait(), 2)
            if how != 'rst_stream':
                assert await _freed(server.server, 2.0) is not None

    with caplog.at_level(logging.WARNING, 'blackbull'):
        run(main())
    assert ['/ws' in message for message in _ours(caplog)] == [True]


@HTTP2
def test_a_handler_still_reading_what_came_before_the_end_is_not_cancelled(http2, monkeypatch):
    monkeypatch.setattr(websocket_actor, 'LEAVE_S', 0.4)
    read = []

    async def slow(ws):
        async for message in ws:
            read.append(message)
            await asyncio.sleep(0.15)
        return 'done'

    async def main():
        app, ends = _app(slow)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            for i in range(8):
                await ws.send(1, b'%d' % i)
            await ws.leave('close')
            assert await ends.next() == 'done'

    asyncio.run(main())
    assert read == [str(i) for i in range(8)]


@HTTP2
def test_a_handler_that_closed_may_go_on(http2, monkeypatch):
    monkeypatch.setattr(websocket_actor, 'LEAVE_S', 0.2)

    async def work(ws):
        await ws.close()
        await asyncio.sleep(0.8)
        return 'done'

    async def main():
        app, ends = _app(work)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            await _until(ws, CLOSE)
            await ws.leave('close')
            assert await ends.next() == 'done'

    asyncio.run(main())


# -- BB_REQUEST_TIMEOUT -------------------------------------------------------

@HTTP2
def test_the_request_timeout_ends_a_handler_that_does_not_answer(http2, settings):
    settings(BB_REQUEST_TIMEOUT=0.3)

    async def main():
        app = BlackBull()

        @app.route(path='/ws', scheme=Scheme.websocket)
        async def stuck(ws: WebSocket):
            await asyncio.sleep(60)

        async with served(app) as server:
            ws = WebSocketWire(await server.wire(), http2)
            assert await ws.open('/ws') == 408

    asyncio.run(main())


@HTTP2
def test_the_request_timeout_leaves_an_open_websocket_alone(http2, settings):
    settings(BB_REQUEST_TIMEOUT=0.2)

    async def main():
        app, ends = _app(lambda ws: ws.receive())
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            await asyncio.sleep(0.6)
            await ws.send(1, b'still here')
            assert await ends.next() == 'still here'

    asyncio.run(main())


def test_the_end_of_another_websocket_is_an_error_of_the_handler():
    errors = []

    async def main():
        app, _ = _app(lambda ws: upstream())

        async def upstream():
            raise WebSocketDisconnect(1006)

        @app.on('error')
        async def failed(event):
            errors.append(event.detail['exception'])

        async with served(app) as server:
            assert await (await server.websocket()).recv() == (CLOSE, (1011).to_bytes(2, 'big'))

    asyncio.run(main())
    assert [type(exc) for exc in errors] == [WebSocketDisconnect]


# -- HTTP/2 only --------------------------------------------------------------

def test_a_client_that_only_opens_and_resets_websockets_is_stopped():
    async def main():
        app, _ = _app(lambda ws: ws.receive())
        async with served(app) as server:
            ws = await server.websocket(http2=True)
            encoder = Encoder()
            for stream in range(3, 163, 2):
                await ws.wire.send(ws.h2_frame(1, 4, stream, encoder.encode(ws.H2_FIELDS)))
                await asyncio.sleep(0.005)
                await ws.wire.send(ws.h2_frame(3, 0, stream, (8).to_bytes(4, 'big')))
            async with asyncio.timeout(3):
                while (await read_h2_frame(ws.wire.reader))[0] != 7:
                    pass

    asyncio.run(main())


# -- under an external ASGI server --------------------------------------------

@pytest.mark.parametrize('handler', ['receiving', 'sending'])
def test_an_asgi_host_sees_an_ordinary_end(handler, caplog):
    arrive = [{'type': 'websocket.connect'}, {'type': 'websocket.disconnect', 'code': 1006}]
    sent = []

    async def handle(ws):
        while True:
            await (ws.receive() if handler == 'receiving' else ws.send('tick'))

    async def receive():
        return arrive.pop(0)

    async def send(event):
        sent.append(event)
        if len(sent) == 3:
            raise OSError       # what the ASGI specification asks of a server

    app, _ = _app(handle)
    scope = {'type': 'websocket', 'path': '/ws', 'raw_path': b'/ws', 'query_string': b'',
             'headers': [], 'subprotocols': [], 'scheme': 'ws', 'http_version': '1.1',
             'asgi': {'version': '3.0'}}
    asyncio.run(app(scope, receive, send))
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
