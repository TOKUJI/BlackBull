"""WebSocketSession on one HTTP/2 stream, on the shared WS codec.

Tests drive a real ``HTTP2Client`` (never connected) and a real stream
sender, whose transport captures the HTTP/2 frames it emits, and hand-feed
``FrameFactory``-loaded DATA frames to the stream's reader.
"""
from __future__ import annotations

import asyncio

import pytest

from blackbull.client.exceptions import ConnectionError as ClientConnectionError
from blackbull.client.http2 import HTTP2Client
from blackbull.client.websocket_h2 import _stream_session
from blackbull.protocol.frame import FrameFactory
from blackbull.protocol.frame_types import DataFrameFlags, FrameTypes
from blackbull.server.sender import AbstractWriter, HTTP2Sender
from blackbull.server.ws_codec import WSFrameBits, WSOpcode, encode_frame
from blackbull.websocket import WebSocketDisconnect


class _Wire(AbstractWriter):
    """The connection's transport: captures the HTTP/2 frames written to it."""

    def __init__(self) -> None:
        self.data = bytearray()
        self.written = asyncio.Event()

    async def write(self, data: bytes) -> None:
        self.data += data
        self.written.set()

    @property
    def sent(self) -> list:
        """The DATA frames written, decoded."""
        factory, buf, frames = FrameFactory(), bytes(self.data), []
        while buf:
            length = int.from_bytes(buf[:3], 'big')
            frame = factory.load(buf[:9 + length])
            if frame.FrameType() == FrameTypes.DATA:
                frames.append(frame)
            buf = buf[9 + length:]
        return frames

    @property
    def ws_bytes(self) -> bytes:
        return b''.join(frame.payload for frame in self.sent)


async def _make_session(stream_id: int = 1, wire: AbstractWriter | None = None):
    """A session on one stream of a never-connected client, wired as
    ``WebSocketH2Client.connect`` wires it."""
    client = HTTP2Client('localhost', 1)
    wire = wire or _Wire()
    client.register_raw_stream(stream_id)
    reader = await client.attach_stream_reader(stream_id)
    sender = HTTP2Sender(wire, FrameFactory(), stream_id)
    gone, wire.peer_gone = wire.peer_gone, False
    await sender.send_response_headers(200, [])
    wire.peer_gone = wire.peer_gone or gone
    if isinstance(wire, _Wire):
        wire.written.clear()
    session = _stream_session(client, stream_id, reader, sender)
    # The peer's factory — this is what hand-feeds inbound DATA frames.
    return session, reader, FrameFactory(), wire


async def _receive(session):
    return await asyncio.wait_for(session.receive(), 2)


async def _disconnect_code(session) -> int:
    with pytest.raises(WebSocketDisconnect) as closed:
        await _receive(session)
    return closed.value.code


def _data_frame(factory, ws_bytes: bytes, stream_id: int = 1,
                end_stream: bool = False):
    flags = DataFrameFlags.END_STREAM if end_stream else 0
    return factory.create(FrameTypes.DATA, flags, stream_id, data=ws_bytes)


def _fragment(payload: bytes, opcode: WSOpcode | int, fin: bool) -> bytes:
    """Server→client (unmasked) WS frame with an explicit FIN bit."""
    frame = bytearray(encode_frame(payload, opcode=opcode))
    if not fin:
        frame[0] &= ~WSFrameBits.FIN & 0xFF
    return bytes(frame)


# ═══════════════════════════════════════════════════════════════════════
# 1.20b / F.2 — shared-codec receive path
# ═══════════════════════════════════════════════════════════════════════

class _Gone(_Wire):
    peer_gone = True


class _Reset(_Wire):
    async def write(self, data: bytes) -> None:
        raise ConnectionResetError


class _TimedOut(_Wire):
    """The write timeout: the client closes the transport itself."""

    async def write(self, data: bytes) -> None:
        self.closed_by_server = True
        raise ConnectionResetError


@pytest.mark.asyncio
@pytest.mark.parametrize('wire', [_Gone, _Reset, _TimedOut])
async def test_a_send_on_a_lost_connection_raises_connection_error(wire):
    """The same error as on HTTP/1.1, from the first lost send."""
    session, _, _, _ = await _make_session(wire=wire())
    with pytest.raises(ClientConnectionError):
        await session.send_text('lost')


class TestSharedCodecReceive:
    @pytest.mark.asyncio
    async def test_fragmented_message_reassembled(self):
        """RFC 6455 §5.4 — TEXT(FIN=0) + CONTINUATION(FIN=1) is one message.
        The old private parser ignored FIN and returned the first fragment
        as a complete message."""
        session, reader, factory, wire = await _make_session()
        reader.put_DATAFrame(_data_frame(
            factory, _fragment(b'Hel', WSOpcode.TEXT, fin=False)))
        reader.put_DATAFrame(_data_frame(
            factory, _fragment(b'lo', WSOpcode.CONTINUATION, fin=True)))
        assert await _receive(session) == 'Hello'

    @pytest.mark.asyncio
    async def test_ws_frame_split_across_data_frames(self):
        """One WS frame's bytes may span several H2 DATA frames."""
        session, reader, factory, wire = await _make_session()
        ws = encode_frame(b'spanning', opcode=WSOpcode.BINARY)
        reader.put_DATAFrame(_data_frame(factory, ws[:3]))
        reader.put_DATAFrame(_data_frame(factory, ws[3:]))
        assert await _receive(session) == b'spanning'

    @pytest.mark.asyncio
    async def test_ping_is_auto_ponged_masked(self):
        """RFC 6455 §5.5.2/§5.5.3 — PING answered with a PONG carrying the
        same payload; §5.1 — client frames MUST be masked."""
        session, reader, factory, wire = await _make_session()
        reader.put_DATAFrame(_data_frame(
            factory, encode_frame(b'probe', opcode=WSOpcode.PING)))
        reader.put_DATAFrame(_data_frame(
            factory, encode_frame(b'after', opcode=WSOpcode.TEXT)))
        assert await _receive(session) == 'after'
        pong = wire.ws_bytes
        assert pong, 'no PONG bytes written'
        assert pong[0] & 0x0F == WSOpcode.PONG
        assert pong[1] & WSFrameBits.MASK_BIT, 'client PONG must be masked'

    @pytest.mark.asyncio
    async def test_server_close_raises_its_code(self):
        session, reader, factory, wire = await _make_session()
        reader.put_DATAFrame(_data_frame(
            factory,
            encode_frame((1000).to_bytes(2, 'big'), opcode=WSOpcode.CLOSE)))
        assert await _disconnect_code(session) == 1000

    @pytest.mark.asyncio
    async def test_end_stream_without_close_disconnects(self):
        """END_STREAM with no CLOSE frame = abnormal closure (1006)."""
        session, reader, factory, wire = await _make_session()
        reader.put_DATAFrame(_data_frame(factory, b'', end_stream=True))
        assert await _disconnect_code(session) == 1006


# ═══════════════════════════════════════════════════════════════════════
# 1.20c — close() drains the peer CLOSE and stops the recipient
# ═══════════════════════════════════════════════════════════════════════

def _nothing_left_running() -> bool:
    return asyncio.all_tasks() == {asyncio.current_task()}


class TestCloseDiscipline:
    @pytest.mark.asyncio
    async def test_close_completes_when_peer_echoes_close(self):
        session, reader, factory, wire = await _make_session()
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            closing = tasks.create_task(session.close())
            await wire.written.wait()
            assert not closing.done()
            reader.put_DATAFrame(_data_frame(
                factory,
                encode_frame((1000).to_bytes(2, 'big'), opcode=WSOpcode.CLOSE)))
        # The outgoing CLOSE rode the stream's last DATA, with END_STREAM.
        [close] = wire.sent
        assert close.flags & DataFrameFlags.END_STREAM
        assert close.payload[0] & 0x0F == WSOpcode.CLOSE
        assert _nothing_left_running()

    @pytest.mark.asyncio
    async def test_close_times_out_on_silent_peer(self):
        session, reader, factory, wire = await _make_session()
        await asyncio.wait_for(session.close(drain_timeout=0.1), 2)
        assert _nothing_left_running()

    @pytest.mark.asyncio
    async def test_close_is_idempotent(self):
        session, reader, factory, wire = await _make_session()
        await asyncio.wait_for(session.close(drain_timeout=0.1), 2)
        first_close = bytes(wire.data)
        await asyncio.wait_for(session.close(drain_timeout=0.1), 2)
        assert wire.data == first_close

    @pytest.mark.asyncio
    async def test_close_skips_drain_after_disconnect_seen(self):
        """If receive() already surfaced the peer CLOSE, close() must not
        sit in the drain loop waiting for a second one."""
        session, reader, factory, wire = await _make_session()
        reader.put_DATAFrame(_data_frame(
            factory,
            encode_frame((1000).to_bytes(2, 'big'), opcode=WSOpcode.CLOSE)))
        assert await _disconnect_code(session) == 1000
        # Generous outer bound, tiny inner drain budget would be wrong here:
        # the drain must be skipped entirely, so even a long drain_timeout
        # returns immediately.
        await asyncio.wait_for(session.close(drain_timeout=30.0), 2)


@pytest.mark.asyncio
async def test_a_cancelled_read_still_returns_its_connection_credit():
    """The connection window is every stream's: a read cancelled while its
    stream WINDOW_UPDATE waits on the transport must not take the connection
    credit with it."""
    client = HTTP2Client('localhost', 1)
    connection_credit: list[int] = []

    async def control(frame) -> None:
        if frame.FrameType() == FrameTypes.WINDOW_UPDATE:
            if frame.stream_id:
                await asyncio.Event().wait()        # a write that never drains
            connection_credit.append(frame.window_size)

    client._control_sender = control
    client.register_raw_stream(1)
    reader = await client.attach_stream_reader(1)
    reader.put_DATAFrame(_data_frame(FrameFactory(), b'x' * 40000))
    read = asyncio.create_task(reader.readexactly(50000))
    for _ in range(3):
        await asyncio.sleep(0)
    read.cancel()
    for _ in range(3):
        await asyncio.sleep(0)
    assert connection_credit == [40000]
