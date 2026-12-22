"""One final response head per HTTP/2 stream (RFC 9113 §8.1).

A handler that fails after its head left must not get a second head on the
same stream: the stream ends with RST_STREAM(INTERNAL_ERROR), as HTTP/1.1
discards the second response.  A stream that already stalled on flow control
keeps its own ending (the stall is raised again, and the actor cancels it).
"""
import asyncio
from http import HTTPStatus

import hpack
import pytest

from blackbull.native import NativeResponse
from blackbull.protocol.frame import FrameFactory
from blackbull.protocol.frame_types import ErrorCodes
from blackbull.server.sender import (AbstractWriter, ConnectionWindow,
                                     FlowControlStalled, HTTP2Sender)

pytestmark = pytest.mark.asyncio

HEADERS, DATA, RST_STREAM = 1, 0, 3
END_STREAM = 1
HEAD = [(b'content-type', b'text/plain')]


class _Capture(AbstractWriter):
    def __init__(self):
        self.wire = bytearray()

    async def write(self, data: bytes) -> None:
        self.wire += data

    async def writelines(self, parts) -> None:
        for part in parts:
            self.wire += part

    async def drain(self) -> None:
        return None


def _frames(wire: bytes):
    out, i = [], 0
    while i < len(wire):
        length = int.from_bytes(wire[i:i + 3], 'big')
        out.append((wire[i + 3], wire[i + 9:i + 9 + length]))
        i += 9 + length
    return out


def _sender(window: int = 65535):
    writer = _Capture()
    sender = HTTP2Sender(writer, FrameFactory(), 1, conn_window=ConnectionWindow(window))
    sender.stream_window_size = window
    return writer, sender


@pytest.mark.parametrize('second', [
    NativeResponse(status=500, header=HEAD, body=b'boom', more_body=False),
    NativeResponse(status=500, header=HEAD, trailers=[(b'x-error', b'1')]),
    b'boom',
], ids=['native-response', 'head-with-trailers', 'bytes'])
async def test_a_second_head_resets_the_stream_instead(second):
    writer, sender = _sender()
    await sender(NativeResponse(status=200, header=HEAD, body=b'partial', more_body=True))
    await sender(second, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    kinds = [kind for kind, _payload in _frames(writer.wire)]
    assert kinds.count(HEADERS) == 1, f'a second final head reached the peer: {kinds}'
    assert kinds[-1] == RST_STREAM
    assert int.from_bytes(_frames(writer.wire)[-1][1], 'big') == ErrorCodes.INTERNAL_ERROR


@pytest.mark.parametrize('first', [
    NativeResponse(status=200, header=HEAD),
    NativeResponse(status=200, header=[*HEAD, (b'content-length', b'5')]),
    NativeResponse(status=200, header=HEAD, body=b'unsent', more_body=True, expects_trailers=True),
], ids=['head', 'head-with-length', 'head-and-body-awaiting-trailers'])
@pytest.mark.parametrize('second', [
    NativeResponse(status=500, header=HEAD, body=b'boom', more_body=False),
    b'boom',
], ids=['native-response', 'bytes'])
async def test_a_head_still_unsent_is_replaced(first, second):
    writer, sender = _sender()
    await sender(first)
    await sender(second, status=HTTPStatus.INTERNAL_SERVER_ERROR)
    await asyncio.sleep(0)

    [(head, block), (data, body)] = _frames(writer.wire)
    assert (head, data, body) == (HEADERS, DATA, b'boom')
    assert dict(hpack.Decoder().decode(block))[':status'] == '500'


async def test_nothing_held_behind_a_replaced_head_is_sent():
    writer, sender = _sender()
    chunk = b'chunk'
    await sender(NativeResponse(status=200, header=HEAD, body=chunk, more_body=True,
                                expects_trailers=True))
    await sender(NativeResponse(trailers=[(b'x-old', b'1')], more_trailers=True))
    # The same object again: only its head tells the two responses apart.
    await sender(NativeResponse(status=500, header=HEAD, body=chunk, more_body=True,
                                expects_trailers=True))
    await asyncio.sleep(0)
    await sender(NativeResponse(trailers=[(b'x-new', b'1')]))

    (_, head), (_, body), (_, trailers) = _frames(writer.wire)
    decoder = hpack.Decoder()
    assert dict(decoder.decode(head))[':status'] == '500'
    assert body == chunk
    assert decoder.decode(trailers) == [('x-new', '1')]


async def test_an_interim_head_with_trailers_leaves_the_stream_open():
    writer, sender = _sender()
    await sender(NativeResponse(status=103, header=HEAD, expects_trailers=True))
    await sender(NativeResponse(trailers=[(b'x-t', b'1')]))
    assert not writer.wire[4] & END_STREAM
    await sender(NativeResponse(status=200, header=HEAD, body=b'ok', more_body=False))

    (_, interim), (_, final), (kind, body) = _frames(writer.wire)
    decoder = hpack.Decoder()
    assert [dict(decoder.decode(h))[':status'] for h in (interim, final)] == ['103', '200']
    assert (kind, body) == (DATA, b'ok')


async def test_a_cancelled_trailer_write_counts_as_the_final_head(monkeypatch):
    writer, sender = _sender()
    await sender(NativeResponse(status=200, header=HEAD, body=b'x', more_body=True,
                                expects_trailers=True))

    async def write_then_wait(data):
        writer.wire += data
        await asyncio.Future()

    with monkeypatch.context() as patch:
        patch.setattr(writer, 'write', write_then_wait)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await sender(NativeResponse(trailers=[(b'x-t', b'1')]))
    await sender(NativeResponse(status=500, header=HEAD, body=b'boom', more_body=False))

    assert [kind for kind, _ in _frames(writer.wire)] == [HEADERS, DATA, HEADERS, RST_STREAM]


async def test_a_stalled_stream_still_raises_its_stall(monkeypatch):
    from blackbull.env import reset_settings_cache
    monkeypatch.setenv('BB_WRITE_TIMEOUT', '0.05')
    reset_settings_cache()
    writer, sender = _sender(window=0)
    with pytest.raises(FlowControlStalled):
        await sender(NativeResponse(status=200, header=HEAD, body=b'x' * 100, more_body=True))
    with pytest.raises(FlowControlStalled):
        await sender(NativeResponse(status=500, header=HEAD, body=b'boom', more_body=False))
    assert [k for k, _p in _frames(writer.wire)].count(HEADERS) == 1
    reset_settings_cache()
