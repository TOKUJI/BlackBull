"""An abandoned HTTP/2 stream is reset with CANCEL once its HEADERS left
(RFC 9113 §8.7, §5.4.2), never before, and within the frame-rate budget."""
import asyncio

import pytest
from hpack import Encoder

from blackbull.client.exceptions import HandshakeError
from blackbull.client.http2 import HTTP2Client
from blackbull.client.websocket_h2 import WebSocketH2Client
from blackbull.protocol.frame_types import ErrorCodes
from blackbull.websocket import WebSocketDisconnect
from tests.harness import peer, read_h2_frame

pytestmark = pytest.mark.asyncio

_PREFACE = 24
_HEADERS, _DATA, _RST, _SETTINGS = 0x1, 0x0, 0x3, 0x4
_END_STREAM, _END_HEADERS, _ACK = 0x1, 0x4, 0x1
_CANCEL = int(ErrorCodes.CANCEL).to_bytes(4, 'big')


def _frame(type_: int, flags: int, stream_id: int, payload: bytes = b'') -> bytes:
    return (len(payload).to_bytes(3, 'big') + bytes([type_, flags])
            + stream_id.to_bytes(4, 'big') + payload)


def _head(stream_id: int, status: bytes, *, end: bool) -> bytes:
    block = Encoder().encode([(b':status', status)])
    return _frame(_HEADERS, _END_HEADERS | (_END_STREAM if end else 0), stream_id, block)


async def _origin(on_frame, *, connect=True):
    """Serve one connection; *on_frame(frame, write)* answers each client frame.
    Yields the port and the list of ``(type, flags, stream_id, payload)`` seen."""
    seen: list = []

    async def handler(reader, writer):
        await reader.readexactly(_PREFACE)
        settings = bytes.fromhex('000800000001') if connect else b''
        writer.write(_frame(_SETTINGS, 0, 0, settings))
        while True:
            try:
                frame = await read_h2_frame(reader)
            except (asyncio.IncompleteReadError, ConnectionError):
                return
            seen.append(frame)
            if frame[0] == _SETTINGS and not frame[1] & _ACK:
                writer.write(_frame(_SETTINGS, _ACK, 0))
            out = on_frame(frame)
            if out:
                writer.write(out)
            await writer.drain()

    return peer(handler), seen


def _resets(seen) -> list[tuple[int, bytes]]:
    return [(sid, payload) for type_, _, sid, payload in seen if type_ == _RST]


def _on_headers(answer):
    return lambda f: answer(f[2]) if f[0] == _HEADERS else None


async def _abandon(client, *args, **kwargs):
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(client.request(*args, **kwargs), 0.2)


async def _settle(seen, count: int) -> None:
    async with asyncio.timeout(2):
        while len(_resets(seen)) < count:
            await asyncio.sleep(0.005)


async def test_an_unanswered_request_left_by_its_caller_is_cancelled():
    cm, seen = await _origin(lambda f: None)
    async with cm as port, HTTP2Client('127.0.0.1', port) as client:
        await _abandon(client, 'GET', '/')
        await _settle(seen, 1)
    assert _resets(seen) == [(1, _CANCEL)]


async def test_a_response_left_midway_is_cancelled_and_its_late_frames_ignored():
    def answer(f):
        if f[0] == _HEADERS and f[2] == 1:
            return _head(1, b'200', end=False)
        if f[0] == _RST:  # late DATA on the reset stream, then a sibling answer
            return _frame(_DATA, 0, 1, b'late') + _head(3, b'204', end=True)
        return None

    cm, seen = await _origin(answer)
    async with cm as port, HTTP2Client('127.0.0.1', port) as client:
        await _abandon(client, 'GET', '/')
        response = await asyncio.wait_for(client.request('GET', '/next'), 2)
    assert response.status == 204
    assert _resets(seen) == [(1, _CANCEL)]


async def test_a_completed_response_is_not_reset():
    cm, seen = await _origin(_on_headers(lambda sid: _head(sid, b'204', end=True)))
    async with cm as port, HTTP2Client('127.0.0.1', port) as client:
        response = await client.request('GET', '/')
    assert response.status == 204
    assert _resets(seen) == []


async def test_a_request_refused_before_its_headers_left_sends_nothing():
    cm, seen = await _origin(_on_headers(lambda sid: _head(sid, b'204', end=True)))
    async with cm as port, HTTP2Client('127.0.0.1', port) as client:
        with pytest.raises(UnicodeDecodeError):
            await client.request('GET', '/', headers=[(b'x', b'\xff')])
        response = await client.request('GET', '/')
    assert response.status == 204
    assert [(type_, sid) for type_, _, sid, _ in seen if type_ in (_HEADERS, _RST)] == [(_HEADERS, 3)]


async def test_a_raw_stream_left_before_its_headers_is_not_reset():
    cm, seen = await _origin(_on_headers(lambda sid: _head(sid, b'204', end=True)))
    async with cm as port, HTTP2Client('127.0.0.1', port) as client:
        client.register_raw_stream(1)
        client.unregister_raw_stream(1)
        response = await client.request('GET', '/')
    assert response.status == 204
    assert _resets(seen) == []


async def test_an_upload_left_on_a_spent_window_is_cancelled():
    cm, seen = await _origin(lambda f: None)
    async with cm as port, HTTP2Client('127.0.0.1', port) as client:
        await _abandon(client, 'POST', '/', body=bytes(70_000))  # over the 65,535 window
        await _settle(seen, 1)
    assert not any(t == _DATA and flags & _END_STREAM for t, flags, _, _ in seen)
    assert _resets(seen) == [(1, _CANCEL)]


async def test_cancels_stay_within_the_frame_rate_budget(monkeypatch):
    monkeypatch.setenv('BB_FRAME_RATE_LIMIT', '2')
    monkeypatch.setenv('BB_FRAME_RATE_WINDOW', '60')
    cm, seen = await _origin(lambda f: None)
    async with cm as port, HTTP2Client('127.0.0.1', port) as client:
        for _ in range(4):
            await _abandon(client, 'GET', '/')
        await _settle(seen, 2)
        await asyncio.sleep(0.05)
    assert _resets(seen) == [(1, _CANCEL), (3, _CANCEL)]


# --- WebSocket over HTTP/2 (RFC 8441) ---------------------------------------

_WS_CLOSE_1000 = b'\x88\x02\x03\xe8'


async def test_a_websocket_left_before_the_peer_closed_is_cancelled():
    cm, seen = await _origin(_on_headers(lambda sid: _head(sid, b'200', end=False)))
    async with cm as port, WebSocketH2Client('127.0.0.1', port) as ws:
        session = await ws.connect('/ws')
        await session.close(drain_timeout=0.1)
        await _settle(seen, 1)
    assert _resets(seen) == [(1, _CANCEL)]


async def test_a_websocket_closed_by_both_sides_is_not_reset():
    def answer(f):
        if f[0] == _HEADERS:
            return _head(1, b'200', end=False)
        if f[0] == _DATA and f[1] & _END_STREAM:
            return _frame(_DATA, _END_STREAM, 1, _WS_CLOSE_1000)
        return None

    cm, seen = await _origin(answer)
    async with cm as port, WebSocketH2Client('127.0.0.1', port) as ws:
        session = await ws.connect('/ws')
        await session.close(drain_timeout=2.0)
    assert _resets(seen) == []


async def test_a_websocket_the_peer_reset_is_not_reset_back():
    def answer(f):
        if f[0] == _HEADERS:
            return _head(1, b'200', end=False)
        if f[0] == _DATA:
            return _frame(_RST, 0, 1, _CANCEL)
        return None

    cm, seen = await _origin(answer)
    async with cm as port, WebSocketH2Client('127.0.0.1', port) as ws:
        session = await ws.connect('/ws')
        await session.close(drain_timeout=2.0)
    assert _resets(seen) == []


async def test_an_unanswered_websocket_handshake_is_cancelled():
    cm, seen = await _origin(lambda f: None)
    async with cm as port, WebSocketH2Client('127.0.0.1', port) as ws:
        with pytest.raises(TimeoutError):
            await ws.connect('/ws', response_timeout=0.1)
        await _settle(seen, 1)
    assert _resets(seen) == [(1, _CANCEL)]


async def test_a_refusal_the_peer_left_open_is_cancelled():
    cm, seen = await _origin(_on_headers(lambda sid: _head(sid, b'403', end=False)))
    async with cm as port, WebSocketH2Client('127.0.0.1', port) as ws:
        with pytest.raises(Exception, match='403'):
            await ws.connect('/ws')
        await _settle(seen, 1)
    assert _resets(seen) == [(1, _CANCEL)]


async def test_a_refused_websocket_handshake_is_not_reset():
    cm, seen = await _origin(_on_headers(lambda sid: _head(sid, b'404', end=True)))
    async with cm as port, WebSocketH2Client('127.0.0.1', port) as ws:
        with pytest.raises(Exception, match='404'):
            await ws.connect('/ws')
    assert _resets(seen) == []


async def test_invalid_path_does_not_allocate_a_stream():
    cm, seen = await _origin(_on_headers(lambda sid: _head(sid, b'204', end=True)))
    async with cm as port, HTTP2Client('127.0.0.1', port) as client:
        with pytest.raises(UnicodeEncodeError):
            await client.request('GET', '/\ud800')
        assert (await client.request('GET', '/')).status == 204
    assert [(t, sid) for t, _, sid, _ in seen if t in (_HEADERS, _RST)] == [(_HEADERS, 1)]


async def test_websocket_can_retry_after_invalid_path():
    cm, seen = await _origin(_on_headers(lambda sid: _head(sid, b'403', end=True)))
    async with cm as port, WebSocketH2Client('127.0.0.1', port) as ws:
        with pytest.raises(UnicodeEncodeError):
            await ws.connect('/\ud800')
        with pytest.raises(HandshakeError):
            await ws.connect('/ws')
    assert _resets(seen) == []


async def test_websocket_requires_connect_setting():
    cm, seen = await _origin(_on_headers(lambda sid: _head(sid, b'200', end=True)), connect=False)
    async with cm as port, WebSocketH2Client('127.0.0.1', port) as ws:
        with pytest.raises(HandshakeError, match='ENABLE_CONNECT_PROTOCOL'):
            await ws.connect()
    assert not any(kind == _HEADERS for kind, *_ in seen)


async def test_websocket_eof_before_settings_ends_handshake():
    async def disconnect(reader, writer):
        await reader.readexactly(_PREFACE)
        writer.close()

    async with peer(disconnect) as port, WebSocketH2Client('127.0.0.1', port) as ws:
        with pytest.raises(HandshakeError):
            await asyncio.wait_for(ws.connect(response_timeout=30.0), 2)


@pytest.mark.parametrize('status,end', [(b'101', False), (b'103', True), (b'0200', False)])
async def test_websocket_rejects_invalid_connect_response(status, end):
    cm, _ = await _origin(_on_headers(lambda sid: _head(sid, status, end=end)))
    async with cm as port, WebSocketH2Client('127.0.0.1', port) as ws:
        with pytest.raises(HandshakeError):
            await ws.connect()


@pytest.mark.parametrize('ending', ['interim', 'head', 'trailers'])
async def test_websocket_response_headers(ending):
    def answer(sid):
        response = _head(sid, b'200', end=ending == 'head')
        if ending == 'interim':
            return _head(sid, b'103', end=False) + response + _frame(_DATA, _END_STREAM, sid)
        if ending == 'trailers':
            return (response + _frame(_DATA, 0, sid, b'\x81\x02ok')
                    + _frame(_HEADERS, _END_HEADERS | _END_STREAM, sid))
        return response

    cm, _ = await _origin(_on_headers(answer))
    async with cm as port, WebSocketH2Client('127.0.0.1', port) as ws:
        session = await ws.connect()
        if ending == 'trailers':
            assert await asyncio.wait_for(session.receive(), 1) == 'ok'
        with pytest.raises(WebSocketDisconnect) as closed:
            await asyncio.wait_for(session.receive(), 1)
        assert closed.value.code == 1006
