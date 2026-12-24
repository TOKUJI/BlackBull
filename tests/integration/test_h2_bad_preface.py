"""A peer that breaks or abandons the HTTP/2 preface is not a server failure (BLA-755).

An invalid preface is answered GOAWAY PROTOCOL_ERROR (RFC 9113 §3.4) and a
short one ends like EOF; neither logs at ERROR, over h2c or TLS ALPN h2.  One
that stalls is ended by the header timeout.
"""
import asyncio
import logging

import pytest

from blackbull import BlackBull
from blackbull.env import reset_settings_cache

from tests.harness import read_h2_frame, served

_FIRST_LINE = b'PRI * HTTP/2.0\r\n'
_SETTINGS = 4
_GOAWAY = 7
_PROTOCOL_ERROR = 1

pytestmark = pytest.mark.parametrize('tls', [False, True], ids=['h2c', 'tls'])


def _errors(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_invalid_preface_is_answered_without_error_log(caplog, tls):
    caplog.set_level(logging.DEBUG, logger='blackbull')
    async with served(BlackBull(), tls=tls) as server:
        w = await server.wire(alpn=['h2'])
        await w.send(_FIRST_LINE + b'\r\nXX\r\n\r\n')
        type_, _flags, stream_id, payload = await read_h2_frame(w.reader)
        assert (type_, stream_id) == (_GOAWAY, 0)
        assert int.from_bytes(payload[4:8], 'big') == _PROTOCOL_ERROR
        assert await w.closed()
    assert _errors(caplog) == []


@pytest.mark.asyncio
async def test_short_preface_ends_without_error_log(caplog, tls):
    """Over h2c a partial preface is never handed to HTTP/2; only TLS reaches it."""
    caplog.set_level(logging.DEBUG, logger='blackbull')
    async with served(BlackBull(), tls=tls) as server:
        w = await server.wire(alpn=['h2'])
        await w.send(_FIRST_LINE)
        await w.aclose()
    assert _errors(caplog) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('sent', [16, 23])
async def test_a_stalled_preface_meets_the_header_timeout(monkeypatch, caplog, tls, sent):
    monkeypatch.setenv('BB_HEADER_TIMEOUT', '0.2')
    reset_settings_cache()
    async with served(BlackBull(), tls=tls) as server:
        w = await server.wire(alpn=['h2'])
        await w.send((_FIRST_LINE + b'\r\nSM\r\n\r\n')[:sent])
        await w.recv_all()
        await w.aclose()
        async with asyncio.timeout(5):
            while server.server.held_connections:
                await asyncio.sleep(0.001)
    assert 'cap hit: header_timeout' in caplog.text


@pytest.mark.asyncio
async def test_a_preface_split_after_its_first_line_is_served(tls):
    async with served(BlackBull(), tls=tls) as server:
        w = await server.wire(alpn=['h2'])
        await w.send(_FIRST_LINE)
        await asyncio.sleep(0.05)
        await w.send(b'\r\nSM\r\n\r\n' + bytes((0, 0, 0, _SETTINGS, 0, 0, 0, 0, 0)))
        assert (await read_h2_frame(w.reader))[0] == _SETTINGS
