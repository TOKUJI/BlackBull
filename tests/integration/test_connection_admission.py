import asyncio
import socket

import pytest

from blackbull import BlackBull, Response
from blackbull.env import reset_settings_cache
from blackbull.native import NativeResponse
from blackbull.server.connection_protocol import ConnectionProtocol
from blackbull.server.connection_actor import ConnectionActor
from tests.caps._drive import make_app
from tests.harness import served


pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(30)]


async def test_normal_service_lingers_once(monkeypatch):
    linger = ConnectionProtocol.linger_close
    calls = 0

    async def counted_close(conn, *args, **kwargs):
        nonlocal calls
        calls += 1
        await linger(conn, *args, **kwargs)

    monkeypatch.setattr(ConnectionProtocol, 'linger_close', counted_close)
    async with served(make_app()) as s:
        wire = await s.wire()
        await wire.send(b'GET / HTTP/1.1\r\nhost: localhost\r\nconnection: close\r\n\r\n')
        assert (await wire.response()).status == 200
        assert await wire.closed()
    assert calls == 1


@pytest.mark.parametrize('error', [RuntimeError, asyncio.CancelledError])
async def test_early_actor_exit_still_closes_the_connection(monkeypatch, error):
    async def fail_before_close(actor):
        raise error()

    monkeypatch.setattr(ConnectionActor, 'run', fail_before_close)
    async with served(make_app()) as s:
        wire = await s.wire()
        assert await wire.closed()
        async with asyncio.timeout(5):
            while s.server.active_connections or s.server.held_connections:
                await asyncio.sleep(0.001)


async def test_accepting_resumes_while_a_finished_connection_is_still_closing():
    async with served(make_app(), max_connections=1, tls=True) as s:
        # Served, then never answering the server's close_notify: still held.
        first = await s.lazy_tls_wire(alpn=['http/1.1'])
        await first.send(b'GET / HTTP/1.1\r\nhost: localhost\r\nconnection: close\r\n\r\n')
        async with asyncio.timeout(5):
            while s.server.active_connections or not s.server.held_connections:
                await asyncio.sleep(0.001)
        assert s.server.held_connections == 1
        next_ = await asyncio.wait_for(s.wire(), 5)
        await next_.send(b'GET / HTTP/1.1\r\nhost: localhost\r\nconnection: close\r\n\r\n')
        assert (await asyncio.wait_for(next_.response(), 5)).status == 200
        assert s.server.held_connections == 2


_H2_OPEN = (b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n'
            + b'\x00\x00\x06\x04\x00\x00\x00\x00\x00' + b'\x00\x04' + (1 << 30).to_bytes(4, 'big')
            + b'\x00\x00\x04\x08\x00\x00\x00\x00\x00' + (1 << 30).to_bytes(4, 'big'))
# HEADERS, END_STREAM | END_HEADERS: GET http / with authority "x".
_H2_GET = b'\x00\x00\x06\x01\x05\x00\x00\x00\x01' + b'\x82\x86\x84\x41\x01x'


async def _released(s):
    async with asyncio.timeout(5):
        while not s.server.active_connections:
            await asyncio.sleep(0.001)
        while s.server.active_connections or s.server.held_connections:
            await asyncio.sleep(0.01)


@pytest.mark.parametrize('tls', [False, True], ids=['cleartext', 'tls'])
async def test_an_unread_http2_response_gives_its_slot_back(monkeypatch, tls):
    monkeypatch.setenv('BB_WRITE_TIMEOUT', '0.2')
    reset_settings_cache()
    app = BlackBull()

    @app.route(path='/')
    async def big():
        return Response(b'x' * (16 << 20))

    async with served(app, tls=tls) as s:
        if tls:
            wire = await s.lazy_tls_wire(alpn=['h2'])
        else:
            wire = await s.wire()
            wire.writer.transport.pause_reading()
        await wire.send(_H2_OPEN + _H2_GET)
        await _released(s)


async def test_an_unanswered_ping_behind_unsent_bytes_gives_the_slot_back(monkeypatch):
    for name in 'BB_WRITE_TIMEOUT', 'BB_H2_IDLE_TIMEOUT', 'BB_H2_PING_TIMEOUT':
        monkeypatch.setenv(name, '0.2')
    reset_settings_cache()
    connection_made = ConnectionProtocol.connection_made
    accepted = []

    def record(conn, transport):
        accepted.append(transport)
        connection_made(conn, transport)

    monkeypatch.setattr(ConnectionProtocol, 'connection_made', record)
    app = BlackBull()

    @app.route(path='/')
    async def stalls(conn, receive, send):
        # Unsent bytes, yet too few to pause a write and start its deadline.
        [transport] = accepted
        await send(NativeResponse(status=200, header=[]))
        while not transport.get_write_buffer_size():
            await send(NativeResponse(body=b'x' * 8192, more_body=True))
            if transport.get_write_buffer_size():
                await asyncio.sleep(0.05)   # the kernel may still take them
        await receive()

    async with served(app) as s:
        wire = await s.wire()
        wire.writer.transport.pause_reading()
        await wire.send(_H2_OPEN + _H2_GET)
        await _released(s)


async def test_a_reader_slower_than_the_write_timeout_gets_the_rest(monkeypatch, caplog):
    monkeypatch.setenv('BB_WRITE_TIMEOUT', '2')
    reset_settings_cache()
    size, rate = 16 << 20, 5 << 20
    app = BlackBull()

    @app.route(path='/')
    async def big():
        return Response(b'x' * size)

    loop = asyncio.get_running_loop()
    async with served(app) as s:
        with socket.socket() as client:
            # Small, so that the server still holds data when its write times out.
            client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 131072)
            client.setblocking(False)
            await loop.sock_connect(client, ('127.0.0.1', s.server.port))
            await loop.sock_sendall(
                client, b'GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n')
            got, start = 0, loop.time()
            while chunk := await asyncio.wait_for(loop.sock_recv(client, 1 << 16), 5):
                got += len(chunk)
                await asyncio.sleep(max(0, got / rate - (loop.time() - start)))
    assert 'write timeout' in caplog.text
    assert got > size
