"""The end of connections: what they had written goes out first, within bounds.

[`ClosingConnections`][] looks at every closing connection each ``TICK_S``.  A
peer keeps its connection while it takes ``FLOOR_OCTETS`` in every timeout.
"""
import asyncio
import logging
import socket
import struct
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING

from .cap_log import log_cap_hit

if TYPE_CHECKING:
    from .connection_protocol import ConnectionProtocol

logger = logging.getLogger(__name__)

TICK_S = 0.1
#: What a peer must take in one timeout.  Below a drain's demand and one TCP
#: segment, whose acknowledgement is the smallest step seen here.
FLOOR_OCTETS = 32 * 1024
#: How long to read off a peer that has everything but goes on sending, and one
#: that is silent.
LINGER_S = 30.0
LINGER_QUIET_S = 5.0
#: The second under TLS, whose peer cannot see the end before, unless its request
#: body is still open; and both while the server stops or needs the descriptor.
LINGER_BRIEF_S = 0.25

#: ``struct tcp_info``: segments not acknowledged, octets acknowledged, octets not sent.
_TCP_INFO = struct.Struct('=24xI92xQ16xI')


def _tcp_info(transport: asyncio.Transport) -> tuple[int, int, int] | None:
    """``None`` where the kernel does not tell: not Linux, or not TCP."""
    sock = transport.get_extra_info('socket')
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


class _Closing:
    __slots__ = ('taken', 'taken_at', 'empty', 'delivered_at', 'heard_at')

    def __init__(self, now: float) -> None:
        self.taken: int | None = None           # octets, when last counted as progress
        self.taken_at = now
        self.empty: int | None = None           # taken so far, when last found empty
        self.delivered_at: float | None = None
        self.heard_at = now


class ClosingConnections:
    """Bounds the closing connections of one server.

    *brief* tells whether to stop lingering with peers that have everything.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, timeout: float,
                 brief: Callable[[], bool]) -> None:
        self._loop = loop
        self._timeout = timeout
        self._brief = brief
        self._closing: dict['ConnectionProtocol', _Closing] = {}
        self._timer: asyncio.TimerHandle | None = None

    def add(self, protocol: 'ConnectionProtocol') -> None:
        self._closing[protocol] = _Closing(self._loop.time())
        if self._timer is None:
            self._timer = self._loop.call_later(TICK_S, self._tick)

    def discard(self, protocol: 'ConnectionProtocol') -> None:
        self._closing.pop(protocol, None)

    def _tick(self) -> None:
        self._timer = None
        now = self._loop.time()
        for protocol, state in list(self._closing.items()):
            self._look(protocol, state, now)
        if self._closing:
            self._timer = self._loop.call_later(TICK_S, self._tick)

    def _look(self, protocol: 'ConnectionProtocol', state: _Closing, now: float) -> None:
        transport = protocol.transport
        assert transport is not None
        buffered = transport.get_write_buffer_size()    # under TLS, not all of it
        info = _tcp_info(transport)
        if info is None:
            taken, unsent, empty = -buffered, buffered, not buffered
        else:
            unacked, taken, unsent = info
            unsent += buffered
            empty = not (unacked or unsent)
        sink = protocol.lingering
        if sink is not None and sink.heard:
            sink.heard = False
            state.heard_at = now
        if empty and state.empty == taken:
            # Twice: the loop may have had more to pass to the kernel.
            if state.delivered_at is None:
                state.delivered_at = now
            if sink is not None:
                if self._lingered(protocol, state, now):
                    protocol.shut()
                    self._closing[protocol] = _Closing(now)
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
                            limit=self._timeout, protocol='transport')
            transport.abort()

    def _lingered(self, protocol: 'ConnectionProtocol', state: _Closing, now: float) -> bool:
        assert state.delivered_at is not None
        since = now - state.delivered_at
        if self._brief():
            return since >= LINGER_BRIEF_S
        quiet = now - max(state.heard_at, state.delivered_at)
        brief = protocol.tls and not protocol.reader.body_open
        return since >= LINGER_S or quiet >= (LINGER_BRIEF_S if brief else LINGER_QUIET_S)
