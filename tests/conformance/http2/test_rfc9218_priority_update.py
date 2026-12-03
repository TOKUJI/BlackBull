"""RFC 9218 §7.1: the PRIORITY_UPDATE frames a server must refuse with a
connection error, and the hints a conformant client may still send."""
import pytest

from blackbull.env import reset_settings_cache
from blackbull.protocol.frame_types import FrameTypes
from tests.caps._drive import h2, h2_request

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
