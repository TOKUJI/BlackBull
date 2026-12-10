"""Bytes a TLS peer sends after a connection-error GOAWAY are not a server failure (BLA-748).

The server closes the connection after the GOAWAY, which sends TLS
close_notify; a peer that has not read it yet may still send frames.
"""
import asyncio
import logging
import socket
import ssl

import pytest

from blackbull import BlackBull

from tests.harness import served

_PREFACE = b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n'
_SETTINGS = b'\x00\x00\x00\x04\x00\x00\x00\x00\x00'
#: DATA on stream 0: a connection error PROTOCOL_ERROR (RFC 9113 §6.1).
_DATA_ON_STREAM_0 = b'\x00\x00\x00\x00\x00\x00\x00\x00\x00'
_PING = b'\x00\x00\x08\x06\x00\x00\x00\x00\x00' + b'\x00' * 8
_GOAWAY = 7


def _peer(port: int) -> bool:
    """Trigger the GOAWAY, send a PING after it, and report whether GOAWAY came."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.set_alpn_protocols(['h2'])
    with socket.create_connection(('127.0.0.1', port), timeout=5) as raw, \
            ctx.wrap_socket(raw) as tls:
        tls.sendall(_PREFACE + _SETTINGS + _DATA_ON_STREAM_0)
        buf = b''
        while True:
            chunk = tls.recv(65536)
            if not chunk:
                return False
            buf += chunk
            while len(buf) >= 9:
                size = int.from_bytes(buf[:3], 'big')
                if len(buf) < 9 + size:
                    break
                if buf[3] == _GOAWAY:
                    tls.sendall(_PING)
                    try:
                        while tls.recv(65536):
                            pass
                    except (OSError, ssl.SSLError):
                        pass
                    return True
                buf = buf[9 + size:]


@pytest.mark.asyncio
async def test_frames_after_goaway_over_tls_are_not_logged_as_failure(caplog):
    caplog.set_level(logging.DEBUG, logger='blackbull')
    async with served(BlackBull(), tls=True) as server:
        assert await asyncio.to_thread(_peer, server.server.port)
    failures = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert failures == []
