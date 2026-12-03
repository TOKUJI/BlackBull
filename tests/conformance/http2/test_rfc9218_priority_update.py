"""RFC 9218 §7.1: the PRIORITY_UPDATE frames a server must refuse with a
connection error, and the hints a conformant client may still send."""
import pytest

from blackbull.env import reset_settings_cache
from blackbull.protocol.frame_types import FrameTypes
from tests.caps._drive import h2, h2_request, make_app
from tests.conformance.http2._harness import _make_h2_frame, h2_connect
from tests.harness import read_h2_frame, served

pytestmark = pytest.mark.asyncio


def _update(prioritized: int, *, stream_id: int = 0, payload: bytes | None = None) -> bytes:
    if payload is None:
        payload = prioritized.to_bytes(4, 'big') + b'u=1'
    return (len(payload).to_bytes(3, 'big') + FrameTypes.PRIORITY_UPDATE.value + b'\0'
            + stream_id.to_bytes(4, 'big') + payload)


#: (BB_H2_MAX_CONCURRENT_STREAMS, frames, sent before the server's SETTINGS is read) -> answer
CASES = {
    'prioritized stream 0': (None, [_update(0)], False, 'GOAWAY PROTOCOL_ERROR'),
    'too short for the prioritized stream id': (
        None, [_update(0, payload=b'\0\0\1')], False, 'GOAWAY FRAME_SIZE_ERROR'),
    'on a stream other than 0': (
        None, [h2_request(1, path=b'/hold'), _update(1, stream_id=1)], False,
        'GOAWAY PROTOCOL_ERROR'),
    'for an idle push stream': (None, [_update(2)], False, 'GOAWAY PROTOCOL_ERROR'),
    'idle hints past the concurrent stream limit': (
        '2', [_update(3), _update(5), _update(7)], False, 'GOAWAY PROTOCOL_ERROR'),
    'an open stream counts with the hints': (
        '2', [h2_request(1, path=b'/hold'), _update(3), _update(5)], False,
        'GOAWAY PROTOCOL_ERROR'),
    'hints within the limit': ('2', [_update(3), _update(5)], False, 'ignored'),
    'a hinted stream a later one implicitly closed does not count': (
        '2', [_update(1), h2_request(3, path=b'/hold'), _update(5)], False, 'ignored'),
    'a hint for a stream a later one implicitly closed is discarded': (
        '1', [h2_request(5, path=b'/hold'), _update(3)], False, 'ignored'),
    'hints past the limit before the client has read it': (
        '2', [_update(3), _update(5), _update(7)], True, 'ignored'),
}


@pytest.mark.parametrize('limit,frames,early,answer', CASES.values(), ids=CASES.keys())
async def test_the_server(monkeypatch, limit, frames, early, answer):
    if limit is not None:
        monkeypatch.setenv('BB_H2_MAX_CONCURRENT_STREAMS', limit)
        reset_settings_cache()
    assert await h2(*frames, probe=True, early=early) == answer


async def test_a_stream_the_client_saw_end_does_not_count(monkeypatch):
    """Its handler still runs, but for the client the stream is closed."""
    monkeypatch.setenv('BB_H2_MAX_CONCURRENT_STREAMS', '1')
    reset_settings_cache()
    async with served(make_app()) as server:
        wire = await h2_connect(server)
        await wire.send(h2_request(1, method=b'GET', path=b'/linger', end_stream=True))
        while True:
            kind, flags, _, _ = await read_h2_frame(wire.reader)
            if kind == FrameTypes.DATA.value[0] and flags & 1:
                break
        await wire.send(_update(3) + _make_h2_frame(FrameTypes.PING, 0, 0, b'p' * 8))
        while True:
            kind, flags, _, _ = await read_h2_frame(wire.reader)
            assert kind != FrameTypes.GOAWAY.value[0]
            if kind == FrameTypes.PING.value[0] and flags & 1:
                break
