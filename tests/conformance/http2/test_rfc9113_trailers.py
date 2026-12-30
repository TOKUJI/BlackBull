"""HTTP/2 response trailers (RFC 9113 section 8.1): a HEADERS frame behind the content,
with END_STREAM and without pseudo-header fields."""
import logging

import pytest
from hpack import Decoder, Encoder

from blackbull import BlackBull
from blackbull.asgi import ASGIEvent
from blackbull.protocol.frame_types import DataFrameFlags, HeaderFrameFlags
from tests.conformance.http2._harness import h2_connect, h2_section
from tests.harness import read_h2_frame, served

pytestmark = pytest.mark.asyncio

DATA, HEADERS = 0, 1
START = {'type': ASGIEvent.HTTP_RESPONSE_START, 'status': 200, 'headers': []}


def _body(content=b'hello', more=True):
    return {'type': ASGIEvent.HTTP_RESPONSE_BODY, 'body': content, 'more_body': more}


def _trailers(*fields):
    return {'type': ASGIEvent.HTTP_RESPONSE_TRAILERS, 'headers': [*fields]}


async def _frames(*messages):
    """The ``(type, flags, content)`` of each frame the client gets for a response made
    of *messages*, up to the end of the next one; the content of HEADERS is decoded."""
    app = BlackBull()

    @app.route(path='/')
    async def respond(conn, receive, send):
        for message in messages:
            await send(message)

    @app.route(path='/next')
    async def following():
        return b''

    encoder, decoder, got = Encoder(), Decoder(), []
    async with served(app) as server:
        wire = await h2_connect(server)
        for stream, path in ((1, '/'), (3, '/next')):
            await wire.send(h2_section(encoder.encode([
                (':method', 'GET'), (':scheme', 'http'), (':path', path), (':authority', 'a')]),
                sid=stream))
            ended = False
            while not ended:
                kind, flags, of, payload = await read_h2_frame(wire.reader)
                content = decoder.decode(payload) if kind == HEADERS else payload
                if of == 1:
                    got.append((kind, flags, content))
                ended = of == stream and kind in (DATA, HEADERS) and flags & 1
    return got


class TestH2TrailersFrameShape:
    async def test_trailers_event_emits_headers_frame(self):
        head, trailers = await _frames(START, _trailers((b'x-checksum', b'abc123')))
        assert trailers[0] == HEADERS

    @pytest.mark.parametrize('flag', [HeaderFrameFlags.END_STREAM, HeaderFrameFlags.END_HEADERS],
                             ids=['end-stream-flag', 'end-headers-flag'])
    async def test_trailers_frame_has_end_stream_flag(self, flag):
        *_, trailers = await _frames(START, _trailers((b'x-id', b'1')))
        assert trailers[1] & flag

    async def test_trailers_frame_has_stream_id_1(self):
        assert len(await _frames(START, _trailers((b'x-stream', b'verify')))) == 2


class TestH2TrailersNoPseudoHeaders:
    async def test_no_pseudo_headers_in_trailers_frame(self):
        *_, (_, _, fields) = await _frames(START, _trailers((b'x-checksum', b'abc123')))
        assert fields == [('x-checksum', 'abc123')]

    async def test_trailers_with_multiple_fields_no_pseudo(self):
        *_, (_, _, fields) = await _frames(START, _trailers(
            (b'x-checksum', b'abc123'), (b'x-processing-time', b'42ms'), (b'x-cache', b'MISS')))
        assert {name for name, _ in fields} == {'x-checksum', 'x-processing-time', 'x-cache'}


class TestH2TrailersEmpty:
    @pytest.mark.parametrize('message', [
        _trailers(), {'type': ASGIEvent.HTTP_RESPONSE_TRAILERS}], ids=['empty', 'no headers key'])
    async def test_empty_trailers_headers_list(self, message):
        *_, (kind, flags, fields) = await _frames(START, message)
        assert (kind, fields) == (HEADERS, [])
        assert flags & HeaderFrameFlags.END_STREAM and flags & HeaderFrameFlags.END_HEADERS


class TestH2TrailersAfterBody:
    async def test_body_then_trailers_produces_data_then_headers(self):
        head, data, trailers = await _frames(START, _body(), _trailers((b'x-checksum', b'abc123')))
        assert [head[0], data[0], trailers[0]] == [HEADERS, DATA, HEADERS]
        assert not data[1] & DataFrameFlags.END_STREAM
        assert trailers[1] & HeaderFrameFlags.END_STREAM


class TestH2TrailersFieldEncoding:
    async def test_multiple_trailer_fields_independent(self):
        fields = [(b'x-request-id', b'42'), (b'x-timing', b'p50=12ms; p99=340ms'), (b'x-c', b'3')]
        *_, (_, _, got) = await _frames(START, _trailers(*fields))
        assert got == [(name.decode(), value.decode()) for name, value in fields]


class TestH2TrailersSenderContract:
    async def test_body_without_trailers_closes_stream_normally(self):
        head, data = await _frames(START, _body(b'done', more=False))
        assert data[1] & DataFrameFlags.END_STREAM


class TestH2EndStreamGuardBytesPath:
    async def test_bytes_send_after_end_stream_is_dropped(self, caplog):
        with caplog.at_level(logging.WARNING, 'blackbull.server.sender'):
            frames = await _frames(START, _trailers((b'x-test', b'1')), b'late body')
        assert len(frames) == 2
        assert 'END_STREAM already sent' in caplog.text
        assert 'unhandled event type' not in caplog.text
