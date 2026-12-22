"""A stream that sends nothing ends once its client has left (BLA-810).

A plaintext FIN does not say whether the client left or half-closed and still
reads, so there only the connection's own state may end a native stream.
"""
import asyncio
import logging
import socket
import struct
import sys

import pytest
from hpack import Encoder

from blackbull import ASGIApp, BlackBull, EventSourceResponse, StreamingResponse
from blackbull.server import connection_protocol
from blackbull.server.listener import Listener, Unix
from tests.harness import read_h2_frame, served

pytestmark = pytest.mark.asyncio

GET = b'GET / HTTP/1.1\r\nhost: x\r\n\r\n'
linux = pytest.mark.skipif(sys.platform != 'linux', reason='asks the Linux TCP state')


@pytest.fixture(autouse=True)
def quick_keepalive(monkeypatch):
    monkeypatch.setattr(connection_protocol, 'KEEPALIVE_S', 1)


class Silent:
    """A native app whose stream sends one part and then waits."""

    def __init__(self, how: str = 'return'):
        self.released = asyncio.Event()
        self.disconnected = None
        self.events: list[str] = []
        self.app = BlackBull()

        async def parts(conn):
            try:
                yield 'first'
                await asyncio.Event().wait()
            finally:
                self.disconnected = conn.disconnected
                self.released.set()

        if how == 'return':
            @self.app.route(path='/')
            async def stream(conn):
                return StreamingResponse(parts(conn))
        elif how == 'sse':
            @self.app.route(path='/')
            async def events(conn):
                return EventSourceResponse(parts(conn))
        else:
            @self.app.route(path='/')
            async def full(conn, receive, send):
                await send(StreamingResponse(parts(conn)))

        for name in ('request_completed', 'request_disconnected'):
            @self.app.on(name, blocking=True)
            async def record(event, name=name):
                self.events.append(name)

    async def ends(self, timeout: float = 4) -> None:
        await asyncio.wait_for(self.released.wait(), timeout)
        await asyncio.sleep(0.05)
        assert self.disconnected is True
        assert self.events == ['request_disconnected']


def _linger(wire, *option) -> None:
    wire.writer.get_extra_info('socket').setsockopt(*option)


@pytest.mark.parametrize('how', ['return', 'sse', 'send'])
async def test_a_silent_tls_stream_ends_with_its_client(how, caplog):
    silent = Silent(how)
    with caplog.at_level(logging.WARNING):
        async with served(silent.app, tls=True) as server:
            wire = await server.wire()
            await wire.send(GET)
            await wire.recv_until(b'first')
            await wire.aclose()
            await silent.ends()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@linux
async def test_a_silent_plaintext_stream_ends_once_the_client_is_known_gone():
    silent = Silent()
    async with served(silent.app) as server:
        wire = await server.wire()
        await wire.send(GET)
        await wire.recv_until(b'first')
        # The client's kernel forgets the closed connection after 1 s, not 60.
        _linger(wire, socket.IPPROTO_TCP, socket.TCP_LINGER2, 1)
        await wire.aclose()
        await silent.ends(8)


@linux
async def test_a_client_reset_after_its_half_close_ends_a_silent_stream():
    silent = Silent()
    async with served(silent.app) as server:
        wire = await server.wire()
        await wire.send(GET)
        await wire.recv_until(b'first')
        wire.half_close()
        await asyncio.sleep(0.1)
        _linger(wire, socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
        await wire.aclose()
        await silent.ends()


@linux
async def test_a_silent_unix_socket_stream_ends_with_its_client(tmp_path):
    silent = Silent()
    async with served(silent.app, listeners=[Listener(Unix(str(tmp_path / 's')))]) as server:
        wire = await server.wire()
        await wire.send(GET)
        await wire.recv_until(b'first')
        await wire.aclose()
        await silent.ends()


async def test_a_half_closed_client_reads_a_quiet_stream_to_its_end():
    app = BlackBull()

    @app.route(path='/')
    async def stream(conn):
        async def parts():
            yield 'a'
            await asyncio.sleep(3.5)        # past the first keepalive probes
            yield 'b'
        return StreamingResponse(parts())

    async with served(app) as server:
        wire = await server.wire()
        await wire.send(GET)
        wire.half_close()
        assert (await wire.response()).body == b'ab'


@pytest.mark.parametrize('goaway', [False, True])
@pytest.mark.parametrize('tls', [False, True])
async def test_a_silent_http2_stream_ends_with_its_connection(tls, goaway):
    silent = Silent()
    async with served(silent.app, tls=tls) as server:
        wire = await server.wire(alpn=['h2'])
        block = Encoder().encode([(':method', 'GET'), (':scheme', 'http'),
                                  (':path', '/'), (':authority', 'x')])
        await wire.send(b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n' + bytes((0, 0, 0, 4, 0, 0, 0, 0, 0))
                        + len(block).to_bytes(3, 'big') + bytes((1, 5, 0, 0, 0, 1)) + block)
        while (await read_h2_frame(wire.reader))[3] != b'first':
            pass
        if goaway:
            await wire.send(bytes((0, 0, 8, 7)) + bytes(13))
            await asyncio.sleep(0.1)
            assert not silent.released.is_set()
        await wire.aclose()
        await silent.ends()


# --- through ASGIApp ---------------------------------------------------------

def listener(heard: list, left: asyncio.Event):
    async def foreign(scope, receive, send):
        while (await receive()).get('more_body'):
            pass
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'first', 'more_body': True})
        heard.append((await receive())['type'])
        left.set()
    return foreign


@pytest.mark.parametrize('tls', [False, True])
async def test_receive_reports_the_client_leaving_a_silent_response(tls, caplog):
    heard, left, events = [], asyncio.Event(), []
    app = ASGIApp(listener(heard, left), lifespan=False)
    for name in ('request_completed', 'request_disconnected'):
        @app.on(name, blocking=True)
        async def record(event, name=name):
            events.append(name)

    with caplog.at_level(logging.WARNING):
        async with served(app, tls=tls) as server:
            wire = await server.wire()
            await wire.send(GET)
            await wire.recv_until(b'first')
            await wire.aclose()
            await asyncio.wait_for(left.wait(), 2)
            await asyncio.sleep(0.05)
    assert heard == ['http.disconnect']
    assert events == ['request_disconnected']
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_an_asgi_app_may_still_answer_a_client_that_half_closed():
    heard = []

    async def foreign(scope, receive, send):
        await receive()
        heard.append((await receive())['type'])
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'late'})

    async with served(ASGIApp(foreign, lifespan=False)) as server:
        wire = await server.wire()
        await wire.send(GET)
        wire.half_close()
        reply = await wire.response()
    assert (reply.status, reply.body, heard) == (200, b'late', ['http.disconnect'])


async def test_a_blackbull_app_inside_asgiapp_ends_its_silent_stream():
    silent = Silent()
    async with served(ASGIApp(silent.app, lifespan=False), tls=True) as server:
        wire = await server.wire()
        await wire.send(GET)
        await wire.recv_until(b'first')
        await wire.aclose()
        await asyncio.wait_for(silent.released.wait(), 2)


async def test_a_pipelined_request_waits_out_a_listening_app():
    listeners = []

    async def foreign(scope, receive, send):
        await receive()
        listeners.append(asyncio.ensure_future(receive()))
        await asyncio.sleep(0.05)
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': scope['path'].encode()})

    async with served(ASGIApp(foreign, lifespan=False)) as server:
        wire = await server.wire()
        await wire.send(b''.join(b'GET /%d HTTP/1.1\r\nhost: x\r\n\r\n' % n for n in range(3)))
        bodies = [(await wire.response()).body for _ in range(3)]
        assert not any(task.done() and task.exception() for task in listeners)
    assert bodies == [b'/0', b'/1', b'/2']


async def test_giving_up_on_a_half_closed_client_keeps_pipelined_answers_in_step():
    async def foreign(scope, receive, send):
        await receive()
        if scope['path'] == '/first':
            assert (await receive())['type'] == 'http.disconnect'
            return
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'second'})

    async with served(ASGIApp(foreign, lifespan=False)) as server:
        wire = await server.wire()
        await wire.send(b'GET /first HTTP/1.1\r\nhost: x\r\n\r\nGET /second HTTP/1.1\r\nhost: x\r\n\r\n')
        wire.half_close()
        assert (await wire.response()).status == 500
        assert (await wire.response()).body == b'second'
