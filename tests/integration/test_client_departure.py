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

from blackbull import (
    ASGIApp, BlackBull, ClientDisconnected, EventSourceResponse, StreamingResponse)
from blackbull.grpc import GrpcServiceRegistry
from blackbull.server import connection_protocol
from blackbull.server.listener import Listener, Unix
from tests.harness import read_h2_frame, served

pytestmark = pytest.mark.asyncio

GET = b'GET / HTTP/1.1\r\nhost: x\r\n\r\n'
linux = pytest.mark.skipif(sys.platform != 'linux', reason='asks the Linux TCP state')
PLAINTEXT_AND_TLS = [pytest.param(False, marks=linux), True]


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


PREFACE = b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n'


def frame(kind: int, flags: int, stream: int, payload: bytes = b'') -> bytes:
    return (len(payload).to_bytes(3, 'big') + bytes((kind, flags))
            + stream.to_bytes(4, 'big') + payload)


def headers(flags: int, *fields: tuple[str, str], path: str = '/') -> bytes:
    return frame(1, flags, 1, Encoder().encode(
        [*fields[:1], (':scheme', 'http'), (':path', path), (':authority', 'x'), *fields[1:]]))


def _linger(wire, *option) -> None:
    wire.writer.get_extra_info('socket').setsockopt(*option)


async def leave(wire, tls: bool) -> None:
    if not tls:
        # The client's kernel forgets the closed connection after 1 s, not 60.
        _linger(wire, socket.IPPROTO_TCP, socket.TCP_LINGER2, 1)
    await wire.aclose()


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
        await leave(wire, tls=False)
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
@pytest.mark.parametrize('tls', PLAINTEXT_AND_TLS)
async def test_a_silent_http2_stream_ends_with_its_connection(tls, goaway):
    silent = Silent()
    async with served(silent.app, tls=tls) as server:
        wire = await server.wire(alpn=['h2'])
        await wire.send(PREFACE + frame(4, 0, 0) + headers(5, (':method', 'GET')))
        while (await read_h2_frame(wire.reader))[3] != b'first':
            pass
        if goaway:
            await wire.send(frame(7, 0, 0, bytes(8)))
            await asyncio.sleep(0.1)
            assert not silent.released.is_set()
        await leave(wire, tls)
        await silent.ends(8)


async def test_http2_eof_after_an_early_response_keeps_it_completed():
    app = BlackBull()
    result = asyncio.get_running_loop().create_future()

    @app.route(path='/', methods=['POST'])
    async def early(conn, receive, send):
        await send(b'ok')
        await receive()
        result.set_result(conn.disconnected)

    async with served(app) as server:
        wire = await server.wire(alpn=['h2'])
        await wire.send(PREFACE + frame(4, 0, 0) + headers(4, (':method', 'POST')))
        while (await read_h2_frame(wire.reader))[3] != b'ok':
            pass
        wire.half_close()
        assert await asyncio.wait_for(result, 2) is False


@pytest.mark.parametrize('late', [False, True])
async def test_http2_reset_releases_an_asgi_listener_during_cleanup(late):
    heard = asyncio.get_running_loop().create_future()

    async def foreign(scope, receive, send):
        await receive()
        listener = None if late else asyncio.create_task(receive())
        try:
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': b'a', 'more_body': True})
            await asyncio.Event().wait()
        finally:
            event = await asyncio.wait_for(listener or receive(), 1)
            heard.set_result(event['type'])

    async with served(ASGIApp(foreign, lifespan=False)) as server:
        wire = await server.wire(alpn=['h2'])
        await wire.send(PREFACE + frame(4, 0, 0) + headers(5, (':method', 'GET')))
        while (await read_h2_frame(wire.reader))[3] != b'a':
            pass
        await wire.send(frame(3, 0, 1, (8).to_bytes(4, 'big')))
        assert await asyncio.wait_for(heard, 2) == 'http.disconnect'


async def test_a_clients_goaway_ends_no_open_http2_stream():
    """RFC 9113 §6.8: credit and content still count, and nothing new is opened."""
    app, events = BlackBull(), []

    @app.route(path='/', methods=['POST'])
    async def answer(conn, receive, send):
        body = await conn.body()
        await send({'type': 'http.response.push', 'path': '/pushed', 'headers': []})
        await send(body * 50_000)

    for name in ('request_completed', 'request_disconnected'):
        @app.on(name, blocking=True)
        async def record(event, name=name):
            events.append(name)

    async with served(app) as server:
        wire = await server.wire(alpn=['h2'])
        await wire.send(PREFACE + frame(4, 0, 0) + headers(4, (':method', 'POST'))
                        + frame(0, 0, 1, b'ab') + frame(7, 0, 0, bytes(8)))
        while (await read_h2_frame(wire.reader))[0] != 7:
            pass
        late = Encoder().encode([(':method', 'GET'), (':scheme', 'http'), (':path', '/'),
                                 (':authority', 'x')])
        await wire.send(frame(1, 5, 3, late) + frame(0, 1, 1, b'cd'))
        body, others = b'', []
        with pytest.raises(asyncio.IncompleteReadError):        # the end of the connection
            while True:
                kind, flags, stream_id, payload = await read_h2_frame(wire.reader)
                if (kind, stream_id) != (0, 1):
                    others.append((kind, stream_id, payload[-1:]))
                elif payload:
                    body += payload
                    credit = len(payload).to_bytes(4, 'big')
                    await wire.send(frame(8, 0, 0, credit) + frame(8, 0, 1, credit))
    assert body == b'abcd' * 50_000
    assert (3, 3, b'\x07') in others                    # REFUSED_STREAM
    assert 5 not in {kind for kind, *_ in others}       # no PUSH_PROMISE
    assert events == ['request_completed']


async def test_a_request_behind_the_clients_goaway_is_not_served():
    app, served_paths = BlackBull(), []

    @app.route(path='/')
    async def answer(conn, receive, send):
        served_paths.append(conn.path)
        await send(b'')

    async with served(app) as server:
        wire = await server.wire(alpn=['h2'])
        await wire.send(PREFACE + frame(4, 0, 0) + frame(7, 0, 0, bytes(8))
                        + headers(5, (':method', 'GET')))
        kinds = []
        with pytest.raises(asyncio.IncompleteReadError):        # the end of the connection
            while True:
                kinds.append((await read_h2_frame(wire.reader))[0])
    assert 1 not in kinds and kinds[-1] == 7
    assert not served_paths


@pytest.mark.parametrize('how', ['close', 'half-close', 'goaway'])
async def test_an_http2_response_that_waits_for_credit_ends_with_its_connection(how, caplog):
    app, events = BlackBull(), []

    @app.route(path='/')
    async def big(conn, receive, send):
        with pytest.raises(ClientDisconnected):
            await send(bytes(1_000_000))

    for name in ('request_completed', 'request_disconnected', 'error'):
        @app.on(name, blocking=True)
        async def record(event, name=name):
            events.append(name)

    with caplog.at_level(logging.WARNING):
        async with served(app) as server:
            wire = await server.wire(alpn=['h2'])
            await wire.send(PREFACE + frame(4, 0, 0) + headers(5, (':method', 'GET')))
            left = 65535
            while left:
                kind, _, _, payload = await read_h2_frame(wire.reader)
                left -= len(payload) if kind == 0 else 0
            if how == 'goaway':
                await wire.send(frame(7, 0, 0, bytes(8)))
            if how == 'close':
                await wire.aclose()
            else:               # a close could reset the connection: the answer is unread
                wire.half_close()
            async with asyncio.timeout(2):
                while not events:
                    await asyncio.sleep(0.01)
    assert events == ['request_disconnected']
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize('goaway', [False, True])
async def test_http2_half_close_keeps_an_asgi_listener_waiting(goaway):
    async def foreign(scope, receive, send):
        await receive()
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'a', 'more_body': True})
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(receive(), 0.3)
        await send({'type': 'http.response.body', 'body': b'b'})

    async with served(ASGIApp(foreign, lifespan=False)) as server:
        wire = await server.wire(alpn=['h2'])
        await wire.send(PREFACE + frame(4, 0, 0) + headers(5, (':method', 'GET')))
        while (await read_h2_frame(wire.reader))[3] != b'a':
            pass
        if goaway:
            await wire.send(frame(7, 0, 0, bytes(8)))
        wire.half_close()
        while True:
            kind, flags, sid, data = await read_h2_frame(wire.reader)
            if sid == 1:
                assert (kind, flags, data) == (0, 1, b'b')
                break


@pytest.mark.parametrize('goaway', [False, True])
@pytest.mark.parametrize('path', ['/', '/t.S/Watch'], ids=['http', 'grpc'])
async def test_a_half_closed_http2_client_reads_a_quiet_stream_to_its_end(path, goaway):
    app, registry = BlackBull(), GrpcServiceRegistry()

    async def parts(*_):
        yield b'a'
        await asyncio.sleep(3.5)        # past the first keepalive probes
        yield b'b'

    registry.method('/t.S/Watch')(parts)
    app.enable_grpc(registry)

    @app.route(path='/')
    async def stream():
        return StreamingResponse(parts())

    fields = [(':method', 'GET')] if path == '/' else [
        (':method', 'POST'), ('content-type', 'application/grpc'), ('te', 'trailers')]
    async with served(app) as server:
        wire = await server.wire(alpn=['h2'])
        await wire.send(PREFACE + frame(4, 0, 0) + headers(4, *fields, path=path)
                        + frame(0, 1, 1, b'' if path == '/' else bytes(5)))
        body, flags = b'', 0
        while not flags & 1:
            kind, flags, stream_id, payload = await read_h2_frame(wire.reader)
            if stream_id != 1:
                flags = 0
            elif kind == 0:
                body += payload
                if payload[-1:] == b'a':
                    await wire.send(frame(7, 0, 0, bytes(8)) if goaway else b'')
                    wire.half_close()
        assert body.endswith(b'b')


@pytest.mark.parametrize('window', [65535, 0], ids=['waiting', 'send-blocked'])
@pytest.mark.parametrize('tls', PLAINTEXT_AND_TLS)
async def test_a_silent_grpc_stream_ends_with_its_connection(tls, window):
    yielded, released = asyncio.Event(), asyncio.Event()
    registry = GrpcServiceRegistry()

    @registry.method('/t.S/Watch')
    async def watch(request, context):
        try:
            yield b'first'
            yielded.set()
            await asyncio.Event().wait()
        finally:
            released.set()

    app = BlackBull()
    app.enable_grpc(registry)
    async with served(app, tls=tls) as server:
        wire = await server.wire(alpn=['h2'])
        await wire.send(PREFACE + frame(4, 0, 0, b'\0\4' + window.to_bytes(4, 'big'))
                        + headers(4, (':method', 'POST'), ('content-type', 'application/grpc'),
                                  ('te', 'trailers'), path='/t.S/Watch')
                        + frame(0, 1, 1, bytes(5)))
        await asyncio.wait_for(yielded.wait(), 2)
        await asyncio.sleep(0.1)
        await leave(wire, tls)
        await asyncio.wait_for(released.wait(), 8)


# --- through ASGIApp ---------------------------------------------------------

def _hosted(app, shape):
    """*app* served directly, mounted in a BlackBull host, or with that host
    itself inside an ASGIApp."""
    if shape == 'direct':
        return ASGIApp(app, lifespan=False)
    host = BlackBull()
    host.mount('/', ASGIApp(app, mounted=True, lifespan=False))
    return host if shape == 'mounted' else ASGIApp(host, lifespan=False)


@pytest.mark.parametrize('shape', ['direct', 'mounted', 'wrapped'])
@pytest.mark.parametrize('tls', PLAINTEXT_AND_TLS)
@pytest.mark.parametrize('h2', [False, True], ids=['h1', 'h2'])
async def test_receive_reports_the_client_leaving_a_silent_response(shape, tls, h2, caplog):
    heard, left, events = [], asyncio.Event(), []

    async def foreign(scope, receive, send):
        await receive()
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'first', 'more_body': True})
        heard.append((await receive())['type'])
        left.set()

    app = _hosted(foreign, shape)
    for name in ('request_completed', 'request_disconnected'):
        @app.on(name, blocking=True)
        async def record(event, name=name):
            events.append(name)

    with caplog.at_level(logging.WARNING):
        async with served(app, tls=tls) as server:
            wire = await server.wire(alpn=['h2'] if h2 else None)
            if h2:
                await wire.send(PREFACE + frame(4, 0, 0) + headers(5, (':method', 'GET')))
            else:
                await wire.send(GET)
            await wire.recv_until(b'first')
            await leave(wire, tls)
            await asyncio.wait_for(left.wait(), 2 if tls else 8)
            await asyncio.sleep(0.05)
    assert heard == ['http.disconnect']
    assert events == ['request_disconnected']
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize('shape', ['direct', 'mounted', 'wrapped'])
async def test_a_half_closed_client_reads_a_stream_that_stops_on_disconnect(shape):
    """What Starlette does: the first of the stream and the listener to end
    cancels the other."""
    async def foreign(scope, receive, send):
        await receive()

        async def stream():
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': b'a', 'more_body': True})
            await asyncio.sleep(0.3)
            await send({'type': 'http.response.body', 'body': b'b', 'more_body': True})
            await send({'type': 'http.response.body', 'body': b''})

        tasks = [asyncio.ensure_future(stream()), asyncio.ensure_future(receive())]
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()

    async with served(_hosted(foreign, shape)) as server:
        wire = await server.wire()
        await wire.send(GET)
        wire.half_close()
        assert (await wire.response()).body == b'ab'


async def test_leaving_after_the_whole_response_is_not_a_disconnect():
    """Starlette runs background tasks inside the app call, after the body."""
    events, finished = [], asyncio.Event()

    async def foreign(scope, receive, send):
        await receive()
        listener = asyncio.ensure_future(receive())
        await asyncio.sleep(0)
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'ok'})
        await listener
        await asyncio.sleep(0.3)
        finished.set()

    app = ASGIApp(foreign, lifespan=False)
    for name in ('request_completed', 'request_disconnected'):
        @app.on(name, blocking=True)
        async def record(event, name=name):
            events.append(name)

    async with served(app, tls=True) as server:
        wire = await server.wire()
        await wire.send(GET)
        assert (await wire.response()).body == b'ok'
        await wire.aclose()
        await asyncio.wait_for(finished.wait(), 2)
        await asyncio.sleep(0.05)
    assert events == ['request_completed']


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
