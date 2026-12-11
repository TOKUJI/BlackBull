"""A response sent while the request body is still arriving reaches the client.

The server may answer before it has read the whole request (an early error, a
size limit).  On HTTP/1.1 it reads the rest after the response, up to a bound,
so the connection survives and the upload is never reset under the response;
a response whose body that read cannot settle says ``Connection: close``, so
the client never sends its next request into a closing connection.  On HTTP/2
it reads the rest of the request as HTTP/1.1 does, judging every frame, and
ends it with RST_STREAM(NO_ERROR) only past that bound (RFC 9113 §8.1); it
ignores what the peer had in flight after the reset, up to the window it held.
"""
import asyncio
import time

import pytest
from hpack import Encoder

from blackbull import BlackBull
from blackbull.client import HTTP2Client
from tests.harness import peer, read_h2_frame, served

pytestmark = pytest.mark.asyncio

DATA, HEADERS, PRIORITY, RST_STREAM, SETTINGS, PING, GOAWAY, WINDOW_UPDATE = (
    0, 1, 2, 3, 4, 6, 7, 8)
END_STREAM, END_HEADERS, ACK = 0x1, 0x4, 0x1
NO_ERROR, PROTOCOL_ERROR, FLOW_CONTROL_ERROR, STREAM_CLOSED = 0, 1, 3, 5
_PREFACE = b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n'
_KIB = 1024


async def _early(scope, receive, send):
    """Answer without reading the request body."""
    await send({'type': 'http.response.start', 'status': 413,
                'headers': [(b'content-length', b'4')]})
    await send({'type': 'http.response.body', 'body': b'nope'})


def _settings(monkeypatch, **env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    from blackbull.env import reset_settings_cache
    reset_settings_cache()


# ---------------------------------------------------------------------------
# HTTP/1.1
# ---------------------------------------------------------------------------

def _post(length: int) -> bytes:
    return (b'POST / HTTP/1.1\r\nHost: x\r\nContent-Length: '
            + str(length).encode() + b'\r\n\r\n')


async def test_h1_an_unread_body_within_the_bound_is_drained_and_the_connection_kept():
    body = b'x' * (200 * _KIB)
    async with served(_early) as s:
        w = await s.wire()
        await w.send(_post(len(body)) + body[:16 * _KIB])
        first = await w.response()
        assert (first.status, first.header(b'connection')) == (413, None)
        await w.send(body[16 * _KIB:] + _post(0))
        assert (await w.response()).status == 413, 'the connection was not kept'


@pytest.mark.parametrize('total,closes', [(600 * _KIB, True), (400 * _KIB, False)])
async def test_h1_what_a_handler_left_unread_decides_the_close(total, closes):
    async def partial(scope, receive, send):
        read, more = 0, True
        while more and read < 200 * _KIB:
            event = await receive()
            read, more = read + len(event['body']), event['more_body']
        await _early(scope, receive, send)

    async with served(partial) as s:
        w = await s.wire()
        upload = asyncio.create_task(w.send(_post(total) + b'x' * total))
        try:
            first = await w.response()
            assert (first.status, first.header(b'connection')) == (
                413, b'close' if closes else None)
            if not closes:
                await upload
                await w.send(_post(0))
                assert (await w.response()).status == 413, 'the connection was not kept'
        finally:
            upload.cancel()
            await asyncio.gather(upload, return_exceptions=True)


@pytest.mark.parametrize('reads_first,closes', [(False, True), (True, False)])
async def test_h1_a_replacement_for_a_refused_head_decides_the_close_again(
        reads_first, closes):
    async def replaces(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200,
                    'headers': [(b'content-length', b'2')]})
        try:
            await send({'type': 'http.response.body', 'body': b'too long',
                        'more_body': True})
        except ValueError:
            while reads_first and (await receive())['more_body']:
                pass
            await _early(scope, receive, send)

    async with served(replaces) as s:
        w = await s.wire()
        await w.send(b'POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n'
                     b'4\r\nwxyz\r\n' + (b'0\r\n\r\n' if reads_first else b''))
        first = await w.response()
        assert (first.status, first.header(b'connection')) == (
            413, b'close' if closes else None)
        if not closes:
            await w.send(b'GET / HTTP/1.1\r\nHost: x\r\n\r\n')
            assert (await w.response()).status == 413, 'the connection was not kept'


async def test_h1_an_unread_chunked_body_announces_the_close():
    async with served(_early) as s:
        w = await s.wire()
        await w.send(b'POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n'
                     b'4\r\nwxyz\r\n')
        first = await w.response()
        assert (first.status, first.header(b'connection')) == (413, b'close')
        await w.send(b'0\r\n\r\n')
        assert await asyncio.wait_for(w.reader.read(1), 5) == b''


async def test_h1_a_body_refused_for_size_announces_the_close(monkeypatch):
    _settings(monkeypatch, BB_MAX_BODY_SIZE='1024')
    app = BlackBull()

    @app.route(path='/', methods=['POST'])
    async def read(conn):
        return await conn.body()

    async with served(app) as s:
        w = await s.wire()
        await w.send(b'POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n'
                     b'800\r\n' + b'x' * 2048 + b'\r\n')
        first = await w.response()
        assert (first.status, first.header(b'connection')) == (413, b'close')


async def test_h1_a_handler_reading_after_its_response_starts_gets_the_whole_body():
    async def late_reader(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'started ', 'more_body': True})
        size, more = 0, True
        while more:
            event = await receive()
            size, more = size + len(event['body']), event['more_body']
        await send({'type': 'http.response.body', 'body': b'%d' % size})

    body = b'x' * (64 * _KIB)
    async with served(late_reader) as s:
        w = await s.wire()
        await w.send(_post(len(body)) + body[:_KIB])
        assert b'\r\nconnection:' not in await w.recv_until(b'started ')
        await w.send(body[_KIB:])
        assert await w.recv_until(b'\r\n0\r\n\r\n') == b'\r\n5\r\n65536\r\n0\r\n\r\n'
        await w.send(_post(0))
        assert (await w.response()).status == 200, 'the connection was not kept'


async def test_h1_a_client_still_uploading_past_the_bound_reads_the_response():
    body = b'x' * (256 * _KIB + 32 * _KIB)
    async with served(_early) as s:
        w = await s.wire()
        upload = asyncio.create_task(w.send(_post(len(body)) + body))
        try:
            first = await w.response()
            assert (first.status, first.header(b'connection')) == (413, b'close')
            # FIN, not a reset: a reset would discard the unread response.
            assert await asyncio.wait_for(w.reader.read(1), 5) == b''
        finally:
            upload.cancel()
            await asyncio.gather(upload, return_exceptions=True)


async def test_h1_the_drain_is_bounded_by_the_keep_alive_timeout(monkeypatch):
    _settings(monkeypatch, BB_KEEP_ALIVE_TIMEOUT='0.5')
    async with served(_early) as s:
        w = await s.wire()
        await w.send(_post(200 * _KIB))
        assert (await w.response()).status == 413
        started = time.monotonic()

        async def trickle():
            for _ in range(200):        # 1 KiB per 0.1 s: above the rate floor
                await w.send(b'x' * _KIB)
                await asyncio.sleep(0.1)

        task = asyncio.create_task(trickle())
        try:
            assert await w.closed()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert time.monotonic() - started < 3.0


# ---------------------------------------------------------------------------
# HTTP/2
# ---------------------------------------------------------------------------

def _frame(kind: int, flags: int, stream_id: int, payload: bytes = b'') -> bytes:
    return (len(payload).to_bytes(3, 'big') + bytes([kind, flags])
            + stream_id.to_bytes(4, 'big') + payload)


class _H2:
    def __init__(self, wire):
        self.wire = wire
        self.encoder = Encoder()

    async def open(self) -> None:
        await self.wire.send(_PREFACE + _frame(SETTINGS, 0, 0))

    async def request(self, sid: int, *, end_stream: bool = False) -> None:
        block = self.encoder.encode([(b':method', b'POST'), (b':path', b'/'),
                                     (b':scheme', b'http'), (b':authority', b'x')])
        await self.wire.send(_frame(
            HEADERS, END_HEADERS | (END_STREAM if end_stream else 0), sid, block))

    async def data(self, sid: int, size: int, *, frames: int = 1,
                   end_stream: bool = False) -> None:
        flags = END_STREAM if end_stream else 0
        await self.wire.send(_frame(DATA, flags, sid, b'x' * size) * frames)

    async def trailers(self, sid: int, *, end_stream: bool = True) -> None:
        await self.wire.send(_frame(
            HEADERS, END_HEADERS | (END_STREAM if end_stream else 0), sid,
            self.encoder.encode([(b'x-t', b'1')])))

    async def until(self, kind: int, sid: int | None = None) -> list:
        """Frames read up to and including the first *kind* frame on *sid*."""
        seen = []
        while True:
            frame = await read_h2_frame(self.wire.reader)
            seen.append((frame[0], frame[1], frame[2], frame[3], time.monotonic()))
            if frame[0] == kind and (sid is None or frame[2] == sid):
                return seen


def _rsts(frames, sid):
    return [int.from_bytes(f[3], 'big') for f in frames
            if f[0] == RST_STREAM and f[2] == sid]


async def _h2(s) -> _H2:
    h2 = _H2(await s.wire())
    await h2.open()
    return h2


@pytest.fixture(autouse=True)
def _h2_drain_bound(request, monkeypatch):
    """HTTP/2 tests that wait for the drain to give up bound it tightly."""
    if request.node.name.startswith('test_h2_'):
        _settings(monkeypatch, BB_KEEP_ALIVE_TIMEOUT='0.2')


async def test_h2_an_answered_request_the_peer_stops_sending_ends_with_no_error():
    async with served(_early) as s:
        h2 = await _h2(s)
        await h2.request(1)
        await h2.data(1, 100)
        frames = await h2.until(RST_STREAM, 1)
        ends = [f for f in frames if f[2] == 1 and f[1] & END_STREAM
                and f[0] in (HEADERS, DATA)]
        assert ends, 'the reset came before the response ended'
        assert _rsts(frames, 1) == [NO_ERROR]


async def test_h2_an_unbounded_keep_alive_ends_an_answered_request_at_once(monkeypatch):
    """``BB_KEEP_ALIVE_TIMEOUT=0`` leaves the drain no deadline, and HTTP/2 has
    no body-read timeout, so the request is not read on."""
    _settings(monkeypatch, BB_KEEP_ALIVE_TIMEOUT='0')
    async with served(_early) as s:
        h2 = await _h2(s)
        await h2.request(1)
        frames = await asyncio.wait_for(h2.until(RST_STREAM, 1), 2)
        assert _rsts(frames, 1) == [NO_ERROR]


async def test_h2_the_request_timeout_does_not_cut_the_drain_short(monkeypatch):
    """``BB_REQUEST_TIMEOUT`` bounds the handler, which has answered; the
    drain after it has its own bound and ends with no error."""
    _settings(monkeypatch, BB_REQUEST_TIMEOUT='0.05', BB_KEEP_ALIVE_TIMEOUT='0.3')
    async with served(_early) as s:
        h2 = await _h2(s)
        await h2.request(1)
        frames = await h2.until(RST_STREAM, 1)
        assert _rsts(frames, 1) == [NO_ERROR]


async def test_h2_a_drain_does_not_hold_the_handler_cap(monkeypatch):
    """``BB_H2_ACTIVE_STREAMS`` bounds running handlers; a drain is not one."""
    _settings(monkeypatch, BB_H2_ACTIVE_STREAMS='1', BB_H2_ACTIVE_STREAMS_1W='1',
              BB_KEEP_ALIVE_TIMEOUT='2')
    async with served(_early) as s:
        h2 = await _h2(s)
        await h2.request(1)                 # answered, then drained, never ended
        await h2.until(DATA, 1)
        started = time.monotonic()
        await h2.request(3, end_stream=True)
        await h2.until(HEADERS, 3)
        assert time.monotonic() - started < 1.0


async def test_h2_an_answered_request_is_read_to_its_end_without_a_reset():
    """Its body is credited as it is read, so a peer held by flow control
    finishes the request and reads the response (RFC 9113 §8.1)."""
    async with served(_early) as s:
        h2 = await _h2(s)
        await h2.request(1)
        for _ in range(3):                  # 3 x 48 KiB, past the 64 KiB window
            await h2.data(1, 16 * _KIB, frames=3)
            await h2.until(WINDOW_UPDATE, 1)
        await h2.data(1, 0, end_stream=True)
        await h2.wire.send(_frame(PING, 0, 0, b'p' * 8))
        frames = await h2.until(PING)
        assert _rsts(frames, 1) == []
        assert [f for f in frames if f[0] == GOAWAY] == []


async def test_h2_an_answered_body_past_the_drain_bound_is_reset_with_no_error():
    async with served(_early) as s:
        h2 = await _h2(s)
        await h2.request(1)
        sent = 0
        while True:
            await h2.data(1, 16 * _KIB, frames=3)
            sent += 48 * _KIB
            credit = 0
            while credit < 48 * _KIB:       # wait for the round to be credited
                frame = await read_h2_frame(h2.wire.reader)
                if frame[2] == 1 and frame[0] == WINDOW_UPDATE:
                    credit += int.from_bytes(frame[3], 'big')
                elif frame[2] == 1 and frame[0] == RST_STREAM:
                    break
            if frame[0] == RST_STREAM or sent > 512 * _KIB:
                break
        assert frame[0] == RST_STREAM and int.from_bytes(frame[3], 'big') == NO_ERROR
        assert sent > 256 * _KIB


async def test_h2_a_finished_request_is_not_reset():
    async with served(_early) as s:
        h2 = await _h2(s)
        await h2.request(1, end_stream=True)
        await h2.request(3)
        frames = await h2.until(RST_STREAM, 3)
        assert _rsts(frames, 1) == []


_TRAILERS = {
    # The trailing field section, its flags, and the stream's expected reset.
    'pseudo-header': ([(b':path', b'/x')], END_STREAM, [PROTOCOL_ERROR]),
    'no-end-stream': ([(b'x-t', b'1')], 0, [PROTOCOL_ERROR]),
    'well-formed': ([(b'x-t', b'1')], END_STREAM, []),
}


@pytest.mark.parametrize('after_response', [False, True])
@pytest.mark.parametrize('case', list(_TRAILERS))
async def test_h2_trailers_of_an_answered_request_are_judged(case, after_response,
                                                             monkeypatch):
    """RFC 9113 §8.1.1: a request answered before it ended is still judged
    whole, whether its last frames were read before or after the answer."""
    _settings(monkeypatch, BB_FRAME_YIELD_EVERY='1')    # the handler runs first
    fields, flags, expected = _TRAILERS[case]
    async with served(_early) as s:
        h2 = await _h2(s)
        head = h2.encoder.encode([(b':method', b'POST'), (b':path', b'/'),
                                  (b':scheme', b'http'), (b':authority', b'x')])
        trailers = _frame(HEADERS, END_HEADERS | flags, 1, h2.encoder.encode(fields))
        burst = _frame(HEADERS, END_HEADERS, 1, head) + _frame(DATA, 0, 1, b'x' * 10)
        frames = []
        if after_response:
            await h2.wire.send(burst)
            frames += await h2.until(DATA, 1)       # the response's END_STREAM
            burst = b''
        await h2.wire.send(burst + trailers + _frame(PING, 0, 0, b'p' * 8))
        frames += await h2.until(PING)
        if not expected:
            await h2.wire.send(_frame(PING, 0, 0, b'q' * 8))
            frames += await h2.until(PING)
        assert _rsts(frames, 1) == expected
        assert [f for f in frames if f[0] == GOAWAY] == []


@pytest.mark.parametrize('end', ['fin', 'goaway'])
async def test_h2_a_connection_ending_behind_an_answered_request_closes(end, monkeypatch):
    """The frame loop may stop without waiting for more input; the request it
    left unfinished must not hold the connection open."""
    _settings(monkeypatch, BB_FRAME_YIELD_EVERY='1')    # the handler runs first
    async with served(_early) as s:
        h2 = await _h2(s)
        head = h2.encoder.encode([(b':method', b'POST'), (b':path', b'/'),
                                  (b':scheme', b'http'), (b':authority', b'x')])
        burst = _frame(HEADERS, END_HEADERS, 1, head) + _frame(DATA, 0, 1, b'x' * 10)
        if end == 'goaway':
            burst += _frame(GOAWAY, 0, 0, bytes(8))
        await h2.wire.send(burst)
        if end == 'fin':
            h2.wire.half_close()
        await h2.wire.recv_all()        # times out while the connection is held


async def test_h2_data_in_flight_after_the_reset_is_ignored():
    async with served(_early) as s:
        h2 = await _h2(s)
        await h2.request(1)
        await h2.until(RST_STREAM, 1)
        await h2.data(1, 16 * _KIB, frames=3)
        await h2.wire.send(_frame(PING, 0, 0, b'p' * 8))
        frames = await h2.until(PING)
        assert [f[0] for f in frames if f[0] in (RST_STREAM, GOAWAY)] == []
        await h2.request(3, end_stream=True)
        await h2.until(HEADERS, 3)


@pytest.mark.parametrize('ending', ['trailers', 'empty-data'])
async def test_h2_the_end_of_a_request_in_flight_after_the_reset_is_ignored(ending):
    async with served(_early) as s:
        h2 = await _h2(s)
        await h2.request(1)
        await h2.until(RST_STREAM, 1)
        if ending == 'trailers':
            await h2.trailers(1)
        else:
            await h2.data(1, 0, end_stream=True)
        await h2.wire.send(_frame(PING, 0, 0, b'p' * 8))
        frames = await h2.until(PING)
        assert [f[0] for f in frames if f[0] in (RST_STREAM, GOAWAY)] == []


@pytest.mark.parametrize('late', ['headers-after-end', 'data-after-end',
                                  'data-after-headers'])
async def test_h2_frames_past_the_request_end_after_the_reset_close_the_connection(late):
    async with served(_early) as s:
        h2 = await _h2(s)
        await h2.request(1)
        await h2.until(RST_STREAM, 1)
        if late == 'headers-after-end':
            await h2.trailers(1)
            await h2.trailers(1)
        elif late == 'data-after-end':
            await h2.data(1, 0, end_stream=True)
            await h2.data(1, 0, end_stream=True)
        else:                           # a second field section is never legal
            await h2.trailers(1, end_stream=False)
            await h2.data(1, 10)
        frames = await h2.until(GOAWAY)
        assert int.from_bytes(frames[-1][3][4:8], 'big') == STREAM_CLOSED


async def test_h2_data_past_the_window_after_the_reset_is_a_flow_control_error():
    async with served(_early) as s:
        h2 = await _h2(s)
        await h2.request(1)
        await h2.until(RST_STREAM, 1)
        await h2.data(1, 16 * _KIB, frames=5)        # 80 KiB > the 64 KiB window
        frames = await h2.until(GOAWAY)
        assert int.from_bytes(frames[-1][3][4:8], 'big') == FLOW_CONTROL_ERROR


async def test_h2_ending_requests_early_does_not_spend_the_reset_budget(monkeypatch):
    _settings(monkeypatch, BB_FRAME_RATE_LIMIT='3', BB_FRAME_RATE_WINDOW='30')
    async with served(_early) as s:
        h2 = await _h2(s)
        for sid in range(1, 21, 2):
            await h2.request(sid)
            frames = await h2.until(RST_STREAM, sid)
            assert [f for f in frames if f[0] == GOAWAY] == []


async def test_h2_the_reset_waits_for_the_handler_to_finish():
    async def lingering(scope, receive, send):
        await _early(scope, receive, send)
        await asyncio.sleep(0.3)

    async with served(lingering) as s:
        h2 = await _h2(s)
        await h2.request(1)
        frames = await h2.until(RST_STREAM, 1)
        end = next(f[4] for f in frames if f[2] == 1 and f[1] & END_STREAM)
        assert frames[-1][4] - end >= 0.25


async def test_h2_a_flow_controlled_response_is_not_cut_short():
    body = b'y' * (100 * _KIB)

    async def large(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200,
                    'headers': [(b'content-length', str(len(body)).encode())]})
        await send({'type': 'http.response.body', 'body': body})

    async with served(large) as s:
        h2 = await _h2(s)
        await h2.request(1)
        received = 0
        while True:
            kind, flags, sid, payload = await read_h2_frame(h2.wire.reader)
            if sid == 1 and kind == RST_STREAM:
                break
            if sid == 1 and kind == DATA:
                received += len(payload)
                await h2.wire.send(
                    _frame(8, 0, 0, len(payload).to_bytes(4, 'big'))
                    + _frame(8, 0, 1, len(payload).to_bytes(4, 'big')))
        assert received == len(body)


_CLIENT_LATE = {
    # What the origin sends after the client's reset, and the GOAWAY code.
    'past-the-window': ([(DATA, 0, b'x' * 16 * _KIB)] * 5, FLOW_CONTROL_ERROR),
    'past-the-end': ([(HEADERS, END_HEADERS | END_STREAM, [(b'x-t', b'1')]),
                      (DATA, 0, b'x')], STREAM_CLOSED),
    'heads-before-the-end': ([(HEADERS, END_HEADERS, [(b':status', b'103')]),
                              (HEADERS, END_HEADERS, [(b':status', b'200')])], None),
}


@pytest.mark.parametrize('late', list(_CLIENT_LATE))
async def test_h2_a_client_bounds_what_follows_its_reset(late):
    """The same bounds on the client role, which resets a stream in error."""
    frames, expected = _CLIENT_LATE[late]
    goaway: asyncio.Future = asyncio.get_running_loop().create_future()
    encoder = Encoder()

    async def origin(reader, writer):
        await reader.readexactly(len(_PREFACE))
        writer.write(_frame(SETTINGS, 0, 0))
        while not goaway.done():
            kind, flags, sid, payload = await read_h2_frame(reader)
            if kind == HEADERS:
                writer.write(_frame(PRIORITY, 0, sid, b'\x00' * 4))   # §6.3: 5 octets
            elif kind == RST_STREAM:
                writer.write(b''.join(
                    _frame(k, f, sid, encoder.encode(p) if k == HEADERS else p)
                    for k, f, p in frames) + _frame(PING, 0, 0, b'p' * 8))
            elif kind == GOAWAY:
                goaway.set_result(int.from_bytes(payload[4:8], 'big'))
            elif kind == PING and flags & ACK and expected is None:
                goaway.set_result(None)

    async with peer(origin) as port:
        async with HTTP2Client('127.0.0.1', port) as client:
            request = asyncio.ensure_future(client.request('GET', '/'))
            try:
                assert await asyncio.wait_for(goaway, 3) == expected
            finally:
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
