"""``BB_MAX_CONNECTIONS``: a connection past the cap gets a well-formed 503.

A silent reset would leave the client unable to tell overload from failure;
``Retry-After`` tells it to come back on a new connection.  HTTP/2 reads the
503 on its first stream: GOAWAY or REFUSED_STREAM make curl and grpcio
reconnect at once (BLA-693).
"""
from __future__ import annotations

import asyncio
import logging

import pytest
from hpack import Decoder

from blackbull.protocol.frame_types import FrameTypes
from tests.conformance.http2._harness import _make_h2_frame, _make_headers_frame
from tests.harness import read_h2_frame, served

pytestmark = pytest.mark.asyncio

REQUEST = b'GET / HTTP/1.1\r\nHost: x\r\n\r\n'
PREFACE = b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n'


async def _app(scope, receive, send):
    await send({'type': 'http.response.start', 'status': 200, 'headers': []})
    await send({'type': 'http.response.body', 'body': b'ok'})


async def _held(s):
    """A connection the server has accepted and is serving."""
    held = await s.wire()
    await held.send(REQUEST)
    assert (await held.response()).status == 200
    return held


async def test_past_the_cap_is_a_complete_503(caplog):
    caplog.set_level(logging.WARNING, logger='blackbull.caps')
    async with served(_app, max_connections=1) as s:
        await _held(s)
        refused = await s.wire()
        await refused.send(REQUEST)
        payload = await refused.recv_all()

    assert payload == (b'HTTP/1.1 503 Service Unavailable\r\n'
                       b'retry-after: 1\r\n'
                       b'content-type: text/plain; charset=utf-8\r\n'
                       b'content-length: 39\r\n'
                       b'connection: close\r\n'
                       b'\r\n'
                       b'Service is busy. Please retry shortly.\n')
    hits = [r for r in caplog.records if getattr(r, 'cap', None) == 'max_connections']
    assert hits and hits[0].levelno == logging.WARNING and hits[0].limit == 1


async def test_below_the_cap_no_cap_hit_is_logged(caplog):
    caplog.set_level(logging.WARNING, logger='blackbull.caps')
    async with served(_app, max_connections=2) as s:
        await _held(s)
        await _held(s)
    assert not [r for r in caplog.records if getattr(r, 'cap', None) == 'max_connections']


async def test_zero_disables_the_cap():
    async with served(_app, max_connections=0) as s:
        await asyncio.gather(*(_held(s) for _ in range(8)))


async def _frames(wire) -> list:
    """Every frame until the server closes."""
    frames = []
    while True:
        try:
            frames.append(await read_h2_frame(wire.reader))
        except (asyncio.IncompleteReadError, ConnectionError):
            return frames


@pytest.mark.parametrize('tls', [False, True], ids=['h2c', 'tls-alpn-h2'])
async def test_http2_past_the_cap_reads_a_503_on_its_first_stream(tls):
    async with served(_app, max_connections=1, tls=tls) as s:
        await _held(s)
        refused = await s.wire(alpn=['h2'])
        await refused.send(PREFACE + _make_h2_frame(FrameTypes.SETTINGS)
                           + _make_h2_frame(FrameTypes.WINDOW_UPDATE, 0, 0, b'\x00\x01\x00\x00')
                           + _make_headers_frame(3, end_stream=True))
        frames = await _frames(refused)

    assert [(kind, sid) for kind, _, sid, _ in frames] == [(4, 0), (1, 3), (7, 0)]
    # No body: the request may be HEAD, and the client may grant no window.
    assert frames[1][1] & 1
    # No dynamic table: the client may have set SETTINGS_HEADER_TABLE_SIZE 0.
    decoder = Decoder()
    decoder.max_allowed_table_size = 0
    fields = dict(decoder.decode(frames[1][3], raw=True))
    assert (fields[b':status'], fields[b'retry-after']) == (b'503', b'1')
    assert b'content-length' not in fields
    assert frames[2][3] == (3).to_bytes(4, 'big') + bytes(4)   # last stream 3, NO_ERROR


@pytest.mark.parametrize('max_total,opening', [
    ('1024', _make_h2_frame(FrameTypes.DATA, 0, 1, bytes(600)) * 2),
    ('0', b'\x00\x40\x01\x00\x00\x00\x00\x00\x01'),
    ('1024', _make_headers_frame(2, end_stream=True)),
], ids=['too much before a request', 'a frame over the default size', 'an even stream'])
async def test_http2_past_the_cap_without_a_request_is_closed_unanswered(
        monkeypatch, max_total, opening):
    monkeypatch.setenv('BB_HEADER_MAX_TOTAL', max_total)
    async with served(_app, max_connections=1) as s:
        await _held(s)
        refused = await s.wire()
        await refused.send(PREFACE + opening)
        frames = await _frames(refused)
    assert [kind for kind, *_ in frames] == [4]


async def test_a_silent_client_past_the_cap_is_closed_at_the_header_deadline(monkeypatch):
    monkeypatch.setenv('BB_HEADER_TIMEOUT', '0.2')
    async with served(_app, max_connections=1) as s:
        await _held(s)
        refused = await s.wire()
        assert await refused.closed()


async def test_refusals_past_the_waiting_share_are_answered_at_once():
    """Silent clients may hold only part of the refusal reserve: past it the
    HTTP/1.1 503 is written without waiting, so accepting never pauses."""
    waiting_share = 8   # docs/deployment/workers.md
    async with served(_app, max_connections=1) as s:
        await _held(s)
        for _ in range(waiting_share):
            await s.wire()
        async with asyncio.timeout(5):
            while s.server.held_connections < 1 + waiting_share:
                await asyncio.sleep(0.01)
        payload = await (await s.wire()).recv_all()
    assert payload.startswith(b'HTTP/1.1 503 Service Unavailable\r\n')
