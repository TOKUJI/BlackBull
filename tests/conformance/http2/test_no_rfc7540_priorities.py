"""RFC 9218 §2.1: a peer that sends SETTINGS_NO_RFC7540_PRIORITIES = 1 in its
first SETTINGS has its priority signals ignored, by the server and the client.

The signals are the dependency and weight of PRIORITY and HEADERS (RFC 9113
§5.3.2); a PRIORITY whose length is not 5 is still an error.  The first
SETTINGS fixes the value; the rows in ``test_rules_both_roles.py`` cover a
later one.
"""
import struct

import pytest
from hpack import Encoder

from blackbull.protocol.frame_types import FrameTypes
from blackbull.utils import HTTP2 as PREFACE
from tests.caps._drive import _h2_answer, client_h2, h2_data, h2_request, make_app
from tests.conformance.http2._harness import _make_h2_frame as frame
from tests.conformance.http2._harness import h2_section
from tests.harness import served

pytestmark = pytest.mark.asyncio

GET = [(b':method', b'GET'), (b':scheme', b'http'), (b':authority', b'x'), (b':path', b'/')]


def no_rfc7540_priorities(value: int) -> bytes:
    return struct.pack('>HI', 9, value)


OPTED_OUT, OPTED_IN = no_rfc7540_priorities(1), no_rfc7540_priorities(0)


def self_dependent(sid: int) -> bytes:
    return frame(FrameTypes.PRIORITY, 0, sid, struct.pack('>IB', sid, 16))


def short_priority(sid: int) -> bytes:
    return frame(FrameTypes.PRIORITY, 0, sid, b'\0' * 4)


def self_dependent_get(split: bool) -> bytes:
    return h2_section(Encoder().encode(GET), split=split, self_dependent=True)


def self_dependent_response(split: bool) -> bytes:
    return h2_section(Encoder().encode([(b':status', b'200')]), split=split, self_dependent=True)


#: first SETTINGS, then frames -> the server's answer on stream 1
SERVER = {
    'idle self-dependent PRIORITY': (
        OPTED_OUT, (self_dependent(3), h2_request(1, method=b'GET', end_stream=True)), 'complete'),
    'self-dependent HEADERS': (OPTED_OUT, (self_dependent_get(False),), 'complete'),
    'self-dependent HEADERS, CONTINUATION': (OPTED_OUT, (self_dependent_get(True),), 'complete'),
    'open self-dependent PRIORITY': (
        OPTED_OUT, (h2_request(1), self_dependent(1), h2_data(1, b'', end_stream=True)), 'complete'),
    'self-dependent trailers': (
        OPTED_OUT, (h2_request(1), h2_section(Encoder().encode([(b'x-t', b'1')]),
                                              self_dependent=True)), 'complete'),
    'a later SETTINGS keeps the first value': (
        OPTED_OUT, (frame(FrameTypes.SETTINGS, 0, 0, OPTED_IN), self_dependent_get(False)),
        'complete'),
    'PRIORITY length stays checked': (
        OPTED_OUT, (h2_request(1), short_priority(1)), 'RST_STREAM FRAME_SIZE_ERROR'),
    'opted in': (OPTED_IN, (self_dependent_get(False),), 'RST_STREAM PROTOCOL_ERROR'),
    'not boolean': (no_rfc7540_priorities(2), (), 'GOAWAY PROTOCOL_ERROR'),
}


@pytest.mark.parametrize('settings,frames,answer', SERVER.values(), ids=SERVER.keys())
async def test_the_server(settings, frames, answer):
    async with served(make_app()) as server:
        wire = await server.wire()
        await wire.send(PREFACE + frame(FrameTypes.SETTINGS, 0, 0, settings) + b''.join(frames))
        assert await _h2_answer(wire) == answer


#: first SETTINGS, then frames answering the client's request -> the outcome
CLIENT = {
    'self-dependent PRIORITY': (
        OPTED_OUT, (self_dependent(1), h2_section(Encoder().encode([(b':status', b'200')]))), 'ok'),
    'self-dependent HEADERS': (OPTED_OUT, (self_dependent_response(False),), 'ok'),
    'self-dependent HEADERS, CONTINUATION': (OPTED_OUT, (self_dependent_response(True),), 'ok'),
    'PRIORITY length stays checked': (
        OPTED_OUT, (short_priority(1),), 'RST_STREAM FRAME_SIZE_ERROR'),
    'opted in': (OPTED_IN, (self_dependent_response(False),), 'RST_STREAM PROTOCOL_ERROR'),
}


@pytest.mark.parametrize('settings,frames,answer', CLIENT.values(), ids=CLIENT.keys())
async def test_the_client(settings, frames, answer):
    report = 'raised' if answer == 'ok' else 'sent'
    assert await client_h2(*frames, report=report, settings=settings) == answer
