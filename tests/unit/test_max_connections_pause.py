"""``BB_MAX_CONNECTIONS``: at the cap a worker stops accepting, on every listener.

A connection past the cap waits in the kernel's accept queue, unanswered and
holding no server descriptor, until a service slot frees.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import pathlib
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


CLEAR, TLS = 0, 1


@contextlib.asynccontextmanager
async def _two_listeners(cap: int):
    """A cleartext and a TLS listener sharing one cap."""
    listeners = [Listener(Tcp(0, '127.0.0.1')), Listener(Tcp(0, '127.0.0.1'), tls=_server_tls())]
    async with served(_app(), max_connections=cap, listeners=listeners) as s:
        yield s


async def _open(s, kind: str):
    """Connect as *kind* and read the server's first answer; the connection stays open."""
    if kind == 'tls-h2':
        wire = await s.wire(listener=TLS, tls=True, alpn=['h2'])
    else:
        wire = await s.wire(listener=CLEAR, tls=False)
    await wire.send({'h1': REQUEST, 'ws': UPGRADE}.get(kind, H2_OPENING))
    if kind in ('h1', 'ws'):
        first = await wire.recv_until()
        assert first.startswith(b'HTTP/1.1 200' if kind == 'h1' else b'HTTP/1.1 101'), first
    else:
        first = await wire.recv_exactly(9)
        assert first[3] == 4, first    # the server's SETTINGS
    return wire


async def test_recovery_repeats_across_listeners_and_protocols(caplog):
    caplog.set_level(logging.WARNING, logger='blackbull.caps')
    order = ['h1', 'h2c', 'tls-h2', 'ws', 'h1']
    async with _two_listeners(1) as s:
        holder = await _open(s, order[0])
        for kind in order[1:]:
            waiter = asyncio.create_task(_open(s, kind))
            try:
                done, _ = await asyncio.wait([waiter], timeout=QUIET)
                assert not done, f'{kind} was answered past the cap'
                assert s.server.held_connections == 1
                await holder.aclose()
                holder = await waiter
            finally:
                waiter.cancel()
    hits = [r for r in caplog.records if getattr(r, 'cap', None) == 'max_connections']
    assert hits and hits[0].limit == 1


async def test_silent_arrivals_past_the_cap_hold_nothing():
    async with _two_listeners(1) as s:
        await _open(s, 'h1')
        for listener in (CLEAR, TLS):
            for _ in range(8):
                await s.wire(listener=listener, tls=False)
        await asyncio.sleep(QUIET)
        assert s.server.held_connections == 1


async def test_below_the_cap_no_cap_hit_is_logged(caplog):
    caplog.set_level(logging.WARNING, logger='blackbull.caps')
    async with _two_listeners(3) as s:
        for kind in ('h1', 'tls-h2'):
            await _open(s, kind)
    assert not [r for r in caplog.records if getattr(r, 'cap', None) == 'max_connections']


async def test_zero_disables_the_cap():
    async with _two_listeners(0) as s:
        await asyncio.gather(*(_open(s, 'h1') for _ in range(8)))
