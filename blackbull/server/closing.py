"""The end of connections: what they had written goes out first, within bounds.

[`ClosingConnections`][] looks at every closing connection each ``TICK_S``.  A
peer keeps its connection while it takes ``FLOOR_OCTETS`` in every timeout.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import socket
import struct
import sys
from collections.abc import Callable

from .cap_log import log_cap_hit
from .connection_protocol import ConnectionProtocol

logger = logging.getLogger(__name__)

TICK_S = 0.1
#: What a peer must take in one timeout; less than a drain demands.
FLOOR_OCTETS = 32 * 1024
#: How long to read off a peer that has everything but goes on sending, and one
#: that is silent.
LINGER_S = 30.0
LINGER_QUIET_S = 5.0
#: In place of ``LINGER_QUIET_S`` under TLS, whose peer learns of the end only
#: afterwards, unless its request body is open; in place of both while the server
#: stops or needs the descriptor.
LINGER_BRIEF_S = 0.25

#: ``struct tcp_info``: segments not acknowledged, octets acknowledged, octets not sent.
_TCP_INFO = struct.Struct('=24xI92xQ16xI')


def _tcp_info(protocol: ConnectionProtocol) -> tuple[int, int, int] | None:
    """``None`` where the kernel does not tell: not Linux, or not TCP."""
    sock = protocol.get_extra_info('socket')
    if (sys.platform != 'linux' or sock is None
            or sock.family not in (socket.AF_INET, socket.AF_INET6)):
        return None
    try:
        return _TCP_INFO.unpack(sock.getsockopt(
            socket.IPPROTO_TCP, socket.TCP_INFO, _TCP_INFO.size))
    except (OSError, struct.error):
        return None


class Sink:
    """Takes the place of a connection's ``ReadBuffer`` to throw input away."""

    __slots__ = ('heard',)
    available = 0
    _waste = memoryview(bytearray(64 * 1024))

    def __init__(self) -> None:
        self.heard = False

    def get_buffer(self, sizehint: int, want: int = 0) -> memoryview:  # noqa: ARG002
        return self._waste

    def buffer_updated(self, nbytes: int) -> int:  # noqa: ARG002
        self.heard = True
        return 0


class LingeringConnection(ConnectionProtocol):
    """A server's connection, which reads a peer that may still be sending off
    before it closes.

    A plain close would answer what still arrives with a reset, and a peer that
    gets one can lose what it has not read yet.  The Internals page states the
    rule.
    """

    closings: ClosingConnections
    connection_id: str | None = None
    #: In place of ``_rb`` while the peer is read off.
    lingering: Sink | None = None

    def close(self) -> None:
        transport = self.transport
        if transport is None or self._output is None or self._transport_lost:
            return
        self._output = None
        if not (self._eof or transport.is_closing()) and (
                self.reader.peer_sending or (self._response_written and (
                    self.reader.body_open or self._rb.available or not self._arrived))):
            self.lingering = self._rb = Sink()
            self.resume_reading()
            if not self.tls:
                transport.write_eof()       # the peer sees the end now
        else:
            self.shut()
        self._eof = True                    # what still arrives is not the reader's
        if self._waiter is not None:
            self._wake()
        if self.lingering is not None or self.tls or transport.get_write_buffer_size():
            self.closings.add(self)

    def shut(self) -> None:
        self.lingering = None
        super().shut()

    def eof_received(self) -> bool:
        keep_open = super().eof_received()
        if self.lingering is not None:
            self.shut()
        return keep_open


class _Closing:
    __slots__ = ('taken', 'taken_at', 'empty', 'delivered_at', 'heard_at')

    def __init__(self, now: float) -> None:
        self.taken: int | None = None           # octets, when last counted as progress
        self.taken_at = now
        self.empty: int | None = None           # taken so far, when last found empty
        self.delivered_at: float | None = None
        self.heard_at = now                     # only once delivered


class ClosingConnections:
    """Bounds the closing connections of one server.

    *brief* tells whether to stop lingering with peers that have everything.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, timeout: float,
                 brief: Callable[[], bool]) -> None:
        self._loop = loop
        self._timeout = timeout
        self._brief = brief
        self._closing: dict[LingeringConnection, _Closing] = {}
        self._timer: asyncio.TimerHandle | None = None

    def add(self, protocol: LingeringConnection) -> None:
        self._closing[protocol] = _Closing(self._loop.time())
        if self._timer is None:
            # It serves every connection, so it must not run in this one's context.
            self._timer = self._loop.call_later(TICK_S, self._tick,
                                                context=contextvars.Context())

    def discard(self, protocol: asyncio.BaseProtocol) -> None:
        self._closing.pop(protocol, None)

    def _tick(self) -> None:
        self._timer = self._loop.call_later(TICK_S, self._tick) if self._closing else None
        now = self._loop.time()
        for protocol, state in list(self._closing.items()):
            self._look(protocol, state, now)

    def _look(self, protocol: LingeringConnection, state: _Closing, now: float) -> None:
        sink = protocol.lingering
        if sink is not None and state.delivered_at is not None:
            if sink.heard:
                sink.heard = False
                state.heard_at = now
            if self._lingered(protocol, now - state.delivered_at, now - state.heard_at):
                protocol.shut()
                self._closing[protocol] = _Closing(now)
            return
        transport = protocol.transport
        assert transport is not None
        buffered = transport.get_write_buffer_size()    # under TLS, not all of it
        info = _tcp_info(protocol)
        if info is None:
            taken, unsent, empty = -buffered, buffered, not buffered
        else:
            unacked, taken, unsent = info
            unsent += buffered
            empty = not (unacked or unsent)
        if empty and state.empty == taken:
            # Twice: the loop may have had more to pass to the kernel.
            if sink is not None:
                sink.heard = False
                state.delivered_at = state.heard_at = now
                return
            if info is not None:
                transport.abort()       # the peer owes no close_notify (RFC 8446 6.1)
                return
        state.empty = taken if empty else None
        if state.taken is None or taken - state.taken >= FLOOR_OCTETS:
            state.taken, state.taken_at = taken, now
        elif now - state.taken_at >= self._timeout:
            if unsent:
                logger.warning(
                    'closing: dropped a connection with output unsent; its peer '
                    'took less than %d octets in %.1fs', FLOOR_OCTETS, self._timeout)
                log_cap_hit('write_timeout', requested=self._timeout,
                            limit=self._timeout, protocol='transport',
                            connection_id=protocol.connection_id)
            transport.abort()

    def _lingered(self, protocol: LingeringConnection, waited: float, quiet: float) -> bool:
        if self._brief():
            return waited >= LINGER_BRIEF_S
        brief = protocol.tls and not protocol.reader.body_open
        return waited >= LINGER_S or quiet >= (LINGER_BRIEF_S if brief else LINGER_QUIET_S)
