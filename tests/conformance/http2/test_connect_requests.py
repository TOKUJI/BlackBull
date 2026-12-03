"""RFC 9113 §8.5 and RFC 8441 §3-5: a malformed CONNECT, or a ``:protocol``
the server did not advertise or a request cannot carry, resets the stream; a
well-formed CONNECT other than WebSocket is answered 501, as on HTTP/1.1."""
import pytest

from blackbull.env import reset_settings_cache
from blackbull.protocol.frame_types import FrameTypes
from tests.caps._drive import h2, make_app
from tests.conformance.http2._harness import _make_h2_frame, _make_headers_frame, h2_connect
from tests.harness import read_h2_frame, served

pytestmark = pytest.mark.asyncio

M, S, P, A, PR = b':method', b':scheme', b':path', b':authority', b':protocol'
RESET = 'RST_STREAM PROTOCOL_ERROR'

#: (Extended CONNECT advertised, request pseudo-headers) -> the server's answer
CASES = {
    'plain': (False, [(M, b'CONNECT'), (A, b'example.com:443')], ':status 501'),
    'plain, Extended CONNECT advertised': (
        True, [(M, b'CONNECT'), (A, b'example.com:443')], ':status 501'),
    'plain without :authority': (False, [(M, b'CONNECT')], RESET),
    'plain with :scheme': (False, [(M, b'CONNECT'), (S, b'https'), (A, b'example.com:443')], RESET),
    'plain with :path': (False, [(M, b'CONNECT'), (P, b'/'), (A, b'example.com:443')], RESET),
    'websocket': (True, [(M, b'CONNECT'), (PR, b'websocket'), (S, b'https'), (P, b'/ws'),
                         (A, b'example.com')], 'ignored'),
    'websocket not advertised': (
        False, [(M, b'CONNECT'), (PR, b'websocket'), (S, b'https'), (P, b'/ws'),
                (A, b'example.com')], RESET),
    'websocket without :path': (
        True, [(M, b'CONNECT'), (PR, b'websocket'), (S, b'https'), (A, b'example.com')], RESET),
    'websocket without :scheme': (
        True, [(M, b'CONNECT'), (PR, b'websocket'), (P, b'/ws'), (A, b'example.com')], RESET),
    'websocket without :authority or Host': (
        True, [(M, b'CONNECT'), (PR, b'websocket'), (S, b'https'), (P, b'/ws')], RESET),
    'websocket with a scheme other than http or https': (
        True, [(M, b'CONNECT'), (PR, b'websocket'), (S, b'ftp'), (P, b'/ws'),
               (A, b'example.com')], RESET),
    'another protocol': (
        True, [(M, b'CONNECT'), (PR, b'connect-udp'), (S, b'https'), (P, b'/x'),
               (A, b'example.com')], ':status 501'),
    'another protocol not advertised': (
        False, [(M, b'CONNECT'), (PR, b'connect-udp'), (S, b'https'), (P, b'/x'),
                (A, b'example.com')], RESET),
    ':protocol on GET': (
        True, [(M, b'GET'), (PR, b'websocket'), (S, b'https'), (P, b'/'), (A, b'example.com')],
        RESET),
    ':protocol on GET, not advertised': (
        False, [(M, b'GET'), (PR, b'websocket'), (S, b'https'), (P, b'/'),
                (A, b'example.com')], RESET),
}


@pytest.mark.parametrize('advertised,fields,answer', CASES.values(), ids=CASES.keys())
async def test_the_server(monkeypatch, advertised, fields, answer):
    if advertised:
        monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
        reset_settings_cache()
    assert await h2(_make_headers_frame(1, fields=fields), probe=True) == answer


async def test_a_connect_that_ended_its_stream_gets_nothing_after_the_501():
    """RFC 9113 §5.1: once both sides ended it, the stream is closed."""
    async with served(make_app()) as server:
        wire = await h2_connect(server)
        await wire.send(_make_headers_frame(1, end_stream=True, fields=CASES['plain'][1])
                        + _make_h2_frame(FrameTypes.PING, 0, 0, b'p' * 8))
        while True:
            kind, flags, _, _ = await read_h2_frame(wire.reader)
            assert kind != FrameTypes.RST_STREAM.value[0]
            if kind == FrameTypes.PING.value[0] and flags & 1:
                break
