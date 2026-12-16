"""RFC 9110 §9.3.7, RFC 9113 §8.3.1: ``OPTIONS *`` addresses the server, so
HTTP/2 answers it as HTTP/1.1 does (RFC 9112 §3.2.4) — 204 with the
server-wide Allow, before any routing."""
import asyncio

import pytest
from hpack import Decoder

from blackbull import BlackBull
from blackbull.protocol.frame_types import FrameTypes
from tests.conformance.http2._harness import _make_headers_frame, h2_connect
from tests.harness import read_h2_frame, served

pytestmark = pytest.mark.asyncio

ASTERISK = [(b':method', b'OPTIONS'), (b':scheme', b'http'), (b':path', b'*'),
            (b':authority', b'a')]


def _app(calls: list) -> BlackBull:
    app = BlackBull()

    @app.route(path='/x', methods=['GET', 'OPTIONS'])
    async def x(conn):
        calls.append(conn.path)
        return b'x'

    return app


async def _answers(app, *frames: bytes, until) -> list:
    """Each stream's (stream id, :status or 'RST', allow or code) until *until* holds."""
    async with served(app) as server:
        wire = await h2_connect(server)
        await wire.send(b''.join(frames))
        decoder, seen = Decoder(), []
        async with asyncio.timeout(2):
            while not until(seen):
                kind, _, stream_id, payload = await read_h2_frame(wire.reader)
                if kind == FrameTypes.HEADERS.value[0]:
                    fields = dict(decoder.decode(payload, raw=True))
                    seen.append((stream_id, fields[b':status'], fields.get(b'allow')))
                elif kind == FrameTypes.RST_STREAM.value[0]:
                    seen.append((stream_id, 'RST', int.from_bytes(payload, 'big')))
        return seen


async def test_http2_answers_like_http1():
    calls = []
    app = _app(calls)
    async with served(app) as server:
        h1 = await server.wire()
        await h1.send(b'OPTIONS * HTTP/1.1\r\nHost: a\r\n\r\n')
        h1_head = await h1.reader.readuntil(b'\r\n\r\n')
    h1_allow = next(line.split(b': ', 1)[1] for line in h1_head.split(b'\r\n')
                    if line.lower().startswith(b'allow: '))
    answers = await _answers(app, _make_headers_frame(1, end_stream=True, fields=ASTERISK),
                             until=len)
    assert h1_head.startswith(b'HTTP/1.1 204 ')
    assert answers == [(1, b'204', h1_allow)]
    assert calls == []


async def test_a_body_ends_the_stream_and_the_connection_goes_on():
    """§8.1: answered before the request ends, its stream is reset NO_ERROR."""
    answers = await _answers(
        _app([]), _make_headers_frame(1, fields=ASTERISK + [(b'content-length', b'3')]),
        _make_headers_frame(3, end_stream=True, fields=[
            (b':method', b'GET'), (b':scheme', b'http'), (b':path', b'/x'), (b':authority', b'a')]),
        until=lambda seen: len(seen) == 3)
    assert answers[0][:2] == (1, b'204') and (1, 'RST', 0) in answers
    assert (3, b'200', None) in answers


@pytest.mark.parametrize('fields', [
    [f for f in ASTERISK if f[0] != b':authority'],
    ASTERISK + [(b'content-length', b'abc')],
], ids=['without an authority', 'with a malformed length'])
async def test_a_malformed_one_is_reset(fields):
    answers = await _answers(_app([]), _make_headers_frame(1, end_stream=True, fields=fields),
                             until=len)
    assert answers == [(1, 'RST', 1)]


@pytest.mark.parametrize('path', [b'*', b'x', b'http://a/x'],
                         ids=['asterisk', 'relative', 'absolute-form'])
async def test_a_get_without_an_absolute_path_is_reset_unrouted(path):
    """RFC 9113 §8.3.1: ``*`` is OPTIONS only, and any other :path starts with ``/``."""
    calls = []
    fields = [(b':method', b'GET'), (b':scheme', b'http'), (b':path', path), (b':authority', b'a')]
    answers = await _answers(_app(calls), _make_headers_frame(1, end_stream=True, fields=fields),
                             until=len)
    assert answers == [(1, 'RST', 1)]
    assert calls == []
