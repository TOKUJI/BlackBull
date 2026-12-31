"""The WebSocket handshake, and what it negotiates.  HTTP/1.1 and HTTP/2 alike."""
import asyncio
import zlib

import pytest

from blackbull import BlackBull, ClientDisconnected, WebSocket, WebSocketDisconnect
from blackbull.utils import Scheme
from tests.harness import WebSocketWire, served
from tests.integration.test_connection_close import LOOPS
from tests.integration.test_h2_send_order import Client
from tests.integration.test_websocket_disconnect import (CLOSE, HTTP2, TICK, _app,
                                                         _ways, settings)  # noqa: F401
from tests.unit.test_router import _TYPE_ERRORS

pytestmark = pytest.mark.integration

TEXT, BINARY, COMPRESSED = 1, 2, 0x40
DEFLATE = {'sec-websocket-extensions': 'permessage-deflate'}


async def _echo(ws):
    async for message in ws:
        await ws.send(message)


# -- accept -------------------------------------------------------------------

@LOOPS
@_ways('eof', 'reset', 'rst_stream')
@pytest.mark.parametrize('form', ['object', 'asgi'])
def test_accept_fails_for_a_client_that_has_left(run, http2, how, form, caplog):
    app, ended, connected = BlackBull(), asyncio.Queue(), []

    @app.on('websocket_connected')
    async def on_connected(event):
        connected.append(event)

    async def accept(first, then):
        try:
            await first()
            await asyncio.sleep(5 * TICK)
            await then()
        except BaseException as exc:
            ended.put_nowait(exc)
            raise

    if form == 'asgi':
        @app.route(path='/ws', scheme=Scheme.websocket)
        async def raw(conn, receive, send):
            await accept(receive, lambda: send({'type': 'websocket.accept'}))
    else:
        @app.route(path='/ws', scheme=Scheme.websocket)
        async def handler(ws: WebSocket):
            await accept(lambda: asyncio.sleep(0), ws.accept)

    async def main():
        async with served(app) as server:
            ws = WebSocketWire(await server.wire(), http2)
            await ws.ask('/ws')
            await asyncio.sleep(TICK)
            await ws.leave(how)
            async with asyncio.timeout(3):
                end = await ended.get()
            assert isinstance(end, WebSocketDisconnect if form == 'object' else ClientDisconnected), end
            await asyncio.sleep(2 * TICK)
        assert not connected
        assert 'ERROR' not in {r.levelname for r in caplog.records}

    run(main())


@LOOPS
def test_stop_answers_a_websocket_that_is_not_accepted_yet(run):
    app = BlackBull()

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def slow(ws: WebSocket):
        await asyncio.sleep(60)

    @app.route(path='/get')
    async def get():
        await asyncio.sleep(0.4)
        return b'whole'

    async def main():
        async with served(app) as server:
            client = Client(await server.wire(alpn=['h2']))
            await client.start('/get')
            await client.get(3, '/ws', end=False, method='CONNECT', fields=[
                (':protocol', 'websocket'), ('sec-websocket-version', '13')])
            await asyncio.sleep(0.1)
            stopping = asyncio.create_task(server.server.stop())
            await client.read(lambda: {1, 3} <= client.ends.keys())
            assert client.heads[3][':status'] == '503'
            assert (client.ends[1], bytes(client.body[1])) == ('end', b'whole')
            await stopping

    run(main())


def test_stop_answers_a_websocket_that_is_not_accepted_yet_on_http1():
    async def main():
        app = BlackBull()

        @app.route(path='/ws', scheme=Scheme.websocket)
        async def slow(ws: WebSocket):
            await asyncio.sleep(60)

        async with served(app) as server:
            ws = WebSocketWire(await server.wire(), False)
            await ws.ask('/ws')
            await asyncio.sleep(0.1)
            stopping = asyncio.create_task(server.server.stop())
            assert await ws.answered() == 503
            await stopping

    asyncio.run(main())


@HTTP2
def test_accept_headers_that_frame_a_message_are_not_sent(http2):
    app = BlackBull()

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def handler(ws: WebSocket):
        await ws.accept(headers=[(b'content-length', b'5'), (b'transfer-encoding', b'chunked'),
                                 (b'x-own', b'1')])
        await _echo(ws)

    async def main():
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            assert dict(ws.head)['x-own'] == '1'
            assert not {'content-length', 'transfer-encoding'} & dict(ws.head).keys()

    asyncio.run(main())


# -- permessage-deflate -------------------------------------------------------

@HTTP2
@pytest.mark.parametrize('offer,answer', [
    ('foo', None), ('foo,', None), (',', None), (';', None), ('x-webkit-deflate-frame,', None),
    ('foo, permessage-deflate', 'permessage-deflate'), (', permessage-deflate', 'permessage-deflate'),
    ('permessage-deflate', 'permessage-deflate'),
    *((f'permessage-deflate; server_max_window_bits={w}',
       f'permessage-deflate; server_max_window_bits={w}') for w in range(9, 16)),
])
def test_only_what_was_offered_is_accepted(http2, offer, answer):
    async def main():
        app, _ = _app(_echo)
        async with served(app) as server:
            ws = await server.websocket(http2=http2, fields={'sec-websocket-extensions': offer})
            assert dict(ws.head).get('sec-websocket-extensions') == answer

    asyncio.run(main())


@HTTP2
@pytest.mark.parametrize('takeover', [True, False])
def test_a_message_that_ends_its_deflate_stream_leaves_the_next_ones_readable(http2, takeover):
    """RFC 7692 section 7.2.3.4: BFINAL may be set; the window goes on."""
    fields = dict(DEFLATE)
    if not takeover:
        fields['sec-websocket-extensions'] += '; client_no_context_takeover'
    long = 'the text that later messages refer to ' * 20
    window = b''

    def compress(text, final=False):
        nonlocal window
        deflater = zlib.compressobj(wbits=-15, zdict=window) if window and takeover else (
            zlib.compressobj(wbits=-15))
        data = text.encode()
        window = (window + data)[-32768:]
        if final:
            return deflater.compress(data) + deflater.flush(zlib.Z_FINISH) + b'\0'
        return (deflater.compress(data) + deflater.flush(zlib.Z_SYNC_FLUSH))[:-4]

    async def main():
        app, ends = _app(_echo)
        got = []

        @app.on('websocket_message')
        async def heard(event):
            got.append(event.detail['text'])

        async with served(app) as server:
            ws = await server.websocket(http2=http2, fields=fields)
            await ws.send(COMPRESSED | TEXT, compress(long))
            await ws.send(COMPRESSED | TEXT, compress(long + '2', final=True))
            await ws.send(COMPRESSED | TEXT, compress(long + '3'))
            await ws.send(COMPRESSED | TEXT, bytes.fromhex('f348cdc9c9070000'))
            window_was = window     # noqa: F841 — "Hello" is in the server's window, too
            await ws.send(TEXT, b'plain')
            for _ in range(5):
                await ws.recv()
        assert got == [long, long + '2', long + '3', 'Hello', 'plain']

    asyncio.run(main())


@LOOPS
@HTTP2
@pytest.mark.parametrize('waits', ['cancelled', 'cancelled, one behind'])
def test_a_cancelled_send_leaves_the_later_compressed_messages_readable(run, http2, waits):
    big, text = bytes(range(256)) * 1200, 'next account 4711: ' + 'hjd25' * 40

    async def handler(ws):
        first = asyncio.create_task(ws.send(big))
        await asyncio.sleep(0)
        second = asyncio.create_task(ws.send(text))
        behind = [asyncio.create_task(ws.send(text + 'behind'))] if waits != 'cancelled' else []
        await asyncio.sleep(2 * TICK)
        second.cancel()
        await asyncio.gather(first, second, *behind, return_exceptions=True)
        for n in range(2):
            await ws.send(text + str(n))

    async def main():
        app, _ = _app(handler)
        async with served(app) as server:
            ws = await server.websocket(http2=http2, fields=DEFLATE)
            await asyncio.sleep(4 * TICK)           # the first send waits for credit
            inflater, got = zlib.decompressobj(wbits=-15), []
            while (frame := await ws.recv())[0] != CLOSE:
                got.append(inflater.decompress(frame[1] + b'\0\0\xff\xff'))
        assert got[0] == big
        assert [m.decode() for m in got[1:] if m != text.encode()] == [
            *([text + 'behind'] if waits != 'cancelled' else []), text + '0', text + '1']

    run(main())


# -- messages -----------------------------------------------------------------

@HTTP2
@pytest.mark.parametrize('method,value', [
    ('send_text', None), ('send_text', 5), ('send_text', b'x'),
    ('send_bytes', None), ('send_bytes', 5), ('send_bytes', 'x')])
def test_a_message_of_another_type_is_refused(http2, method, value):
    async def handler(ws):
        with pytest.raises(_TYPE_ERRORS):
            await getattr(ws, method)(value)
        await ws.send('next')

    async def main():
        app, _ = _app(handler)
        async with served(app) as server:
            ws = await server.websocket(http2=http2)
            assert await ws.recv() == (TEXT, b'next')

    asyncio.run(main())
