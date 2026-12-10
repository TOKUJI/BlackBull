"""A peer that breaks or abandons the HTTP/2 preface is not a server failure (BLA-755).

An invalid preface is answered GOAWAY PROTOCOL_ERROR (RFC 9113 §3.4) and a
short one ends like EOF; neither logs at ERROR, over h2c or TLS ALPN h2.
"""
import logging

import pytest

from blackbull import BlackBull

from tests.harness import read_h2_frame, served

_FIRST_LINE = b'PRI * HTTP/2.0\r\n'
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
