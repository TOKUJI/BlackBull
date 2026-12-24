"""Integration tests for WebSocket end-to-end over plain TCP.

Starts BlackBull in a child process and exercises the full WebSocket lifecycle
(upgrade handshake, bidirectional framing, clean close) with the `websockets`
client library.
"""
import asyncio
import json
from multiprocessing import Process

import pytest
import pytest_asyncio
import websockets

from blackbull import BlackBull, WebSocketResponse
from blackbull.client import WebSocketClient
from blackbull.utils import Scheme
from .conftest import live_server


def _make_echo_app() -> BlackBull:
    app = BlackBull()

    @app.route(path='/echo', scheme=Scheme.websocket)
    async def echo(scope, receive, send):
        msg = await receive()                       # websocket.connect
        await send({'type': 'websocket.accept', 'subprotocol': None})

        while True:
            msg = await receive()
            if msg.get('type') == 'websocket.disconnect':
                break
            if msg.get('text') is not None:
                await send(WebSocketResponse(msg['text']))
            elif msg.get('bytes') is not None:
                await send(WebSocketResponse(msg['bytes']))

        await send({'type': 'websocket.close'})

    return app


def _run(app):
    asyncio.run(app.run())


@pytest_asyncio.fixture
async def ws_app():
    app = _make_echo_app()
    with live_server(app) as handle:
        yield handle
@pytest.mark.integration
@pytest.mark.asyncio
async def test_websocket_text_echo(ws_app):
    uri = f'ws://127.0.0.1:{ws_app.port}/echo'
    async with websockets.connect(uri) as ws:
        await ws.send('hello')
        reply = await ws.recv()
    assert reply == 'hello'


@pytest.mark.integration
@pytest.mark.asyncio
async def test_websocket_binary_echo(ws_app):
    uri = f'ws://127.0.0.1:{ws_app.port}/echo'
    async with websockets.connect(uri) as ws:
        await ws.send(b'\xde\xad\xbe\xef')
        reply = await ws.recv()
    assert reply == b'\xde\xad\xbe\xef'


@pytest.mark.integration
@pytest.mark.asyncio
async def test_messages_at_each_length_encoding_boundary(ws_app):
    """RFC 6455 §5.2: 126 and 127 are lengths as well as markers.  Both ends read them."""
    messages = [bytes(n) for n in (0, 125, 126, 127, 128, 65535, 65536)]
    async with websockets.connect(f'ws://127.0.0.1:{ws_app.port}/echo', compression=None) as ws:
        for message in messages:
            await ws.send(message)
            assert await ws.recv() == message
    async with WebSocketClient('127.0.0.1', ws_app.port) as client:
        session = await client.connect('/echo')
        for message in messages:
            await session.send(message)
            assert await session.receive() == message


@pytest.mark.integration
@pytest.mark.asyncio
async def test_websocket_multiple_messages(ws_app):
    uri = f'ws://127.0.0.1:{ws_app.port}/echo'
    messages = ['one', 'two', 'three']
    async with websockets.connect(uri) as ws:
        for m in messages:
            await ws.send(m)
        replies = [await ws.recv() for _ in messages]
    assert replies == messages


@pytest.mark.integration
@pytest.mark.asyncio
async def test_websocket_clean_close(ws_app):
    """Client-initiated close must complete without raising an exception."""
    uri = f'ws://127.0.0.1:{ws_app.port}/echo'
    async with websockets.connect(uri) as ws:
        await ws.send('ping')
        await ws.recv()
    assert ws.close_code == 1000, (
        f'the closing handshake must complete normally; got {ws.close_code}'
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_websocket_permessage_deflate_negotiated(ws_app):
    """When the client offers permessage-deflate, the server must accept it
    and echo a compressed message through the same connection."""
    uri = f'ws://127.0.0.1:{ws_app.port}/echo'
    # websockets.connect enables permessage-deflate by default and refuses
    # to fall back silently — if the handshake didn't negotiate the
    # extension, the message would still pass uncompressed.  We assert the
    # negotiation explicitly via the extensions attribute.
    async with websockets.connect(uri) as ws:
        # `websockets >= 13` exposes negotiated extensions on the inner
        # protocol object; older versions had them on the connection.
        ext_objs = (
            getattr(ws, 'extensions', None)
            or getattr(getattr(ws, 'protocol', None), 'extensions', None)
            or []
        )
        ext_names = [type(e).__name__ for e in ext_objs]
        assert any('Deflate' in n for n in ext_names), (
            f'permessage-deflate must be negotiated; got extensions={ext_names}')
        msg = 'compress me ' * 100
        await ws.send(msg)
        reply = await ws.recv()
    assert reply == msg


@pytest.mark.integration
@pytest.mark.asyncio
async def test_an_unservable_window_offer_falls_back_to_plain(ws_app):
    """A window the runtime cannot serve must be declined, not accepted
    and then crash the connection — plain echo keeps working (BLA-362)."""
    from websockets.extensions.permessage_deflate import (
        ClientPerMessageDeflateFactory,
    )
    uri = f'ws://127.0.0.1:{ws_app.port}/echo'
    factory = ClientPerMessageDeflateFactory(server_max_window_bits=8)
    async with websockets.connect(uri, extensions=[factory]) as ws:
        ext_objs = (
            getattr(ws, 'extensions', None)
            or getattr(getattr(ws, 'protocol', None), 'extensions', None)
            or []
        )
        assert ext_objs == [], f'expected a plain connection; got {ext_objs}'
        await ws.send('still alive')
        assert await ws.recv() == 'still alive'
