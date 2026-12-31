"""How a WebSocket is closed: one CLOSE from each side, nothing behind it, and one
code that every side reports.  HTTP/1.1 and HTTP/2 alike.
"""
import asyncio
import logging
import time

import pytest

from blackbull import BlackBull, WebSocket, WebSocketDisconnect
from blackbull.client import WebSocketClient
from blackbull.utils import Scheme
from tests.harness import WebSocketWire, served
from tests.integration.test_connection_close import LOOPS, _freed
from tests.integration.test_websocket_disconnect import (CLOSE, HTTP2, PING, PONG, TICK, _app, _until,
                                                         settings)  # noqa: F401
from tests.unit.test_router import _TYPE_ERRORS

pytestmark = pytest.mark.integration

TEXT, BINARY, COMPRESSED = 1, 2, 0x40


def _code(code, reason=''):
    return code.to_bytes(2, 'big') + reason.encode()


@pytest.fixture
def close_timeout(settings):  # noqa: F811
    def set_to(seconds):
        settings(BB_WS_CLOSE_TIMEOUT=seconds)
    set_to(5)
    return set_to


async def _over(ws, within=3.0):
    """Seconds until the server ended the session, with nothing more sent."""
    start = time.monotonic()
    async with asyncio.timeout(within):
        assert await ws.recv() is None
    return time.monotonic() - start


# -- the code -----------------------------------------------------------------

async def _returns(ws):
    await ws.send('last words')


async def _fails(ws):
    raise LookupError('boom')


def _closes(code, then=None):
    async def handler(ws):
        await ws.close(code)
        if then == 'waits':
            await asyncio.sleep(3 * TICK)
        elif then == 'receives':
            with pytest.raises(WebSocketDisconnect):
                await ws.receive()
    return handler


HANDLERS = pytest.mark.parametrize('handler,sent', [
    (_returns, 1000), (_fails, 1011), (_closes(1000), 1000), (_closes(4001), 4001),
    (_closes(4001, 'waits'), 4001), (_closes(4001, 'receives'), 4001),
], ids=['returns', 'fails', 'closes 1000', 'closes 4001', 'closes, waits', 'closes, receives'])


@LOOPS
@HTTP2
@HANDLERS
@pytest.mark.parametrize('answer', ['the same', 1000, 'eof', 'nothing'])
def test_one_code_is_sent_and_reported(run, http2, handler, sent, answer, close_timeout, caplog):
    """The client's code, else the one the server sent (RFC 6455 section 7.1.5)."""
    close_timeout(0.3)

    async def main():
        app, ends = _app(handler)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            assert (await _until(ws, CLOSE))[0] == _code(sent)
            if answer == 'eof':
                await ws.wire.aclose()
            elif answer != 'nothing':
                await ws.send(CLOSE, _code(sent if answer == 'the same' else answer))
            if answer != 'eof':
                await _over(ws)
            async with asyncio.timeout(3):
                while not ends.codes:
                    await asyncio.sleep(0.01)
        code = answer if isinstance(answer, int) else sent
        assert ends.codes == [code]
        assert [r.getMessage().split('"')[2].split()[:2] for r in caplog.records
                if r.name == 'blackbull.access'] == [['200' if http2 else '101', f'close={code}']]

    with caplog.at_level(logging.INFO, 'blackbull.access'):
        run(main())


@HTTP2
@pytest.mark.parametrize('payload,code,reason', [
    (_code(1000, 'bye'), 1000, 'bye'), (_code(4002, 'grüße'), 4002, 'grüße'),
    (_code(4002), 4002, None), (b'', 1005, None)], ids=['bye', 'utf-8', 'no reason', 'no code'])
@pytest.mark.parametrize('form', ['object', 'asgi', 'unread'])
def test_the_client_s_code_and_reason_reach_the_application(http2, payload, code, reason, form):
    app, seen, events = BlackBull(), [], []

    @app.on('websocket_disconnected')
    async def disconnected(event):
        events.append((event.detail['code'], event.detail['reason']))

    if form == 'asgi':
        @app.route(path='/ws', scheme=Scheme.websocket)
        async def raw(conn, receive, send):
            await receive()
            await send({'type': 'websocket.accept'})
            event = await receive()
            seen.append((event['code'], event.get('reason')))
    else:
        @app.route(path='/ws', scheme=Scheme.websocket)
        async def handler(ws: WebSocket):
            await ws.accept()
            if form == 'unread':
                return await asyncio.sleep(5 * TICK)
            with pytest.raises(WebSocketDisconnect) as end:
                await ws.receive()
            assert (end.value.code, end.value.reason) == (ws.close_code, ws.close_reason)
            seen.append((ws.close_code, ws.close_reason))

    async def main():
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            await ws.send(CLOSE, payload)
            answered, before = await _until(ws, CLOSE)
            assert (answered, before) == (payload[:2], [])
            await _over(ws)
            async with asyncio.timeout(3):
                while not events:
                    await asyncio.sleep(0.01)
        assert events == [(code, reason)] and seen == ([] if form == 'unread' else events)

    asyncio.run(main())


@HTTP2
def test_a_reason_is_sent(http2, close_timeout):
    async def handler(ws):
        await ws.close(4000, 'grüße' + 'x' * 116)       # 123 octets, the most that fit

    async def main():
        app, _ = _app(handler)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            assert await ws.recv(complete=True) == (CLOSE, _code(4000, 'grüße' + 'x' * 116))

    asyncio.run(main())


BAD = pytest.mark.parametrize('code,reason', [
    *((code, '') for code in (-1, 0, 999, 1004, 1005, 1006, 1015, 1016, 2999, 5000, 70_000)),
    (1000, 'x' * 124), (1000, 'é' * 62)])


@HTTP2
@BAD
@pytest.mark.parametrize('form', ['object', 'asgi'])
def test_what_cannot_be_sent_is_refused_and_the_websocket_can_still_be_closed(http2, code, reason, form):
    async def handler(ws):
        with pytest.raises(ValueError):
            await ws.close(code, reason)
        await ws.send('open')
        await ws.close(4000)

    async def raw(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})
        with pytest.raises(ValueError):
            await send({'type': 'websocket.close', 'code': code, 'reason': reason})
        await send({'type': 'websocket.send', 'text': 'open'})
        await send({'type': 'websocket.close', 'code': 4000})

    async def main():
        app = raw if form == 'asgi' else _app(handler)[0]
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            assert [await ws.recv(), await ws.recv()] == [(TEXT, b'open'), (CLOSE, _code(4000))]

    asyncio.run(main())


@HTTP2
def test_a_code_that_is_no_number_is_refused(http2):
    async def handler(ws):
        with pytest.raises(_TYPE_ERRORS):
            await ws.close('1000')

    async def main():
        app, ends = _app(handler)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            assert await ws.recv() == (CLOSE, _code(1000))      # the handler returned
            assert await ends.next() is None

    asyncio.run(main())


# -- nothing behind it --------------------------------------------------------

@HTTP2
@pytest.mark.parametrize('first', ['the server', 'the client'])
def test_nothing_is_sent_behind_a_close(http2, first, close_timeout):
    raised = []

    async def app(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})
        if first == 'the server':
            await send({'type': 'websocket.close', 'code': 4000})
        else:
            assert (await receive())['type'] == 'websocket.disconnect'
        for _ in range(3):
            try:
                await send({'type': 'websocket.send', 'text': 'late'})
            except Exception as exc:
                raised.append(exc)
            await send({'type': 'websocket.close', 'code': 4001})

    async def main():
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            if first == 'the client':
                await ws.send(CLOSE, _code(4000))
            assert await ws.recv() == (CLOSE, _code(4000))
            if first == 'the server':
                await ws.send(PING, b'hi')
                await ws.send(CLOSE, _code(4000))
            await _over(ws)
        assert len(raised) == 3

    asyncio.run(main())


@LOOPS
@HTTP2
def test_a_client_that_closes_is_let_go_though_the_handler_goes_on(run, http2):
    async def ticker(ws):
        while True:
            await asyncio.sleep(0.4)
            await ws.send('tick')

    async def main():
        app, ends = _app(ticker)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            await ws.send(CLOSE, _code(1000))
            assert await ws.recv() == (CLOSE, _code(1000))
            assert await _over(ws) < 0.3
            assert isinstance(await ends.next(), WebSocketDisconnect)

    run(main())


# -- the end of the connection ------------------------------------------------

@LOOPS
@HTTP2
def test_the_connection_stays_until_the_client_has_answered(run, http2, close_timeout):
    """A client that meets the end first can lose what came before (RFC 6455 section 1.4)."""
    async def main():
        app, ends = _app(_returns)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            assert [await ws.recv(), await ws.recv()] == [(TEXT, b'last words'), (CLOSE, _code(1000))]
            for _ in range(5):
                await ws.send(BINARY, bytes(10_000))        # sent before it could know
            with pytest.raises(TimeoutError):
                await _over(ws, 0.5)
            assert not ends.codes
            await ws.send(CLOSE, _code(1000))
            assert await _over(ws) < 0.5
            assert ends.codes == [1000]

    run(main())


@LOOPS
@HTTP2
@pytest.mark.parametrize('client', ['silent', 'answers pings', 'sends'])
@pytest.mark.parametrize('waits', [False, True], ids=['closes', 'closes while it receives'])
@pytest.mark.parametrize('depth', [0, 4])
def test_a_client_that_does_not_answer_a_close_is_not_waited_for(
        run, http2, client, waits, depth, close_timeout, settings):  # noqa: F811
    settings(BB_WS_IDLE_TIMEOUT=0.2, BB_WS_PONG_TIMEOUT=30)
    close_timeout(0.6)

    async def handler(ws):
        if not waits:
            return await ws.close(4000)
        reading = asyncio.create_task(_collect(ws))
        await asyncio.sleep(TICK)
        await ws.close(4000)
        return await reading

    async def _collect(ws):
        try:
            while True:
                await ws.receive()
        except WebSocketDisconnect as exc:
            return exc.code

    async def main():
        app, ends = _app(handler)
        async with served(app, ws_queue_depth=depth) as server:
            ws = await server.websocket(http2=http2)
            assert await ws.recv() == (CLOSE, _code(4000))
            start = time.monotonic()

            async def talk():
                while client == 'sends':
                    await ws.send(TEXT, b'more')
                    await asyncio.sleep(0.05)

            talking = asyncio.create_task(talk())
            while (frame := await ws.recv()) is not None:
                assert frame[0] == PING
                if client == 'answers pings':
                    await ws.send(PONG)
            assert 0.3 < time.monotonic() - start < 1.5
            talking.cancel()
            await asyncio.gather(talking, return_exceptions=True)
            assert await ends.next() == (4000 if waits else None)
            if not http2:
                await ws.wire.aclose()
                assert await _freed(server.server, 2) is not None
        assert ends.codes == [4000]

    run(main())


@LOOPS
@HTTP2
def test_the_wait_for_an_answer_begins_once_the_close_is_out(run, http2, close_timeout):
    close_timeout(0.3)

    async def handler(ws):
        for _ in range(8):
            await ws.send(bytes(1_000_000))

    async def main():
        app, ends = _app(handler)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            for _ in range(8):
                assert await ws.recv() == (BINARY, bytes(1_000_000))
                await asyncio.sleep(0.1)            # 0.8 s in all
            assert await ws.recv() == (CLOSE, _code(1000))
            await ws.send(CLOSE, _code(1000, 'read it all'))
            await _over(ws)
        assert ends.codes == [1000]

    run(main())


def test_a_close_timeout_of_zero_does_not_wait(close_timeout):
    close_timeout(0)

    async def main():
        app, _ = _app(_returns)
        async with served(app) as server:
            ws = await server.websocket()
            await _until(ws, CLOSE)
            assert await _over(ws) < 0.3

    asyncio.run(main())


@LOOPS
@pytest.mark.parametrize('depth', [0, 4])
def test_receive_learns_of_a_close_whose_answer_cannot_be_written(run, depth):
    async def handler(ws):
        await ws.send(bytes(65_531))        # with its header, all the credit there is
        start = time.monotonic()
        with pytest.raises(WebSocketDisconnect) as end:
            await ws.receive()
        return end.value.code, time.monotonic() - start

    async def main():
        app, ends = _app(handler)
        async with served(app, ws_queue_depth=depth) as server:
            ws = WebSocketWire(await server.wire(), True)
            assert await ws.open('/ws') == 200
            await asyncio.sleep(3 * TICK)
            await ws.send(CLOSE, _code(4001))
            code, after = await ends.next()
            assert code == 4001 and after < 1
            assert (await _until(ws, CLOSE))[0] == _code(4001)      # once there is credit

    run(main())


@LOOPS
@HTTP2
@pytest.mark.parametrize('stops', ['while the handler runs', 'while the close waits'])
def test_a_client_of_a_stopping_server_has_a_moment_to_answer(run, http2, stops):
    async def handler(ws):
        if stops == 'while the handler runs':
            await asyncio.sleep(60)
        await ws.send(bytes(65_531))        # with its header, all the credit there is on HTTP/2

    async def main():
        app, ends = _app(handler)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            await asyncio.sleep(0.2)
            stopping = asyncio.create_task(server.server.stop())
            await asyncio.sleep(0.1)
            assert (await _until(ws, CLOSE))[0] == _code(1001 if stops == 'while the handler runs' else 1000)
            assert 0.5 < await _over(ws) < 2
            await ws.wire.aclose()
            await stopping

    run(main())


@LOOPS
@HTTP2
def test_stop_does_not_wait_long_for_a_client_that_does_not_answer(run, http2):
    async def idle(ws):
        await asyncio.sleep(60)

    async def main():
        app, ends = _app(idle)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            stopping = asyncio.create_task(server.server.stop())
            assert (await _until(ws, CLOSE))[0] == _code(1001)
            async with asyncio.timeout(4):
                await stopping
            assert ends.codes == [1001]

    run(main())


# -- the client ---------------------------------------------------------------

@BAD
def test_the_client_refuses_what_cannot_be_sent(code, reason):
    async def handler(ws):
        return await ws.receive()

    async def main():
        app, ends = _app(handler)
        async with served(app) as server, WebSocketClient('127.0.0.1', server.server.port) as client:
            session = await client.connect('/ws')
            if reason == '':
                with pytest.raises(ValueError):
                    await session.close(code)
            with pytest.raises(ValueError):
                await session.ping(bytes(126))
            await session.send('open')
            assert await ends.next() == 'open'
            await session.close()

    asyncio.run(main())


@pytest.mark.parametrize('code,reason', [(4000, 'done'), (1000, None)])
def test_the_client_reports_the_server_s_code_and_reason(code, reason):
    async def handler(ws):
        await ws.close(code, reason)

    async def main():
        app, _ = _app(handler)
        async with served(app) as server, WebSocketClient('127.0.0.1', server.server.port) as client:
            session = await client.connect('/ws')
            with pytest.raises(WebSocketDisconnect) as end:
                await session.receive()
            assert (end.value.code, end.value.reason) == (code, reason)

    asyncio.run(main())
