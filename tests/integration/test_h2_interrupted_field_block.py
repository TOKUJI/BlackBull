"""RFC 9113 §6.10: while a field block is open, any frame but its CONTINUATION
is a PROTOCOL_ERROR, answered before the interposed frame is decoded.

The interposed HEADERS references the dynamic-table entry the open block adds,
so decoding it first would fail as a COMPRESSION_ERROR instead.
"""
import asyncio

from hpack import Encoder
import pytest

from blackbull import BlackBull
from blackbull.client.exceptions import ConnectionError as ClientConnectionError
from blackbull.client.http2 import HTTP2Client
from blackbull.protocol.frame_types import ErrorCodes, FrameTypes, HeaderFrameFlags
from tests.conformance.http2._harness import _make_h2_frame
from tests.harness import peer, read_h2_frame, served

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

GOAWAY = FrameTypes.GOAWAY.value[0]
END_HEADERS = HeaderFrameFlags.END_HEADERS.value
END_STREAM = HeaderFrameFlags.END_STREAM.value


def _interrupted_block(fields, first: int, second: int) -> bytes:
    """HEADERS on *first* left open, then a complete HEADERS on *second*."""
    encoder = Encoder()
    opening = encoder.encode(fields + [(b'x-added', b'to-the-table')])
    interposed = encoder.encode(fields + [(b'x-added', b'to-the-table')])
    return (_make_h2_frame(FrameTypes.HEADERS, 0, first, opening)
            + _make_h2_frame(FrameTypes.HEADERS, END_HEADERS | END_STREAM, second, interposed))


async def _goaway_code(reader) -> int:
    while True:
        kind, _, _, payload = await read_h2_frame(reader)
        if kind == GOAWAY:
            return int.from_bytes(payload[4:8], 'big')


@pytest.mark.parametrize('tls', [False, True], ids=['h2c', 'h2'])
async def test_the_server_answers_an_interposed_frame_with_protocol_error(tls):
    app = BlackBull()

    @app.route(path='/')
    async def root():
        return 'ok'

    request = [(b':method', b'GET'), (b':scheme', b'https' if tls else b'http'),
               (b':path', b'/'), (b':authority', b'a')]
    async with served(app, tls=tls) as server:
        wire = await server.wire(alpn=['h2'])
        await wire.send(b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n'
                        + _make_h2_frame(FrameTypes.SETTINGS)
                        + _interrupted_block(request, 1, 3))
        assert await _goaway_code(wire.reader) == ErrorCodes.PROTOCOL_ERROR
        assert await wire.closed()


async def test_the_client_answers_an_interposed_frame_with_protocol_error():
    seen = asyncio.get_running_loop().create_future()

    async def origin(reader, writer):
        await reader.readexactly(24)
        writer.write(_make_h2_frame(FrameTypes.SETTINGS))
        while (await read_h2_frame(reader))[0] != FrameTypes.HEADERS.value[0]:
            pass
        writer.write(_interrupted_block([(b':status', b'200')], 1, 3))
        seen.set_result(await _goaway_code(reader))

    async with peer(origin) as port:
        async with HTTP2Client('127.0.0.1', port) as client:
            with pytest.raises(ClientConnectionError):
                await client.request('GET', '/')
        assert await asyncio.wait_for(seen, 5) == ErrorCodes.PROTOCOL_ERROR
