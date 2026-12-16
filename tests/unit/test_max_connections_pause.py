"""``BB_MAX_CONNECTIONS``: at the cap a worker stops accepting, on every listener.

A connection past the cap waits in the kernel's accept queue, unanswered and
holding no server descriptor, until a service slot frees.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import pathlib
import socket
import ssl

import pytest

from blackbull import BlackBull, WebSocket
from blackbull.server.listener import Listener, Tcp
from blackbull.utils import Scheme
from tests.harness import served

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(60)]

REQUEST = b'GET / HTTP/1.1\r\nHost: x\r\n\r\n'
UPGRADE = (b'GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
           b'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n')
H2_OPENING = b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n' + bytes([0, 0, 0, 4, 0, 0, 0, 0, 0])
CERTS = pathlib.Path(__file__).resolve().parents[1]
#: Long enough for an accept that should not happen to have happened.
QUIET = 0.3


def _app():
    app = BlackBull()

    @app.route(path='/')
    async def _index():
        return 'ok'

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def _ws(ws: WebSocket):
        await ws.accept()
        async for message in ws:
            await ws.send(message)

    return app


def _server_tls():
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.set_alpn_protocols(['h2', 'http/1.1'])
    ctx.load_cert_chain(CERTS / 'cert.pem', CERTS / 'key.pem')
    return ctx


def _client_tls():
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    ctx.set_alpn_protocols(['h2'])
    return ctx


@contextlib.asynccontextmanager
async def _two_listeners(cap: int):
    """A cleartext and a TLS listener sharing one cap."""
    listeners = [Listener(Tcp(0, '127.0.0.1')), Listener(Tcp(0, '127.0.0.1'), tls=_server_tls())]
    async with served(_app(), max_connections=cap, listeners=listeners) as s:
        clear, tls = (sock.getsockname()[1] for sock in s.server.raw_sockets)
        yield s, clear, tls


async def _open(kind: str, clear: int, tls: int):
    """Connect as *kind* and read the server's first answer; the connection stays open."""
    if kind == 'tls-h2':
        reader, writer = await asyncio.open_connection('127.0.0.1', tls, ssl=_client_tls())
    else:
        reader, writer = await asyncio.open_connection('127.0.0.1', clear)
    writer.write({'h1': REQUEST, 'ws': UPGRADE}.get(kind, H2_OPENING))
    if kind in ('h1', 'ws'):
        first = await reader.readuntil(b'\r\n\r\n')
        assert first.startswith(b'HTTP/1.1 200' if kind == 'h1' else b'HTTP/1.1 101'), first
    else:
        first = await reader.readexactly(9)
        assert first[3] == 4, first    # the server's SETTINGS
    return writer


async def _close(writer) -> None:
    writer.close()
    with contextlib.suppress(OSError, ssl.SSLError):
        await writer.wait_closed()


async def test_recovery_repeats_across_listeners_and_protocols(caplog):
    caplog.set_level(logging.WARNING, logger='blackbull.caps')
    order = ['h1', 'h2c', 'tls-h2', 'ws', 'h1']
    async with _two_listeners(1) as (s, clear, tls):
        holder = await _open(order[0], clear, tls)
        for kind in order[1:]:
            waiter = asyncio.create_task(_open(kind, clear, tls))
            done, _ = await asyncio.wait([waiter], timeout=QUIET)
            assert not done, f'{kind} was answered past the cap'
            assert s.server.held_connections == 1
            await _close(holder)
            holder = await asyncio.wait_for(waiter, 5)
        await _close(holder)
    hits = [r for r in caplog.records if getattr(r, 'cap', None) == 'max_connections']
    assert hits and hits[0].limit == 1


async def test_silent_arrivals_past_the_cap_hold_nothing():
    async with _two_listeners(1) as (s, clear, tls):
        holder = await _open('h1', clear, tls)
        silent = [socket.create_connection(('127.0.0.1', port))
                  for port in (clear, tls) for _ in range(8)]
        try:
            await asyncio.sleep(QUIET)
            assert s.server.held_connections == 1
        finally:
            for sock in silent:
                sock.close()
            await _close(holder)


async def test_below_the_cap_no_cap_hit_is_logged(caplog):
    caplog.set_level(logging.WARNING, logger='blackbull.caps')
    async with _two_listeners(3) as (_s, clear, tls):
        writers = [await _open(kind, clear, tls) for kind in ('h1', 'tls-h2')]
        for writer in writers:
            await _close(writer)
    assert not [r for r in caplog.records if getattr(r, 'cap', None) == 'max_connections']


async def test_zero_disables_the_cap():
    async with _two_listeners(0) as (_s, clear, tls):
        writers = await asyncio.gather(*(_open('h1', clear, tls) for _ in range(8)))
        for writer in writers:
            await _close(writer)
