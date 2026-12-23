"""One final head per stream (RFC 9113 §8.1): one still unsent is replaced by the next."""
import asyncio
import logging
from http import HTTPStatus

import hpack
import pytest

from blackbull import BlackBull, StreamingResponse
from blackbull.native import NativeResponse
from blackbull.protocol.frame_types import ErrorCodes, FrameTypes
from tests.conformance.http2._harness import (_make_h2_frame, _make_headers_frame, h2_connect,
                                              h2_terminal)
from tests.harness import read_h2_frame, served

pytestmark = pytest.mark.asyncio

FIRST = [(b'x-first', b'1')]
CHUNK = b'chunk'
ERROR = NativeResponse(status=500, header=[], body=b'boom')
RST_STREAM = 3


def _get(sid: int, path: bytes = b'/') -> bytes:
    return _make_headers_frame(sid, end_stream=True, fields=[
        (b':method', b'GET'), (b':scheme', b'http'), (b':path', path), (b':authority', b'x')])


def _statuses(fields) -> list[bytes]:
    return [value for name, value in fields if name == b':status']


async def _answer(*events):
    """What one request gets from a handler that sends *events*; it raises an
    exception among them, and lets other tasks run at ``None``."""
    app = BlackBull()

    @app.route(path='/')
    async def handler(conn, receive, send):
        for event in events:
            if isinstance(event, BaseException):
                raise event
            if event is None:
                await asyncio.sleep(0)
            elif isinstance(event, bytes):
                await send(event, HTTPStatus.INTERNAL_SERVER_ERROR)
            else:
                await send(event)

    async with served(app) as server:
        wire = await h2_connect(server)
        await wire.send(_get(1))
        return await h2_terminal(wire, 1, hpack.Decoder())


async def _broken_stream():
    raise RuntimeError('before the first chunk')
    yield b''


@pytest.mark.parametrize('events', [
    (NativeResponse(status=200, header=FIRST), RuntimeError('boom')),
    (NativeResponse(status=200, header=[*FIRST, (b'content-length', b'5')]), RuntimeError('boom')),
    ({'type': 'http.response.start', 'status': 200, 'headers': FIRST}, RuntimeError('boom')),
    (StreamingResponse(_broken_stream()),),
], ids=['native', 'native-with-length', 'dict', 'stream-fails-first'])
async def test_an_unsent_head_is_replaced(events):
    fields, body = await _answer(*events)
    assert _statuses(fields) == [b'500']
    assert not dict(fields).keys() & {b'x-first'}
    assert CHUNK not in body


@pytest.mark.parametrize('replacement', [ERROR, b'boom'])
async def test_access_log_only_counts_the_replacement(caplog, replacement):
    with caplog.at_level(logging.INFO, logger='blackbull.access'):
        fields, body = await _answer(
            NativeResponse(header=[*FIRST, (b'content-type', b'text/plain'), (b'content-encoding', b'gzip')],
                           body=CHUNK, more_body=True, expects_trailers=True),
            replacement)
    [record] = [r.msg for r in caplog.records if r.name == 'blackbull.access']
    assert _statuses(fields) == [b'500'] and b'x-first' not in dict(fields)
    assert body == b'boom'
    assert (record.status, record.response_bytes) == (500, len(body))
    assert (record.resp_content_type, record.resp_content_encoding) == (b'', b'')


async def test_nothing_held_behind_a_replaced_head_is_sent():
    # The same chunk twice: only the heads tell the two responses apart.
    fields, body = await _answer(
        NativeResponse(status=200, header=FIRST, body=CHUNK, more_body=True, expects_trailers=True),
        NativeResponse(trailers=[(b'x-old', b'1')], more_trailers=True),
        NativeResponse(status=500, header=[], body=CHUNK, more_body=True, expects_trailers=True),
        None,
        NativeResponse(trailers=[(b'x-new', b'1')]))
    assert _statuses(fields) == [b'500']
    assert [name for name, _ in fields if name.startswith(b'x-')] == [b'x-new']
    assert body == CHUNK


async def test_an_interim_head_with_trailers_leaves_the_stream_open():
    fields, body = await _answer(
        NativeResponse(status=103, header=FIRST, expects_trailers=True),
        NativeResponse(trailers=[(b'x-t', b'1')]),
        NativeResponse(status=200, header=[], body=b'ok'))
    assert _statuses(fields) == [b'103', b'200']
    assert body == b'ok'


async def test_no_head_follows_a_cancelled_write_of_head_and_trailers():
    app = BlackBull()
    sent, over = [], asyncio.Event()

    @app.route(path='/fill')
    async def fill(conn, receive, send):
        await send(NativeResponse(status=200, header=[]))
        while not over.is_set():
            await send(NativeResponse(body=bytes(16384), more_body=True))
            sent.append(1)
        await send(NativeResponse(body=b''))

    @app.route(path='/')
    async def stuck(conn, receive, send):
        before = 0
        while not sent or len(sent) != before:   # until the transport takes no more
            before = len(sent)
            await asyncio.sleep(0.1)
        try:
            async with asyncio.timeout(0.1):
                await send(NativeResponse(status=200, header=[], body=CHUNK, more_body=True,
                                          expects_trailers=True))
                await send(NativeResponse(trailers=[(b'x-t', b'1')]))
        finally:
            over.set()

    async with served(app) as server:
        wire = await h2_connect(server)
        credit = (1 << 30).to_bytes(4, 'big')
        await wire.send(_make_h2_frame(FrameTypes.SETTINGS, payload=b'\x00\x04' + credit)
                        + _make_h2_frame(FrameTypes.WINDOW_UPDATE, payload=credit))
        wire.writer.transport.pause_reading()
        await wire.send(_get(1, b'/fill') + _get(3))
        await asyncio.wait_for(over.wait(), 10)
        wire.writer.transport.resume_reading()
        fields, body = await h2_terminal(wire, 3, hpack.Decoder())
        assert (_statuses(fields), body) == ([b'200'], CHUNK)
        stream = 0
        while stream != 3:
            kind, _, stream, payload = await read_h2_frame(wire.reader)
        assert (kind, payload) == (RST_STREAM, ErrorCodes.INTERNAL_ERROR.to_bytes(4, 'big'))
