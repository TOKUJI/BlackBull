"""Unit tests for the ``BaseSender._write_many`` size gate.

Background (protocol-layer audit 2026-07-12): the v0.33.1 → v0.51.0 HttpArena
regression was root-caused to protocol senders handing small ``(head, body)``
/ ``(header, payload)`` pairs to ``transport.writelines``.  On CPython's
selector transport, ``writelines`` costs more than ``join + write()`` for
small payloads (memoryview allocations, ``sendmsg`` setup, and — under
backpressure — a send attempt plus writer re-registration on *every* call).
Measured breakeven on a drained socketpair: join wins ≤ 16 KiB, vectored wins
≥ 64 KiB.

The fix moves the transport strategy into ``BaseSender._write_many``: parts
totalling at most ``_VECTORED_JOIN_THRESHOLD`` bytes are joined and sent via
``write()``; larger payloads keep the vectored ``writelines`` path (saves the
full-body memcpy on the static-file cache-hit path).  Protocol senders keep
expressing *what* they have (``_write_many((a, b))``), not *how* to send it.
"""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from blackbull import BlackBull
from blackbull.native import NativeResponse
from blackbull.server.sender import (
    _VECTORED_JOIN_THRESHOLD,
    AbstractWriter,
    AsyncioWriter,
    HTTP1Sender,
)
from tests.harness import served
from tests.integration.test_h2_send_order import Client, WINDOW


class _RecordingWriter(AbstractWriter):
    """AbstractWriter double that records which write method was used."""

    def __init__(self, fail_with: Exception | None = None):
        self.write_calls: list[bytes] = []
        self.writelines_calls: list[tuple[bytes, ...]] = []
        self._fail_with = fail_with

    async def write(self, data: bytes) -> None:
        if self._fail_with is not None:
            raise self._fail_with
        self.write_calls.append(bytes(data))

    async def writelines(self, parts) -> None:
        if self._fail_with is not None:
            raise self._fail_with
        self.writelines_calls.append(tuple(bytes(p) for p in parts))


def _sender(writer: AbstractWriter) -> HTTP1Sender:
    # HTTP1Sender is the lightest concrete BaseSender; _write_many lives on
    # the base class.
    return HTTP1Sender(writer)


@pytest.mark.asyncio
async def test_small_parts_are_joined_into_a_single_write():
    writer = _RecordingWriter()
    head, body = b'HTTP/1.1 200 OK\r\n\r\n', b'ok'

    await _sender(writer)._write_many((head, body))

    assert writer.write_calls == [head + body]
    assert writer.writelines_calls == []


@pytest.mark.asyncio
async def test_total_at_threshold_still_joins():
    writer = _RecordingWriter()
    head = b'H' * 100
    body = b'x' * (_VECTORED_JOIN_THRESHOLD - 100)

    await _sender(writer)._write_many((head, body))

    assert writer.write_calls == [head + body]
    assert writer.writelines_calls == []


@pytest.mark.asyncio
async def test_total_above_threshold_stays_vectored():
    writer = _RecordingWriter()
    head = b'H' * 100
    body = b'x' * _VECTORED_JOIN_THRESHOLD  # total = threshold + 100

    await _sender(writer)._write_many((head, body))

    assert writer.write_calls == []
    assert writer.writelines_calls == [(head, body)]


@pytest.mark.asyncio
async def test_join_path_wire_bytes_match_vectored_path():
    """Byte-level equivalence: both paths must put identical bytes on the wire."""
    small = _RecordingWriter()
    large = _RecordingWriter()
    head = b'H' * 64

    await _sender(small)._write_many((head, b'x' * 16))
    await _sender(large)._write_many((head, b'x' * (_VECTORED_JOIN_THRESHOLD + 1)))

    assert small.write_calls[0] == head + b'x' * 16
    assert b''.join(large.writelines_calls[0]) == head + b'x' * (_VECTORED_JOIN_THRESHOLD + 1)


@pytest.mark.asyncio
async def test_join_path_keeps_peer_close_tolerance():
    """_guarded_write semantics survive the gate: a peer reset on the joined
    write marks the sender closed and drops the write silently."""
    writer = _RecordingWriter(fail_with=ConnectionResetError('peer reset'))
    sender = _sender(writer)

    await sender._write_many((b'head', b'body'))   # must not raise

    assert sender._closed is True


# ---------------------------------------------------------------------------
# The other half of the gate: it has to *work*, not just decide correctly.
# ---------------------------------------------------------------------------

class TestGateOverARealSocket:
    """Everything above drives a recording double, which answers "did the gate
    pick the right branch" and cannot answer "does the branch it picked run".

    The distinction is not academic: the vectored branch reaches
    ``AsyncioWriter.writelines`` → the underlying writer's ``writelines``, and
    when the server moved from ``StreamWriter`` to a ``BufferedProtocol`` that
    method stopped existing.  Every response over 32 KiB became a 500, with
    the whole suite green — the gate tests passed on a double that had the
    method, and no end-to-end test sent a body big enough to take the branch.

    So this one sends real bodies over a real socket, straddling the
    threshold, through the production accept path.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', [
        _VECTORED_JOIN_THRESHOLD // 2,      # join branch
        _VECTORED_JOIN_THRESHOLD * 4,       # vectored branch
    ], ids=['join', 'vectored'])
    async def test_body_round_trips_on_both_branches(self, size):
        import httpx  # noqa: PLC0415

        from blackbull import BlackBull  # noqa: PLC0415
        from blackbull.testing.native import NativeTestServer  # noqa: PLC0415

        app = BlackBull()

        @app.route(path='/body')
        async def _body():
            return b'x' * size

        async with NativeTestServer(app) as srv:
            async with httpx.AsyncClient(base_url=srv.url, timeout=10) as c:
                r = await c.get('/body')

        assert r.status_code == 200, (
            f'{size} B body came back {r.status_code}, not 200 — the '
            f'{"vectored" if size > _VECTORED_JOIN_THRESHOLD else "join"} '
            f'branch of the gate is broken on the real transport')
        assert len(r.content) == size
        assert r.content == b'x' * size

    @pytest.mark.asyncio
    @pytest.mark.parametrize('size', [
        _VECTORED_JOIN_THRESHOLD // 2,      # join branch
        _VECTORED_JOIN_THRESHOLD * 4,       # vectored branch
    ], ids=['join', 'vectored'])
    async def test_websocket_message_round_trips_on_both_branches(self, size):
        """The WebSocket sender goes through the same gate, and failed worse.

        A missing ``writelines`` gave HTTP a 500 the caller could see; here the
        frame simply never reached the wire and ``receive()`` returned an empty
        payload, so a large message was *silently* lost.  Both arms of the gate
        are exercised because a regression that breaks only the large one is
        exactly the shape that got through.
        """
        from blackbull import BlackBull  # noqa: PLC0415
        from blackbull.client.websocket import WebSocketClient  # noqa: PLC0415
        from blackbull.testing.native import NativeTestServer  # noqa: PLC0415
        from blackbull.utils import Scheme  # noqa: PLC0415

        app = BlackBull()

        @app.route(path='/ws', scheme=Scheme.websocket)
        async def _ws(conn, receive, send):
            await receive()                                # websocket.connect
            await send({'type': 'websocket.accept'})
            event = await receive()
            await send({'type': 'websocket.send',
                        'bytes': b'z' * int(event['text'])})

        async with NativeTestServer(app) as srv:
            async with WebSocketClient('127.0.0.1', srv.port) as client:
                ws = await client.connect('/ws')
                await ws.send_text(str(size))
                message = await asyncio.wait_for(ws.receive(), timeout=10)

        assert len(message) == size, (
            f'a {size} B WebSocket message came back '
            f'{len(message)} B — the '
            f'{"vectored" if size > _VECTORED_JOIN_THRESHOLD else "join"} '
            f'branch of the gate drops frames on the real transport')


@pytest.mark.asyncio
async def test_http1_trailers_are_one_write():
    app = BlackBull()
    trailers = [(b'x-%d' % n, b'v') for n in range(8)]

    @app.route(path='/')
    async def answer(conn, receive, send):
        await send(NativeResponse(status=200, header=[], expects_trailers=True,
                                  body=b'ok', more_body=True))
        await send(NativeResponse(trailers=trailers))

    async with served(app) as server:
        wire = await server.wire()
        with patch.object(AsyncioWriter, 'write', autospec=True,
                          side_effect=AsyncioWriter.write) as write:
            await wire.send(b'GET / HTTP/1.1\r\nHost: a\r\nTE: trailers\r\n\r\n')
            response = await wire.response()
        assert response.status == 200
        assert response.body == b'ok'
        assert response.trailers == trailers
        assert write.call_args.args[1] == (
            b'0\r\n' + b''.join(k + b': ' + v + b'\r\n' for k, v in trailers) + b'\r\n')


@pytest.mark.asyncio
async def test_an_http2_body_is_written_as_far_as_credit_goes_in_bounded_writes():
    app = BlackBull()
    size = 17 * 1024 * 1024
    body = bytes(range(251)) * (size // 251 + 1)
    body = body[:size]

    @app.route(path='/')
    async def answer(conn, receive, send):
        await send(NativeResponse(status=200, header=[], body=body))

    async with served(app) as server:
        wire = await server.wire()
        client = Client(wire)
        await client.start(window=size)
        await client.allow(0, size - WINDOW)
        with patch.object(AsyncioWriter, 'writelines', autospec=True,
                          side_effect=AsyncioWriter.writelines) as writes:
            await client.get(1, '/')
            await client.read(lambda: 1 in client.heads)
            assert client.heads[1][':status'] == '200'
            await client.expect_data(1, body)
        sizes = [sum(map(len, call.args[1])) for call in writes.call_args_list]
        assert sum(sizes) >= size + 9 * (size // 16384)
        assert len(sizes) == size // (64 * 1024)
        assert max(sizes) <= 64 * 1024 + 1024
