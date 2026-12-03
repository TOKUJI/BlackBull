"""RFC 9113 §6.9.1: DATA past a window this endpoint advertised is a
FLOW_CONTROL_ERROR in that window's scope — RST_STREAM past a stream's window,
GOAWAY past the connection's when every stream stayed within its own."""
import pytest

from blackbull.env import reset_settings_cache
from tests.caps._drive import h2, h2_data, h2_request

pytestmark = pytest.mark.asyncio


def _chunks(stream_id: int, octets: int) -> list[bytes]:
    return [h2_data(stream_id, b'x' * min(16384, octets - sent))
            for sent in range(0, octets, 16384)]


#: (connection window setting, octets per stream) -> the server's answer
CASES = {
    'within the windows': (None, (65535,), 'ignored'),
    'past a stream window': (None, (65536,), 'RST_STREAM FLOW_CONTROL_ERROR'),
    'past the connection window, across streams': (
        None, (40000, 40000), 'GOAWAY FLOW_CONTROL_ERROR'),
    'within a connection window opened wider': ('131072', (40000, 40000), 'ignored'),
}


@pytest.mark.parametrize('connection_window,octets,answer', CASES.values(), ids=CASES.keys())
async def test_the_server(monkeypatch, connection_window, octets, answer):
    if connection_window is not None:
        monkeypatch.setenv('BB_H2_CONNECTION_WINDOW_SIZE', connection_window)
        reset_settings_cache()
    streams = range(1, 2 * len(octets), 2)
    frames = [h2_request(sid, path=b'/hold') for sid in streams]
    for sid, n in zip(streams, octets):
        frames += _chunks(sid, n)
    assert await h2(*frames, probe=True) == answer


async def test_a_smaller_stream_window_spares_data_sent_before_it_is_known(monkeypatch):
    """§6.9.3: until the peer reads our SETTINGS, the default window is its to fill."""
    monkeypatch.setenv('BB_H2_INITIAL_WINDOW_SIZE', '16384')
    reset_settings_cache()
    frames = [h2_request(1, path=b'/hold'), *_chunks(1, 65535)]
    assert await h2(*frames, probe=True, early=True) == 'ignored'
