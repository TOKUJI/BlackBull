import asyncio

import pytest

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
