"""RFC 9113 §6.4: neither the server nor the client sends RST_STREAM for an idle stream.

A stream error on an idle stream (a PRIORITY frame whose length is not 5, or
one that makes its stream depend on itself, RFC 7540 §5.3.1) ends the
connection instead; on an open stream it stays a stream error.  The h2 library
treats an RST_STREAM on an idle stream as a connection error of its own.
"""
from __future__ import annotations

import asyncio
import struct

import pytest
from hpack import Encoder

from blackbull import BlackBull
from blackbull.protocol.frame_types import ErrorCodes, FrameTypes
from tests.caps._drive import client_h2
from tests.conformance.http2._harness import _make_h2_frame as frame, h2_connect as connect
from tests.harness import read_h2_frame, served

FIELDS = [(b':method', b'GET'), (b':scheme', b'http'),
          (b':authority', b'localhost'), (b':path', b'/')]


def self_dependent(sid: int) -> bytes:
    return frame(FrameTypes.PRIORITY, 0, sid, struct.pack('>IB', sid, 16))


def short_priority(sid: int) -> bytes:
    return frame(FrameTypes.PRIORITY, 0, sid, b'\0' * 4)


def priority_update(sid: int) -> bytes:
    return frame(FrameTypes.PRIORITY_UPDATE, 0, 0, sid.to_bytes(4, 'big') + b'u=3')


async def server_answer(*frames: bytes, open_stream_1: bool = False) -> str:
    """The first RST_STREAM or GOAWAY the server sends after *frames*."""
    app = BlackBull()

    @app.route(path='/')
    async def hold(conn, receive, send):
        await asyncio.Event().wait()

    async with served(app) as server:
        wire = await connect(server)
        opening = (frame(FrameTypes.HEADERS, 0x4, 1, Encoder().encode(FIELDS))
                   if open_stream_1 else b'')
        await wire.send(opening + b''.join(frames))
        while True:
            kind, _, sid, payload = await asyncio.wait_for(read_h2_frame(wire.reader), 2)
            if kind == 3:
                return f'RST_STREAM({sid}) {ErrorCodes(int.from_bytes(payload[:4], "big")).name}'
            if kind == 7:
                return f'GOAWAY {ErrorCodes(int.from_bytes(payload[4:8], "big")).name}'


@pytest.mark.asyncio
@pytest.mark.parametrize('frames, answer', [
    ((self_dependent(1),), 'GOAWAY PROTOCOL_ERROR'),
    ((short_priority(1),), 'GOAWAY FRAME_SIZE_ERROR'),
    ((priority_update(5), self_dependent(5)), 'GOAWAY PROTOCOL_ERROR'),
], ids=['self-dependency', 'short PRIORITY', 'node a PRIORITY_UPDATE reserved'])
async def test_the_server_ends_the_connection_over_an_idle_stream_error(frames, answer):
    assert await server_answer(*frames) == answer


@pytest.mark.asyncio
@pytest.mark.parametrize('frames, answer', [
    ((self_dependent(1),), 'RST_STREAM(1) PROTOCOL_ERROR'),
    ((short_priority(1),), 'RST_STREAM(1) FRAME_SIZE_ERROR'),
], ids=['self-dependency', 'short PRIORITY'])
async def test_the_server_resets_an_open_stream(frames, answer):
    assert await server_answer(*frames, open_stream_1=True) == answer


@pytest.mark.asyncio
@pytest.mark.parametrize('sid, priority, answer', [
    (3, self_dependent, 'GOAWAY PROTOCOL_ERROR'),
    (3, short_priority, 'GOAWAY FRAME_SIZE_ERROR'),
    (1, self_dependent, 'RST_STREAM PROTOCOL_ERROR'),
    (1, short_priority, 'RST_STREAM FRAME_SIZE_ERROR'),
], ids=['idle self-dependency', 'idle short PRIORITY',
        'open self-dependency', 'open short PRIORITY'])
async def test_the_client_resets_only_its_open_request(sid, priority, answer):
    """Stream 1 is the client's request; stream 3 is idle."""
    assert await client_h2(priority(sid), report='sent') == answer
