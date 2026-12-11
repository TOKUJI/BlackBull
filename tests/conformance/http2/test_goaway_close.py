"""RFC 9113 §6.8: frames may still be in flight when the server ends a
connection, so its close must not reset them, whichever side sent GOAWAY."""
import asyncio
import socket

import pytest

from blackbull import BlackBull
from tests.harness import served

pytestmark = pytest.mark.asyncio

_PREFACE = b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n'
SETTINGS, PING, GOAWAY = 4, 6, 7


def _frame(kind: int, stream_id: int = 0, payload: bytes = b'') -> bytes:
    return (len(payload).to_bytes(3, 'big') + bytes([kind, 0])
            + stream_id.to_bytes(4, 'big') + payload)


_ENDINGS = {
    'peer GOAWAY': _frame(GOAWAY, payload=bytes(8)),
    'peer GOAWAY, unknown code': _frame(GOAWAY, payload=bytes(4) + b'\0\0\0\xff'),
    'connection error': _frame(PING, 1, b'x' * 8),     # PING on a stream
}


@pytest.mark.parametrize('ending', list(_ENDINGS))
async def test_a_frame_in_flight_when_the_connection_ends_is_not_reset(ending):
    loop = asyncio.get_running_loop()
    async with served(BlackBull()) as s:
        sock = socket.create_connection(('127.0.0.1', s.server.port))
        sock.setblocking(False)
        received = b''
        try:
            await loop.sock_sendall(sock, _PREFACE + _frame(SETTINGS))
            await asyncio.sleep(0.02)
            await loop.sock_sendall(sock, _ENDINGS[ending])
            await loop.sock_sendall(sock, _frame(PING, payload=b'p' * 8))
            while chunk := await asyncio.wait_for(loop.sock_recv(sock, 65536), 5):
                received += chunk                # ConnectionResetError on a reset
        finally:
            sock.close()
    kinds, at = [], 0
    while at < len(received):
        kinds.append(received[at + 3])
        at += 9 + int.from_bytes(received[at:at + 3], 'big')
    assert kinds[-1] == GOAWAY
