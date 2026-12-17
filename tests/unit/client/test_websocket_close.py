"""H1 client close discipline + recipient shutdown.

``WebSocketSession.close()`` previously sent a best-effort CLOSE frame and
returned: the peer's echoed CLOSE was never drained and the recipient's
background read-loop task was left running (RFC 6455 §7.1.2 expects the
closing handshake to complete; a leaked task warns at loop shutdown).
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from blackbull.client.exceptions import ConnectionError as ClientConnectionError
from blackbull.client.websocket import WebSocketSession
from blackbull.server.recipient import (
    _WS_EVENT_QUEUE_DEPTH,
    AbstractReader,
    WebSocketRecipient,
)
from blackbull.server.sender import AbstractWriter
from blackbull.server.ws_codec import WSOpcode, encode_frame
from blackbull.websocket import WebSocketDisconnect


class _ScriptedReader(AbstractReader):
    """Serves a fixed byte script, then blocks forever (silent peer)."""

    def __init__(self, data: bytes = b'') -> None:
        self._buf = bytearray(data)
        self._starved = asyncio.Event()

    async def read(self, n: int) -> bytes:
        if not self._buf:
            await self._starved.wait()  # never set — models a silent peer
        chunk = bytes(self._buf[:n])
        del self._buf[:n]
        return chunk


class _CaptureWriter(AbstractWriter):
    def __init__(self) -> None:
        self.data = bytearray()

    async def write(self, data: bytes) -> None:
        self.data += data


def _session(peer_bytes: bytes = b'') -> WebSocketSession:
    reader = _ScriptedReader(peer_bytes)
    writer = _CaptureWriter()
    return WebSocketSession(reader, writer, release=AsyncMock())


class TestSessionClose:
    @pytest.mark.asyncio
    async def test_close_drains_peer_close_and_stops_reader(self):
        peer_close = encode_frame((1000).to_bytes(2, 'big'),
                                  opcode=WSOpcode.CLOSE)
        ws = _session(peer_close)
        await asyncio.wait_for(ws.close(), 2)
        task = ws._recipient._reader_task
        assert task is None or task.done()

    @pytest.mark.asyncio
    async def test_close_times_out_on_silent_peer(self):
        ws = _session()
        await asyncio.wait_for(ws.close(drain_timeout=0.1), 2)
        task = ws._recipient._reader_task
        assert task is None or task.done()

    @pytest.mark.asyncio
    async def test_close_skips_drain_after_disconnect_seen(self):
        peer_close = encode_frame((1000).to_bytes(2, 'big'),
                                  opcode=WSOpcode.CLOSE)
        ws = _session(peer_close)
        with pytest.raises(WebSocketDisconnect):
            await ws.receive()
        await asyncio.wait_for(ws.close(drain_timeout=30.0), 2)


class TestRecipientShutdown:
    @pytest.mark.asyncio
    async def test_shutdown_safe_before_start(self):
        r = WebSocketRecipient(_ScriptedReader(), _CaptureWriter(),
                               require_masked=False)
        await r.shutdown()
        await r.shutdown()  # idempotent

    @pytest.mark.asyncio
    async def test_shutdown_cancels_running_reader(self):
        # Read-ahead depth explicitly, because this asserts on the reader
        # *task* — which only exists in eager mode.  The real client sessions
        # construct the recipient the same way; the server default is inline
        # and has no task for shutdown() to cancel.
        r = WebSocketRecipient(_ScriptedReader(), _CaptureWriter(),
                               require_masked=False,
                               ws_queue_depth=_WS_EVENT_QUEUE_DEPTH)
        r._connect_sent = True
        recv = asyncio.create_task(r())
        await asyncio.sleep(0.05)  # let the read loop start and park
        task = r._reader_task
        assert task is not None and not task.done()
        await r.shutdown()
        assert task.done()
        recv.cancel()
        with pytest.raises(asyncio.CancelledError):
            await recv


class _ResetWriter(_CaptureWriter):
    async def write(self, data: bytes) -> None:
        raise ConnectionResetError


class _ClosingWriter(_CaptureWriter):
    """A transport that recorded the loss: its write would drop silently."""

    def peer_is_gone(self) -> bool:
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize('writer', [_ResetWriter, _ClosingWriter])
async def test_a_send_on_a_lost_connection_raises_connection_error(writer):
    """The same error as on HTTP/2, from the first lost send."""
    out = writer()
    session = WebSocketSession(_ScriptedReader(b''), out, release=AsyncMock())
    with pytest.raises(ClientConnectionError):
        await session.send_text('lost')
    assert not out.data
