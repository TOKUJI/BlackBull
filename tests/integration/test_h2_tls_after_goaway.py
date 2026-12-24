"""Bytes a TLS peer sends after a connection-error GOAWAY are not a server failure (BLA-748).

The server closes the connection after the GOAWAY, which sends TLS
close_notify; a peer that has not read it yet may still send frames.  The
lazy wire is what lets the PING follow the close_notify.
"""
import logging

import pytest

from blackbull import BlackBull

from tests.harness import read_h2_frame, served

_PREFACE = b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n'
_SETTINGS = b'\x00\x00\x00\x04\x00\x00\x00\x00\x00'
#: DATA on stream 0: a connection error PROTOCOL_ERROR (RFC 9113 §6.1).
_DATA_ON_STREAM_0 = b'\x00\x00\x00\x00\x00\x00\x00\x00\x00'
_PING = b'\x00\x00\x08\x06\x00\x00\x00\x00\x00' + b'\x00' * 8
_GOAWAY = 7


@pytest.mark.asyncio
async def test_frames_after_goaway_over_tls_are_not_logged_as_failure(caplog):
    caplog.set_level(logging.DEBUG, logger='blackbull')
    async with served(BlackBull(), tls=True) as server:
        w = await server.lazy_wire(alpn=['h2'])
        await w.send(_PREFACE + _SETTINGS + _DATA_ON_STREAM_0)
        while (await read_h2_frame(w))[0] != _GOAWAY:
            pass
        await w.send(_PING)
        assert await w.closed()
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
