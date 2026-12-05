"""RFC 9113 §8.5 and RFC 8441 §3-5: a malformed CONNECT, or a ``:protocol``
the server did not advertise or a request cannot carry, resets the stream; a
well-formed CONNECT other than WebSocket is answered 501, as on HTTP/1.1."""
import asyncio

import pytest
from hpack import Decoder

from blackbull import BlackBull
from blackbull.env import reset_settings_cache
from blackbull.protocol.frame_types import FrameTypes
from tests.caps._drive import h2, make_app
from tests.conformance.http1.test_rfc9112_request_forms import (
    BAD_CONNECT_TARGETS, CONNECT_TARGETS)
from tests.conformance.http2._harness import _make_h2_frame, _make_headers_frame, h2_connect
from blackbull.utils import Scheme
from tests.harness import read_h2_frame, served

pytestmark = pytest.mark.asyncio

M, S, P, A, PR = b':method', b':scheme', b':path', b':authority', b':protocol'
V = (b'sec-websocket-version', b'13')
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
                         (A, b'example.com'), V], 'ignored'),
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
    'another protocol without :authority or Host': (
        True, [(M, b'CONNECT'), (PR, b'connect-udp'), (S, b'https'), (P, b'/x')], RESET),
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


@pytest.mark.parametrize('authority,answer', [
    *((target, ':status 501') for target in CONNECT_TARGETS),
    *((target, RESET) for target in BAD_CONNECT_TARGETS),
])
async def test_a_plain_connect_names_a_host_and_port(authority, answer):
    assert await h2(_make_headers_frame(1, fields=[(M, b'CONNECT'), (A, authority)]),
                    probe=True) == answer


#: RFC 8441 §5 keeps RFC 6455's Sec-WebSocket-Version: exactly one, and 13.
VERSIONS = {'13': [b'13'], 'missing': [], '8': [b'8'], 'repeated': [b'13', b'13']}


@pytest.mark.parametrize('versions', VERSIONS.values(), ids=VERSIONS.keys())
async def test_websocket_over_http2_is_version_13_only(monkeypatch, versions):
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
    reset_settings_cache()
    fields = CASES['websocket'][1][:-1] + [(V[0], v) for v in versions]
    answer = 'ignored' if versions == [b'13'] else ':status 400'
    assert await h2(_make_headers_frame(1, fields=fields), probe=True) == answer


async def test_a_refused_version_names_13_and_never_reaches_the_handler(monkeypatch):
    """RFC 6455 §4.4, as on HTTP/1.1."""
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
    reset_settings_cache()
    app, reached = BlackBull(), []

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws(conn, receive, send):
        reached.append(True)

    async with served(app) as server:
        wire = await h2_connect(server)
        await wire.send(_make_headers_frame(1, fields=CASES['websocket'][1][:-1]))
        async with asyncio.timeout(2):
            while True:     # to the end of the stream
                kind, flags, _, payload = await read_h2_frame(wire.reader)
                if kind == FrameTypes.HEADERS.value[0]:
                    fields = dict(Decoder().decode(payload, raw=True))
                if kind in (FrameTypes.HEADERS.value[0], FrameTypes.DATA.value[0]) and flags & 1:
                    break
    assert (fields[b':status'], fields[b'sec-websocket-version']) == (b'400', b'13')
    assert reached == []


CL = b'content-length'
#: A malformed length is reset before anything answers the request (RFC 9113 §8.1.1).
LENGTH_CASES = {
    'not a number': ([(CL, b'abc')], False),
    'nonzero on a head that ends the stream': ([(CL, b'1')], True),
}


@pytest.mark.parametrize('fields,end_stream', LENGTH_CASES.values(), ids=LENGTH_CASES.keys())
@pytest.mark.parametrize('request_fields', [CASES['plain'][1], CASES['another protocol'][1]],
                         ids=['plain', 'another protocol'])
async def test_a_malformed_content_length_is_reset_before_the_501(
        monkeypatch, request_fields, fields, end_stream):
    monkeypatch.setenv('BB_H2_ENABLE_WEBSOCKET', '1')
    reset_settings_cache()
    frame = _make_headers_frame(1, end_stream=end_stream, fields=request_fields + fields)
    assert await h2(frame, probe=True) == RESET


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


async def test_the_501_needs_no_flow_control_credit():
    """Answered on the frame loop, it must not wait for a WINDOW_UPDATE that
    only that loop could read."""
    async with served(make_app()) as server:
        wire = await server.wire()
        await wire.send(b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n' + _make_h2_frame(
            FrameTypes.SETTINGS, 0, 0, (4).to_bytes(2, 'big') + (0).to_bytes(4, 'big')))
        while True:     # SETTINGS_INITIAL_WINDOW_SIZE 0, acknowledged both ways
            kind, flags, _, _ = await read_h2_frame(wire.reader)
            if kind == FrameTypes.SETTINGS.value[0]:
                if flags & 1:
                    break
                await wire.send(_make_h2_frame(FrameTypes.SETTINGS, 1))
        await wire.send(_make_headers_frame(1, fields=CASES['plain'][1])
                        + _make_h2_frame(FrameTypes.PING, 0, 0, b'p' * 8))
        statuses = []
        async with asyncio.timeout(2):
            while True:
                kind, flags, _, payload = await read_h2_frame(wire.reader)
                if kind == FrameTypes.HEADERS.value[0]:
                    statuses.append(dict(Decoder().decode(payload, raw=True))[b':status'])
                if kind == FrameTypes.PING.value[0] and flags & 1:
                    break
        assert statuses == [b'501']
