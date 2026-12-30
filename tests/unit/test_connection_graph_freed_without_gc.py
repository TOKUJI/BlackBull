"""A finished connection is freed by reference counting, not by the cyclic GC.

Checked in a subprocess with the GC disabled: the test harness's own frames
would otherwise keep the objects under test alive.
"""
import asyncio
import itertools
import socket
import struct
import subprocess
import sys
import textwrap

import pytest
from hpack import Encoder

from blackbull import BlackBull
from tests.conformance.http2._harness import h2_connect, h2_section
from tests.harness import read_h2_frame, served

_PROBE = textwrap.dedent('''
    import asyncio, gc, logging, socket, struct, sys
    from blackbull import ASGIApp, BlackBull, Response
    from blackbull.grpc import GrpcServiceRegistry
    from blackbull.native import NativeResponse
    from blackbull.utils import Scheme
    from tests.harness import WebSocketWire, served
    from tests.integration.test_h2_send_order import Client

    protocol, close, when = sys.argv[1:4]
    logging.disable(logging.CRITICAL)
    WINDOW = (1 << 31) - 1
    app = BlackBull()
    registry = GrpcServiceRegistry()
    app.enable_grpc(registry)

    @registry.method('/s.S/M')
    async def method(request, context):
        raise RuntimeError

    if when == 'cut':
        @app.use
        async def failing(conn, receive, send, call_next):
            await send(NativeResponse(status=200, header=[], body=b'part', more_body=True))
            raise RuntimeError

    @app.route(path='/', methods=['POST'])
    async def root(conn, receive, send):
        if when == 'failed':
            raise RuntimeError
        await conn.body()
        if when == 'waited':        # for the client to leave
            waiting = asyncio.create_task(receive())
            await asyncio.sleep(0.01)
        await send(Response(b'x' * (16 << 20) if when == 'during' else b'ok'))

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def echo(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})
        event = await receive()
        await send({'type': 'websocket.send', 'text': event['text']})
        if when == 'failed':
            raise RuntimeError

    async def foreign(scope, receive, send):
        if scope['type'] == 'websocket':
            return await echo(None, receive, send)
        await receive()
        if when != 'failed':
            await send({'type': 'http.response.start', 'status': 200})
            await send({'type': 'http.response.body', 'body': b'part', 'more_body': when == 'cut'})
        if when != 'after':
            raise RuntimeError

    path = '/m' if protocol.startswith('mounted') else '/'
    if protocol.startswith('asgi'):
        app, protocol = ASGIApp(foreign, lifespan=False), protocol.removeprefix('asgi ')
    elif protocol.startswith('mounted'):
        app.mount('/m', ASGIApp(foreign, lifespan=False, mounted=True))
        protocol = protocol.removeprefix('mounted ')

    async def one(server):
        wire = await server.wire()
        sock = wire.writer.get_extra_info('socket')
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        if protocol == 'http1':
            await wire.send(f'POST {path} HTTP/1.1\\r\\nHost: x\\r\\nContent-Length: 2\\r\\n\\r\\nhi'.encode())
            await (wire.recv_exactly(30000) if when == 'during' else
                   wire.recv_all() if when == 'cut' else wire.response())
        elif protocol == 'ws':
            ws = WebSocketWire(wire, False)
            assert await ws.open('/ws') == 101
            await ws.send(1, b'ok')
            assert await ws.recv() == (1, b'ok')
        else:
            client = Client(wire)
            await client.start(window=WINDOW)
            await client.allow(0, WINDOW - 65535)
            if protocol == 'grpc':
                await client.post(1, '/s.S/M', bytes(5), fields=[('content-type', 'application/grpc')])
            else:
                await client.post(1, path, b'hi')
            await client.read(lambda: 1 in client.ends
                              or when == 'during' and len(client.body.get(1, b'')) > 30000)
        if when != 'during':
            await asyncio.sleep(0.05)
        if close == 'rst':
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
            wire.writer.transport.abort()
        else:
            wire.writer.close()
        await asyncio.sleep(0.3)

    async def main():
        async with served(app) as server:
            await one(server)
            gc.collect()
            gc.disable()
            gc.set_debug(gc.DEBUG_SAVEALL)
            await one(server)
            gc.collect()
            left = sorted({
                type(o).__qualname__ if type(o).__module__.startswith('blackbull')
                else f'frame {o.f_code.co_qualname}'
                for o in gc.garbage
                if type(o).__module__.startswith('blackbull')
                or (type(o).__name__ == 'frame' and '/blackbull/' in o.f_code.co_filename)})
            gc.set_debug(0)
            gc.garbage.clear()
            gc.enable()
        print(left)
        sys.exit(1 if left else 0)

    asyncio.run(main())
''')


@pytest.mark.parametrize('protocol,when', [
    ('http1', 'after'), ('http1', 'during'), ('http2', 'after'), ('http2', 'during'),
    ('http1', 'waited'), ('http2', 'waited'), ('http1', 'cut'), ('http2', 'cut'), ('ws', 'after'),
    ('http1', 'failed'), ('http2', 'failed'), ('grpc', 'failed'), ('ws', 'failed'),
    *itertools.product(['asgi http1', 'asgi http2', 'mounted http1'], ['after', 'cut', 'failed']),
    ('asgi ws', 'failed')])
@pytest.mark.parametrize('close', ['fin', 'rst'])
def test_a_finished_connection_is_freed_by_refcount(protocol, close, when):
    if (sys.version_info < (3, 12, 8) and protocol.endswith(('http2', 'grpc'))
            and (close == 'rst' or when == 'during')):
        pytest.skip('TaskGroup.__aexit__ before 3.12.8 keeps the group it raises '
                    'in a local, a cycle through its traceback')
    proc = subprocess.run([sys.executable, '-c', _PROBE, protocol, close, when],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, (
        f'left for the cyclic GC: {proc.stdout.strip()} {proc.stderr[-2000:]}')


@pytest.mark.asyncio
@pytest.mark.parametrize('protocol', ['http1', 'http2'])
async def test_a_reset_is_no_error_event(protocol):
    app = BlackBull()
    seen = []

    @app.route(path='/')
    async def root():
        return b'ok'

    @app.on('error')
    async def observer(event):
        seen.append(event.detail['exception'])

    async with served(app) as server:
        if protocol == 'http1':
            wire = await server.wire()
            await wire.send(b'GET / HTTP/1.1\r\nHost: x\r\n\r\n')
            await wire.response()
        else:
            wire = await h2_connect(server)
            await wire.send(h2_section(Encoder().encode(
                [(b':method', b'GET'), (b':path', b'/'), (b':scheme', b'http'),
                 (b':authority', b'x')])))
            while not ((frame := await read_h2_frame(wire.reader))[2] == 1
                       and frame[0] in (0, 1) and frame[1] & 1):
                pass
        wire.writer.get_extra_info('socket').setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
        wire.writer.transport.abort()
        await asyncio.sleep(0.3)
    assert not seen
