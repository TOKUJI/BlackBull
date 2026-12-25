"""RFC 8441 byte-stream adapters. Reuse the HTTP/2 connection
factory and flow control; do not create another HPACK context.
"""
import asyncio
from collections import deque
from typing import Awaitable, Callable

from .recipient import AbstractReader, IncompleteReadError
from .sender import AbstractWriter, FlowControlStalled
from ..native import NativeResponse
from ..request import ClientDisconnected
from ..protocol.frame_types import Data, ErrorCodes


class HTTP2StreamReader(AbstractReader):
    """One stream's DATA as the WebSocket codec's byte stream, in either role.

    Credit returns as octets are consumed, padding included, so at most
    *budget* octets are ever unconsumed and DATA past that is refused.
    Buffered octets a pending read has committed to count as consumed before
    it waits: otherwise a read longer than the window waits forever.
    """

    def __init__(self, budget: int,
                 credit: Callable[[int], Awaitable[None]]) -> None:
        self._buf = bytearray()
        self._eof = False
        self._arrival = asyncio.Event()
        self._budget = budget
        self._credit = credit
        self._uncredited = 0   # window octets received and not yet credited
        self._owed = 0         # of those, consumed (or padding): creditable now
        self._ahead = 0        # buffered octets already counted in _owed

    def put_DATAFrame(self, frame: Data) -> ErrorCodes | None:
        """Buffer *frame*, or return the code to reset the stream with."""
        if self._uncredited + frame.length > self._budget:
            return ErrorCodes.FLOW_CONTROL_ERROR
        self._uncredited += frame.length
        self._owed += frame.length - len(frame.payload)
        self._buf += frame.payload
        if frame.end_stream:
            self._eof = True
        self._arrival.set()
        return None

    @property
    def ended(self) -> bool:
        return self._eof

    @property
    def full(self) -> bool:
        return self._uncredited + 8 > self._budget      # no room for a PONG

    def buffered_len(self) -> int:
        return len(self._buf)

    def peek(self, n: int) -> bytes:
        return bytes(self._buf[:n])

    def put_disconnect(self, *, peer: bool = False) -> None:
        self._eof = True
        self._arrival.set()

    def connection_lost(self) -> None:
        """Nothing to add: the disconnect ends the session."""

    def take_uncredited(self) -> int:
        """Return and clear the credit never returned; the stream is being released."""
        n = self._uncredited
        self._uncredited = self._owed = 0
        self._ahead = len(self._buf)
        return n

    async def readexactly(self, n: int) -> bytes:
        while len(self._buf) < n:
            if self._eof:
                raise IncompleteReadError(bytes(self._buf))
            self._arrival.clear()
            self._owed += len(self._buf) - self._ahead
            self._ahead = len(self._buf)
            await self._flush()
            await self._arrival.wait()   # cleared first: arrivals during the flush count
        if n > self._ahead:
            self._owed += n - self._ahead
            self._ahead = n
        if self._owed * 2 >= self._budget:
            await self._flush()
        # Taken last: a read cancelled in the flush leaves its octets.
        out = bytes(self._buf[:n])
        del self._buf[:n]
        self._ahead -= n
        return out

    async def read(self, n: int) -> bytes:
        return await self.readexactly(n)

    async def _flush(self) -> None:
        n, self._owed = self._owed, 0
        if n:
            self._uncredited -= n
            await self._credit(n)


class HTTP2WSWriter(AbstractWriter):
    """AbstractWriter that sends WebSocket frame bytes as HTTP/2 DATA frames.

    Delegates to an HTTP2Sender so HTTP/2 flow control (RFC 7540 §6.9) is
    honoured transparently. close() sends an empty DATA+END_STREAM to signal
    orderly HTTP/2 stream termination (RFC 8441 §5), and ends *reader*.

    Writes take turns in the order they come: neither a PONG nor the end of the
    stream may split a message, nor wait for a handler that sends without a pause.
    """

    #: A write waits for flow-control credit between DATA frames.
    waits_mid_write = True

    def __init__(self, stream_sender, reader: HTTP2StreamReader | None = None) -> None:
        self._sender = stream_sender
        self._reader = reader
        self._ended: bool = False
        self._writing = False
        self._waiting: deque[asyncio.Future] = deque()

    async def _next_turn(self) -> None:
        turn = asyncio.get_running_loop().create_future()
        self._waiting.append(turn)
        try:
            await turn
        except asyncio.CancelledError:
            if not turn.cancelled():
                self._pass_turn()
            raise

    def _pass_turn(self) -> None:
        """Give the turn to the first that waits: no write that comes now may take it."""
        while self._waiting:
            turn = self._waiting.popleft()
            if not turn.done():
                turn.set_result(None)
                return
        self._writing = False

    async def write(self, data: bytes) -> None:
        # Framework-owned producer on BlackBull's own send path: native, like
        # StaticFiles and CORS.  The header arm went out with the RFC 8441
        # handshake, so these carry a body arm only; ``more_body`` keeps
        # END_STREAM withheld and the session open.
        if self._writing:
            await self._next_turn()
        self._writing = True
        try:
            await self._sender(NativeResponse(body=data, more_body=True))
        except (ClientDisconnected, FlowControlStalled):
            self.peer_gone = True
        finally:
            if self._waiting:
                self._pass_turn()
            else:
                self._writing = False

    async def close(self) -> None:
        if self._writing:
            await self._next_turn()
        self._writing = True
        try:
            if self._ended:
                return
            self._ended = True
            await self._sender(NativeResponse(body=b'', more_body=False))
        except ClientDisconnected:
            pass  # no stream end to send to a gone peer
        finally:
            self._pass_turn()
        if self._reader is not None:
            self._reader.put_disconnect()

    async def send_denial(self, event: NativeResponse) -> None:
        await self._sender(event)
        if event.body is not None and not event.more_body:
            self._ended = True
