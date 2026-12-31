"""Protocol receive channels.

Native next_chunk returns bytes or None; ASGI __call__ returns events.
Both share completion state. HTTP/1.1 after_dispatch determines whether to
reuse, drain or close; never reuse a framing-invalid stream.
"""
import asyncio
import contextlib
from abc import ABC, abstractmethod
from collections import deque
from functools import partial
from http import HTTPStatus
from time import monotonic as _monotonic
from typing import Any, Awaitable, Callable, Coroutine, NoReturn, Optional

from ..protocol.http1 import (ChunkedDecoder, FieldsTooLarge, IncompleteReadError,
                              MessageError)
from .cap_log import log_cap_hit
from . import deadline as _deadline
from .deadline import Deadline, ReadDeadline
from .sender import AbstractWriter, AsyncioWriter, WebSocketSender
from .ws_codec import (
    FramePayloadTooLarge, InvalidFrameLength, MessageTooLarge, WSOpcode,
    MAX_CONTROL_PAYLOAD, WSFrameHeader, close_payload, encode_frame, parse_close,
    read_extended_length, read_frame_header, read_payload,
)
from .constants import WSCloseCode
from .rate_window import ByteRateFloor, RateWindow
from ..asgi import ASGIEvent
from ..env import get_settings
from ..connection import Connection, disconnected, mark_disconnected
from ..request import ClientDisconnected, OneReader, client_gone
from ..protocol.frame_types import FrameBase, Data, DEFAULT_INITIAL_WINDOW_SIZE, ErrorCodes
from ..event import Event, EventDispatcher
from ..utils import create_eager_task
import logging

logger = logging.getLogger(__name__)

_READ_LOOP_JOIN_TIMEOUT = 5.0

# Defaults behind BB_STREAM_QUEUE_DEPTH / BB_WS_QUEUE_DEPTH (see
# docs/reference/env-vars.md); ``WebSocketRecipient`` documents the two modes.
_HTTP2_STREAM_QUEUE_DEPTH = 64
_WS_EVENT_QUEUE_DEPTH = 256
# Messages read while the handler does not read stop here, or at the depth above.
_WS_AHEAD_OCTETS = 64 * 1024
_WS_READ_INLINE = 0

CONNECTION_REUSABLE = 0
CONNECTION_NEEDS_DRAIN = 1
CONNECTION_MUST_CLOSE = 2

#: Unread request body read after a response so the connection survives
#: (net/http's ``maxPostHandlerReadBytes``); also bounded by keep_alive_timeout.
_MAX_KEEPALIVE_DRAIN = 256 * 1024


async def drain_body(next_chunk: Callable[[], Awaitable[bytes | None]],
                     limit: float) -> bool:
    """Read and discard the body a handler left unread: at most
    ``_MAX_KEEPALIVE_DRAIN`` bytes within *limit* seconds (0: unbounded).

    True once the body ended or the peer left; False past either bound or a
    body limit.
    """
    # Lazily: ``router`` cannot be imported at module scope (see _body_error).
    from ..router import HTTPException  # noqa: PLC0415
    drained = 0
    try:
        async with asyncio.timeout(limit or None):
            while (chunk := await next_chunk()) is not None:
                drained += len(chunk)
                if drained > _MAX_KEEPALIVE_DRAIN:
                    return False
    except ClientDisconnected:
        return True
    except (TimeoutError, HTTPException):
        # A body limit is not raised here: no request is left to answer.
        return False
    return True


# Frame-COUNT total for a consume-credited stream queue, whose byte total is the
# advertised inbound window.  A conformant peer may legally burst that window as
# 1-byte frames, so the count sits far above it; what it refuses is the
# zero/tiny-frame flood (CVE-2019-9518) no byte budget can see.
_EVENT_CAP_MULTIPLIER = 16

# WebSocket end sentinel; its close code is ``terminal_code``.
_WS_CLOSED = object()


def _ws_disconnect(code: int | None, reason: str | None = None):
    from ..websocket import WebSocketDisconnect  # noqa: PLC0415
    return WebSocketDisconnect(code or WSCloseCode.ABNORMAL, reason)


# RFC 6455 §5.5 control opcodes.
_WS_CONTROL_OPS = (WSOpcode.CLOSE, WSOpcode.PING, WSOpcode.PONG)


# ---------------------------------------------------------------------------
# Reader abstraction
# ---------------------------------------------------------------------------

def _body_error(status: HTTPStatus, detail: str):
    from ..router import _RequestBodyError  # noqa: PLC0415
    return _RequestBodyError(status, detail)


# MAL-CHUNK-EXT-64K (CVE-2023-39326 class) — the bound on one chunk-size or
# trailer line, the BB_HEADER_MAX_LINE default: nothing legitimate needs more.
_CHUNK_LINE_MAX = 8192


class ReadEvicted(Exception):
    """The request this read belongs to has ended."""


class ProtocolError(Exception):
    """Raised when a WebSocket protocol violation is detected (RFC 6455).

    ``close_code`` is the RFC 6455 §7.4 status code that should appear in
    the CLOSE frame sent to the peer.  Defaults to 1002 (PROTOCOL_ERROR);
    UTF-8 violations use 1007.
    """
    def __init__(self, message: str, close_code: int = 1002):
        super().__init__(message)
        self.close_code = close_code


class AbstractReader(ABC):
    """Protocol-agnostic async byte-source.

    Mirrors ``AbstractWriter`` on the receive side.  Implementations wrap a
    concrete transport so that ``BaseRecipient`` subclasses stay runtime-agnostic.
    """

    @abstractmethod
    async def read(self, n: int) -> bytes: pass

    #: A task is waiting for input.  A reader that sets this has ``evict``.
    waiting = False

    #: Nothing more will arrive; what did may still be buffered.
    ended = False

    #: The peer can send no more until something is read.
    full = False

    #: Raises an exception from that wait; ``None`` for a reader that cannot.
    fail_wait: Callable[[BaseException], bool] | None = None

    def has_buffered(self) -> bool:
        """True when bytes are already buffered, so a read need not block.
        Default: a reader that cannot tell says ``False``."""
        return False

    def buffered_len(self) -> int:
        """Bytes currently buffered, unconsumed.  Default 0."""
        return 0

    def peek(self, n: int) -> bytes:
        """Up to *n* buffered bytes without consuming them."""
        raise NotImplementedError(f'{type(self).__name__} cannot peek')

    async def fill(self, n: int) -> bool:
        """Buffer *n* bytes for [`peek`][]; return False on early EOF."""
        raise NotImplementedError(f'{type(self).__name__} cannot peek')

    def watch_loss(self, callback: Callable[[], None] | None) -> None:
        """Call *callback* once nothing can reach the peer; ``None`` stops.
        Default: a reader that cannot tell never calls it."""

    def at_eof(self) -> bool:
        """Return True once the peer has closed and the buffer is drained.

        Default ``False`` (callers that need EOF detection — e.g. a long-lived
        raw-protocol read loop — should use a reader that overrides this).
        """
        return False

    async def readuntil(self, sep: bytes, limit: int = 0) -> bytes:
        """Read through *sep*; *limit* > 0 bounds it ([`ReadLimitExceeded`][blackbull.protocol.http1.ReadLimitExceeded])."""
        raise NotImplementedError(f'{type(self).__name__} cannot read lines')

    async def readexactly(self, n: int) -> bytes:
        """Read exactly *n* bytes.  Default: accumulate via ``read``.
        Concrete transport readers override this."""
        buf = bytearray()
        while len(buf) < n:
            chunk = await self.read(n - len(buf))
            if not chunk:
                break
            buf += chunk
        return bytes(buf)

    async def read_head(self, limit: int) -> bytes:
        """One message head — start line, field lines, terminator included.

        Three outcomes, because the caller answers each differently:

        * a complete head → returned;
        * EOF before a single byte of it → ``b''``, an idle close;
        * EOF part-way through → [`IncompleteReadError`][] carrying the
          partial, which is a truncated request and not an idle close.

        *limit* bounds the whole head and is what stops an unbounded read; 0
        disables it, and an overrun raises [`ReadLimitExceeded`][blackbull.protocol.http1.ReadLimitExceeded].

        The Internals page argues why this is a contract every reader meets
        rather than a capability the caller sniffs for.
        """
        raise NotImplementedError(f'{type(self).__name__} cannot read lines')


class FragmentAssembler:
    """Assemble data frames into (opcode, payload, compressed), or None until complete.

    Reject continuation without an opener, a new opener during assembly, and RSV1
    on continuations. max_total=0 disables the pre-append size cap; breaches raise
    MessageTooLarge for CLOSE 1009. This cap bounds compressed bytes; inflation
    requires its own bound.
    """

    def __init__(self, max_total: int = 0) -> None:
        self._max_total = max_total
        self._opcode: int | None = None
        self._buf: bytearray | None = None
        # RSV1 of the message-opener frame (RFC 7692: only the first frame of a
        # compressed message carries RSV1=1; continuations keep it clear).
        self._compressed: bool = False

    @property
    def in_progress(self) -> bool:
        return self._opcode is not None

    def feed(self, opcode: int, payload: bytes, fin: bool, rsv1: bool = False
             ) -> tuple[int, bytes, bool] | None:
        """Feed one frame; return ``(message_opcode, full_payload, compressed)`` on completion, else ``None``."""
        if opcode == WSOpcode.CONTINUATION:
            if not self.in_progress:
                raise ProtocolError(
                    'CONTINUATION frame received with no fragmentation in progress'
                )
            if rsv1:
                # RFC 7692 §6: RSV1 MUST be clear on continuation frames.
                raise ProtocolError(
                    'CONTINUATION frame with RSV1 set is a protocol violation'
                )
            assert self._buf is not None
            assert self._opcode is not None
            if self._max_total and len(self._buf) + len(payload) > self._max_total:
                raise MessageTooLarge(len(self._buf) + len(payload),
                                      self._max_total)
            self._buf += payload
            if fin:
                result = (self._opcode, bytes(self._buf), self._compressed)
                self._opcode = None
                self._buf = None
                self._compressed = False
                return result
            return None
        else:
            if self.in_progress:
                raise ProtocolError(
                    'New data frame received while a fragmented message is in progress'
                )
            if fin:
                return (opcode, payload, rsv1)
            # The opener is bounded too — the continuation check runs on the
            # *next* frame, so without this the frame cap would stand in for the
            # message total (security-model.md §The invariant).
            if self._max_total and len(payload) > self._max_total:
                raise MessageTooLarge(len(payload), self._max_total)
            self._opcode = opcode
            self._buf = bytearray(payload)
            self._compressed = rsv1
            return None


# ---------------------------------------------------------------------------
# Recipient hierarchy
# ---------------------------------------------------------------------------

class BaseRecipient(ABC):
    """Abstract base for ASGI-event receive callables.

    ``__call__`` returns an ASGI event dict appropriate to the protocol:
      - HTTP: ``{'type': 'http.request', 'body': ..., 'more_body': False}``
      - WebSocket: ``{'type': 'websocket.connect'}``,
                   ``{'type': 'websocket.receive', ...}``, or
                   ``{'type': 'websocket.disconnect', ...}``

    The actual byte transport is hidden behind ``AbstractReader`` so the
    recipient logic is decoupled from asyncio internals.
    """

    def __init__(self, reader: AbstractReader | None):
        self._reader = reader

    @abstractmethod
    async def __call__(self) -> dict: pass


class HTTP1Recipient(OneReader, BaseRecipient):
    """Yield lazy HTTP/1.1 request-body slices as http.request events.

    *framing* is ``request_framing(conn.headers)``, already validated; the body
    is read by it, not by the headers again. After the terminal body event,
    subsequent calls return http.disconnect.
    """

    _reader: AbstractReader  # narrows BaseRecipient._reader from AbstractReader | None

    def __init__(self, reader: AbstractReader, conn: Connection,
                 *, body_timeout: float = 0.0,
                 chunk_size: int | None = None,
                 chunk_max: int | None = None,
                 max_body: int | None = None,
                 min_rate: float | None = None,
                 min_rate_grace: float | None = None,
                 framing: tuple[int | None, bool]):
        super().__init__(reader)
        # ``chunk_size`` slices a chunked body, ``chunk_max`` bounds one
        # transport-paced Content-Length read; see docs/reference/env-vars.md.
        # All five fall back to settings when a caller does not inject them.
        if (chunk_size is None or chunk_max is None or max_body is None
                or min_rate is None or min_rate_grace is None):
            _s = get_settings()
            if chunk_size is None:
                chunk_size = _s.body_chunk_size
            if chunk_max is None:
                chunk_max = _s.body_chunk_max
            if max_body is None:
                max_body = _s.max_body_size
            if min_rate is None:
                min_rate = _s.min_body_rate
            if min_rate_grace is None:
                min_rate_grace = _s.min_body_rate_grace
        self._chunk_size = chunk_size
        # ``BB_MAX_BODY_SIZE``, counted on the octets rather than on the
        # declaration, so a directly-driven recipient or an external ASGI host
        # gets the same ceiling the actor applies at head time.
        self._max_body = max_body
        # ``BB_MIN_BODY_RATE`` / ``BB_MIN_BODY_RATE_GRACE`` — the anti-trickle
        # floor a per-read deadline cannot express; see env-vars.md.
        self._min_rate = min_rate
        self._min_rate_grace = min_rate_grace
        self._chunk_max = max(chunk_max, 1)
        # ``BB_BODY_TIMEOUT``, applied per ``_read_with_timeout`` call — which is
        # per *slice* on both framings; see env-vars.md.
        self._body_timeout = body_timeout
        self._deadline = (ReadDeadline(reader.fail_wait)
                          if body_timeout > 0 and reader.fail_wait is not None else None)
        self.bind(conn, framing)

    def bind(self, conn: Connection,
             framing: tuple[int | None, bool]) -> 'HTTP1Recipient':
        """Point this recipient at *conn*, the next request on the connection,
        whose body framing is *framing*: ``(Content-Length or None, chunked)``
        as ``http1_actor.request_framing`` returned it.

        The reader, chunk size, and deadline are properties of the connection
        and survive; the per-request state starts over.  One
        recipient per connection is safe only because HTTP/1.1 dispatches one
        request at a time — **not** for HTTP/2, whose streams are concurrent.

        The split is the whole contract: any per-request field left out of this
        method would leak from request N into request N+1, so new state belongs
        here, not in ``__init__``.
        """
        # Do not retain conn: it binds this recipient as _receive.
        # Keep only the path for diagnostics to avoid a request reference cycle.
        self._req_path: str | None = conn.path
        self._content_length, self._chunked = framing
        # Per request: an inherited half-read chunk would splice request N's
        # body into request N+1.
        self._decoder = None
        self._done = False
        self._body_seen = 0
        # Transport-wait seconds only, never the handler's own — the delivery
        # rate's denominator (env-vars.md, ``BB_MIN_BODY_RATE_GRACE``).
        self._body_wait = 0.0
        self._judged_wait = 0.0
        self._rate_floor = None         # made on the first body chunk
        # Makes the error every read raises once one has failed.
        self._failure: Callable[[], Exception] | None = None
        #: The connection ended before the body did.
        self.peer_left = False
        return self

    @property
    def must_close(self) -> bool:
        """This connection cannot carry another request.

        A body that broke its framing, or was refused for size, rate or time,
        leaves bytes that are the peer's to choose.  Parsing them as the next
        request line is the request-smuggling shape — so the answer is to
        close, not to resynchronise.
        """
        return self._failure is not None

    def _fail(self, error: Callable[[], Exception]) -> Exception:
        self._failure = error
        return error()

    def drain_settles(self) -> bool:
        """Whether the drain after the response can ready the connection for
        another request: the body was read, there is none, or a Content-Length
        body has at most ``_MAX_KEEPALIVE_DRAIN`` left.  An open chunked body,
        whose size is unknown, a refused one and a broken one cannot."""
        if self.must_close:
            return False
        if self._done or not (self._chunked or self._content_length):
            return True
        # ``_content_length`` counts down as the body is read: it is the rest.
        return not self._chunked and self._content_length <= _MAX_KEEPALIVE_DRAIN

    def after_dispatch(self) -> int:
        """What the connection should do now the handler has answered.

        One of ``CONNECTION_REUSABLE``, ``CONNECTION_NEEDS_DRAIN`` (an unread
        body stands between here and the next request), or
        ``CONNECTION_MUST_CLOSE``.
        """
        if self._failure is not None:
            return CONNECTION_MUST_CLOSE
        if not self._done and (self._chunked or bool(self._content_length)):
            return CONNECTION_NEEDS_DRAIN
        return CONNECTION_REUSABLE

    async def _next_chunked(self) -> bytes | None:
        decoder = self._decoder
        if decoder is None:
            decoder = self._decoder = ChunkedDecoder(
                self._reader, self._read_with_timeout, line_max=_CHUNK_LINE_MAX,
                slice_max=self._chunk_size)
        try:
            data = await decoder.next()
        except FieldsTooLarge as exc:
            log_cap_hit('h1_chunk_line_length', requested=exc.length,
                        limit=_CHUNK_LINE_MAX, scope_path=self._req_path,
                        protocol='http1')
            raise self._fail(partial(
                _body_error, HTTPStatus.BAD_REQUEST,
                'chunk framing line exceeds length limit')) from None
        except MessageError as exc:
            raise self._fail(partial(
                _body_error, HTTPStatus.BAD_REQUEST, str(exc))) from None
        if data is None:
            self._done = True
            return None
        return self._account(data)

    def _account(self, chunk: bytes) -> bytes:
        """Weigh *chunk* against the two body limits, giving up if it fails one.

        Every delivered octet passes through here on both framings, so the
        limits belong to the recipient rather than to whichever caller drives it.
        Both verdicts are permanent for the connection ([`must_close`][]).

        They answer differently, and that is the point: too large is a judgement
        about the *request*, which the peer is entitled to hear — 413.  Too slow
        is a judgement about the *peer*, and answering it politely would be
        answering the attack, so the connection is abandoned as ``body_timeout``
        abandons a silent one.
        """
        self._body_seen += len(chunk)
        if self._max_body and self._body_seen > self._max_body:
            log_cap_hit('max_body_size',
                        requested=self._body_seen, limit=self._max_body,
                        scope_path=self._req_path, protocol='http1')
            raise self._fail(partial(
                _body_error, HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f'request body exceeds {self._max_body} bytes'))
        if self._min_rate:
            floor = self._rate_floor
            if floor is None:
                floor = self._rate_floor = ByteRateFloor(self._min_rate, self._min_rate_grace)
            waited, self._judged_wait = self._body_wait - self._judged_wait, self._body_wait
            if floor.record(len(chunk), waited):
                log_cap_hit('min_body_rate', requested=floor.observed,
                            limit=self._min_rate,
                            scope_path=self._req_path, protocol='http1')
                raise self._fail(ClientDisconnected)
        return chunk

    async def _read_with_timeout(self, read, payload: bool = False):
        """Await *read*, one read of the reader, under ``BB_BODY_TIMEOUT``.

        Also the one place body reads wait, which is why the rate detector's
        clock lives here: the elapsed time it accumulates is transport-wait
        time only, never the handler's own.
        """
        if payload and self._reader.has_buffered():
            return await read       # returns what there is
        # ``None``, not 0.0, for "not timing": a clock reading is a value, not a
        # flag, and 0.0 is one a monotonic clock is allowed to return.
        t0 = _monotonic() if self._min_rate else None
        deadline = self._deadline
        try:
            if deadline is not None:
                deadline.arm(self._body_timeout)
            elif self._body_timeout > 0:
                return await asyncio.wait_for(read, self._body_timeout)
            return await read
        finally:
            if deadline is not None:
                deadline.disarm()
            if t0 is not None:
                self._body_wait += _monotonic() - t0

    async def next_chunk(self, channel: 'HTTP1Channel | None' = None) -> bytes | None:
        """The next body chunk, or ``None`` once the body is complete, for the
        request of *channel* or for the server.

        ``None``, not ``b''`` — an empty body is a real body.  Asking again past
        the end keeps answering ``None``.  A peer that vanishes mid-body raises
        [`ClientDisconnected`][] — a truncated upload must never read as a
        complete one — and so does a body-read timeout, which is recorded as a
        cap hit first.  Once a read has failed, every later one fails the same
        way.

        The Internals page states the receive-path invariant this implements.
        """
        while True:
            if channel is not None and channel._body is None:   # its request has ended
                return await channel._no_chunk()
            if self._failure is not None:
                raise self._failure()
            if self._done:
                return None
            if not self._reading:
                break
            await self._next_turn()
        self._reading = True
        try:
            if self._chunked:
                return await self._next_chunked()
            if not self._content_length:
                self._done = True
                return None
            # Transport-paced up-to-n slices (env-vars.md,
            # ``BB_BODY_CHUNK_MAX``).  ``b''`` means the peer is gone — a
            # reader parks rather than returning short when more may come —
            # so an unspent Content-Length is a truncated upload.
            body = await self._read_with_timeout(
                self._reader.read(min(self._content_length, self._chunk_max)), True)
            # Gate on the *length*, not truthiness: forward progress is
            # the reader's return value, so "zero bytes came back" is
            # what ends the loop.  Identical for ``bytes``; the
            # difference is a reader whose reads do not return ``bytes``.
            if not len(body):
                raise IncompleteReadError(b'')
            self._content_length -= len(body)
            if self._content_length == 0:
                self._done = True
            return self._account(body)
        except ReadEvicted:
            raise client_gone(_UNREAD) from None
        except (EOFError, OSError) as exc:
            if isinstance(exc, TimeoutError) and exc.errno is None:
                # BB_BODY_TIMEOUT: not the peer leaving, and with an errno it is
                # the transport's.  The operator sees the cap hit; the app sees
                # the same disconnect.
                log_cap_hit('body_timeout',
                            requested=self._body_timeout,
                            limit=self._body_timeout,
                            scope_path=self._req_path,
                            protocol='http1')
            else:
                self.peer_left = True
            raise self._fail(ClientDisconnected) from None
        finally:
            self._reading = False
            if self._turn is not None:
                self._pass_turn()

    async def __call__(self, channel: 'HTTP1Channel | None' = None) -> dict:
        """The ASGI receive channel: the same body, encoded as event dicts.

        The only place the ``http.request`` dict is built, for whoever wants
        that encoding — a full-form handler calling ``receive()``, or an
        external host.  ``Connection.body()`` / ``stream()`` take
        [`next_chunk`][] and skip the per-chunk dict.

        A Content-Length body ends on its last data event; a chunked body ends
        on a separate empty one.
        """
        if self._done:
            return {'type': ASGIEvent.HTTP_DISCONNECT}
        try:
            chunk = await self.next_chunk(channel)
        except ClientDisconnected:
            return {'type': ASGIEvent.HTTP_DISCONNECT}
        if chunk is None:
            return {'type': ASGIEvent.HTTP_REQUEST, 'body': b'',
                    'more_body': False}
        return {'type': ASGIEvent.HTTP_REQUEST, 'body': chunk,
                'more_body': not self._done}


_UNREAD = 'the request ended before its body was read'


class HTTP1Channel:
    """What one HTTP/1.1 request receives through, until it ends.

    *body* is the connection's recipient, bound to this request, or ``None``
    without one.  A task that outlives the request holds only this channel, so
    it cannot reach the next request's body.
    """

    __slots__ = ('_reader', '_sender', '_body', '_told', '_peer_left', 'verdict',
                 '_on_loss', '_parting')
    _head_fallback = True

    def __init__(self, reader: AbstractReader, sender, body: HTTP1Recipient | None):
        self._reader = reader
        self._sender = sender
        self._body = body
        self._told = False          # receive() has given the empty body
        self._peer_left = False
        #: What a receive() after the body waits on.
        self._parting: asyncio.Future | None = None
        #: What [`HTTP1Recipient.after_dispatch`][] said when the request ended.
        self.verdict = CONNECTION_REUSABLE

    def end(self) -> None:
        """The request is over: what it left unread is the server's to discard,
        and the connection is the next request's to watch."""
        body = self._body
        if body is not None:
            self._sender.request_body = None        # it held this channel
            self.verdict = body.after_dispatch()
            self._peer_left = self._peer_left or body.peer_left
            self._body = None
            self._told = body._done or self.verdict is not CONNECTION_REUSABLE
        if self._parting is not None:
            self._reader.watch_loss(None)
            self._part()
        self._reader = None

    def next_chunk(self) -> Coroutine[Any, Any, bytes | None]:
        body = self._body
        return body.next_chunk(self) if body is not None else self._no_chunk()

    def drain_settles(self) -> bool:
        return self._body is None or self._body.drain_settles()

    @property
    def has_body(self) -> bool:
        """The request has content, read or not."""
        body = self._body
        return body is not None and bool(
            body._chunked or body._content_length or body._body_seen)

    async def _no_chunk(self) -> None:
        if self.verdict is not CONNECTION_REUSABLE:
            raise client_gone(_UNREAD)

    async def __call__(self) -> dict:
        body = self._body
        if body is not None and not body._done:
            return await body(self)
        if body is None and not self._told:
            self._told = True
            return {'type': ASGIEvent.HTTP_REQUEST, 'body': b'', 'more_body': False}
        await self._client_leaves()
        return {'type': ASGIEvent.HTTP_DISCONNECT}

    async def _client_leaves(self) -> None:
        """Wait until the client has left or its response is complete."""
        sender = self._sender
        if self._reader is None or sender.answered or self.given_up:
            return
        if self._parting is None:
            self._parting = asyncio.get_running_loop().create_future()
            sender.when_answered(self._part)
            self._reader.watch_loss(self._lost)
        await asyncio.shield(self._parting)

    def _part(self) -> None:
        self._sender.when_answered(None)
        if self._parting is not None and not self._parting.done():
            self._parting.set_result(None)

    def _lost(self) -> None:
        self._peer_left = True
        if (callback := getattr(self, '_on_loss', None)) is not None:
            callback()
        self._part()

    def watch_loss(self, callback: Callable[[], None] | None) -> None:
        """Call *callback* if the connection is lost, with ``peer_gone``
        already set; ``None`` stops, before the response ends."""
        self._on_loss = callback
        if self._reader is not None:
            self._reader.watch_loss(None if callback is None and self._parting is None
                                    else self._lost)

    @property
    def given_up(self) -> bool:
        """The client left, or was given up for not reading or sending on: no
        answer can reach it."""
        body = self._body
        return (self._sender.transport_gone or self.peer_gone
                or body is not None and body.must_close)

    @property
    def peer_gone(self) -> bool:
        """The peer left before this request ended: EOF mid-body, a response
        write that found it gone, or a loss [`watch_loss`][] was told of.  A
        body this server refused (timeout, rate floor, size) or a connection
        it closed itself (a write timeout) is not the peer leaving."""
        writer, body = self._sender._writer, self._body
        return ((self._peer_left or writer.peer_gone or (body is not None and body.peer_left))
                and not writer.closed_by_server)


class HTTP2Recipient(OneReader, BaseRecipient):
    """Deliver HTTP/2 body events from non-blocking put_DATAFrame calls.

    With credit_callback, replay flow credit only on consumption; never also
    credit at enqueue. Bound queued bytes by credit_budget and retain a frame-count
    abuse cap. A put that returns a code refuses the stream. Without the callback,
    enforce the frame-count queue bound and credit at enqueue. END_STREAM on
    HEADERS requires mark_end_of_stream_on_headers so the first read delivers an
    empty final body.
    """

    _head_fallback = True
    _lost = False
    _refused = False        # for what the client sent
    _on_loss: Callable[[], None] | None = None
    _on_disconnect: Callable[[], None] | None = None
    _unread = False
    #: Once the response is whole, the rest of the request is refused, not read.
    rest_unwanted = False

    def __init__(self, frame: FrameBase | None = None,
                 queue_depth: int = _HTTP2_STREAM_QUEUE_DEPTH,
                 credit_callback: Optional[
                     Callable[[int], Awaitable[None]]] = None,
                 credit_budget: int = DEFAULT_INITIAL_WINDOW_SIZE,
                 max_body: int | None = None,
                 min_rate: float | None = None,
                 min_rate_grace: float | None = None,
                 sender=None):
        super().__init__(None)
        # The stream's own sender, which knows whether the response reached
        # the peer; it holds no Connection.
        self._sender = sender
        #: ``(payload, end_stream, credit)`` of each frame not yet read.
        self._frames: deque[tuple[bytes, bool, int]] | None = None
        #: What the read underway waits on.
        self._arrival: asyncio.Future | None = None
        # In frames; ``_credit_budget`` bounds the octets when there is credit.
        self._queue_depth = (queue_depth if credit_callback is None
                             else queue_depth * _EVENT_CAP_MULTIPLIER)
        self._credit_cb = credit_callback
        self._credit_budget = credit_budget
        # Bytes enqueued but not yet consumed, and therefore not yet credited
        # back.  For a conformant peer this can never exceed ``credit_budget``:
        # the un-credited bytes ARE the closed part of the window it must respect.
        self._uncredited: int = 0
        self._end_of_stream_on_headers: bool = False
        self._initial_consumed: bool = False
        #: Remember a disconnect even if the ASGI listener starts later.
        self._disconnect_pending: bool = False
        self._done: bool = False
        #: The peer reset the stream or left the connection; see put_disconnect.
        self._peer_left: bool = False
        if max_body is None or min_rate is None or min_rate_grace is None:
            # Fallback for a directly-instantiated recipient (tests).
            _s = get_settings()
            if max_body is None:
                max_body = _s.max_body_size
            if min_rate is None:
                min_rate = _s.min_body_rate
            if min_rate_grace is None:
                min_rate_grace = _s.min_body_rate_grace
        # The two body limits, shared with HTTP/1.1; what each refuses and how
        # HTTP/2 answers it is env-vars.md, ``BB_MAX_BODY_SIZE``.
        self._max_body = max_body
        self._min_rate = min_rate
        self._min_rate_grace = min_rate_grace
        self._body_seen = 0
        #: Fed wall time between DATA frames, which is the peer's alone.
        self._rate_floor: ByteRateFloor | None = None     # made on the first DATA
        self._rate_last: float | None = None
        #: Exempts the peer from the rate judgement: it was blocked by our own
        #: closed inbound window, so its pace is partly our doing.
        self._was_window_stalled = False
        if isinstance(frame, Data):
            self.put_DATAFrame(frame)

    @property
    def waiting(self) -> bool:
        """The application is waiting for the peer's next DATA."""
        return self._arrival is not None

    def _put(self, payload: bytes, end_stream: bool, credit: int) -> None:
        if self._frames is None:
            self._frames = deque()
        self._frames.append((payload, end_stream, credit))
        self._wake()

    def _wake(self) -> None:
        if self._arrival is not None and not self._arrival.done():
            self._arrival.set_result(None)

    @property
    def has_body(self) -> bool:
        """The request did not end with its HEADERS."""
        return not self._end_of_stream_on_headers

    def mark_end_of_stream_on_headers(self) -> None:
        """Mark this stream as ended on HEADERS (no body to deliver)."""
        self._end_of_stream_on_headers = True

    def _body_limits_refuse(self, nbytes: int) -> bool:
        """True when this arrival breaks a body limit and must be refused.

        Judged on arrival rather than on consumption: DATA lands whether or not
        the handler is reading, so the memory this bounds is spent before anyone
        asks for it.

        The rate judgement is skipped once our own inbound window has
        back-pressured the peer — blaming it for obeying our flow control would
        turn a slow *handler* into a reset stream.  A trickle never fills the
        window, which is why the exemption cannot shelter one.
        """
        self._body_seen += nbytes
        if self._max_body and self._body_seen > self._max_body:
            logger.warning('HTTP2Recipient body over BB_MAX_BODY_SIZE — '
                           'refusing DATA frame')
            log_cap_hit('max_body_size',
                        requested=self._body_seen, limit=self._max_body,
                        protocol='http2')
            return True
        if not self._min_rate:
            return False
        now = _monotonic()
        last, self._rate_last = self._rate_last, now
        floor = self._rate_floor
        if floor is None:
            floor = self._rate_floor = ByteRateFloor(self._min_rate, self._min_rate_grace)
        if last is None:
            floor.record(nbytes, 0.0)
            return False
        if (self._credit_cb is not None
                and self._uncredited + nbytes >= self._credit_budget):
            # Noted as the window closes: by the peer's next frame it has reopened.
            self._was_window_stalled = True
        if not floor.record(nbytes, now - last):
            return False
        if self._was_window_stalled:
            floor.reset()       # exempt, but the window still rolls forward
            return False
        logger.warning('HTTP2Recipient body below BB_MIN_BODY_RATE — '
                       'refusing DATA frame')
        log_cap_hit('min_body_rate', requested=floor.observed,
                    limit=self._min_rate, protocol='http2')
        return True

    def put_DATAFrame(self, frame: Data) -> ErrorCodes | None:
        """Enqueue a DATA frame event, or return the code to reset the stream
        with: FLOW_CONTROL_ERROR past the inbound window, ENHANCE_YOUR_CALM for
        a full queue, a tiny-frame flood, or a body limit (``BB_MAX_BODY_SIZE``
        / ``BB_MIN_BODY_RATE``).
        """
        if self._body_limits_refuse(len(frame.payload)):
            return self._refuse(ErrorCodes.ENHANCE_YOUR_CALM)
        credit = 0
        if self._credit_cb is not None:
            # Flow-control debit is the full frame length including padding
            # (RFC 9113 §6.9.1) — credit must mirror it exactly.
            credit = frame.length
            if self._uncredited + credit > self._credit_budget:
                # Past the advertised inbound window it was never credited for:
                # a conformant peer is back-pressured well before this.
                logger.warning(
                    'HTTP2Recipient inbound window overrun — refusing DATA frame')
                log_cap_hit('h2_inbound_window_budget',
                            requested=self._uncredited + credit,
                            limit=self._credit_budget,
                            protocol='http2')
                return self._refuse(ErrorCodes.FLOW_CONTROL_ERROR)
        if self._frames is not None and len(self._frames) >= self._queue_depth:
            # With credit, a zero/tiny-frame flood; see ``_EVENT_CAP_MULTIPLIER``.
            logger.warning('HTTP2Recipient queue full on stream — dropping DATA frame')
            log_cap_hit('stream_queue_depth',
                        requested=len(self._frames) + 1,
                        limit=self._queue_depth,
                        protocol='http2')
            return self._refuse(ErrorCodes.ENHANCE_YOUR_CALM)
        self._uncredited += credit
        self._put(frame.payload, bool(frame.end_stream), credit)
        return None

    def _refuse(self, code: ErrorCodes) -> ErrorCodes:
        self._refused = True
        return code

    def put_end_of_stream(self) -> None:
        """Enqueue an empty final body event when request trailers end the stream."""
        self._put(b'', True, 0)

    @property
    def peer_gone(self) -> bool:
        """The peer left before this stream's response reached it: a reset or
        a lost connection, or a response write that found it gone."""
        return self._peer_left or (self._sender is not None and self._sender.lost)

    @property
    def given_up(self) -> bool:
        """As [`HTTP1Channel.given_up`][]."""
        broken = self.broken
        return (self.peer_gone or self._refused or broken is not None and broken.by_client
                or self._sender is not None and self._sender.transport_gone)

    def drop_rest(self) -> None:
        self.rest_unwanted = True

    @property
    def answered(self) -> bool:
        """The whole response has been sent."""
        return self._sender is not None and self._sender.answered

    @property
    def broken(self):
        """What each send raises since one stopped part-way."""
        return self._sender._broken if self._sender is not None else None

    def put_disconnect(self, *, peer: bool = False) -> None:
        """Unblock a waiting __call__() with an http.disconnect event.

        *peer* says the peer ended it (RST_STREAM, a lost connection) rather
        than this server retiring the stream; a peer GOAWAY still lets
        accepted streams answer.  The frames that came before it are read first.
        """
        if peer:
            self._peer_left = True
        self._disconnect_pending = True
        if self._on_disconnect is not None:
            self._on_disconnect()
        self._wake()

    def _watch_disconnect(self, callback: Callable[[], None] | None) -> None:
        # A reset cancels the handler, but its ASGI listener can outlive it.
        self._on_disconnect = callback
        if callback is not None and self._disconnect_pending:
            callback()

    def watch_loss(self, callback: Callable[[], None] | None) -> None:
        """Call *callback* if the connection is lost; ``None`` stops.  A reset
        stream's task is cancelled instead."""
        self._on_loss = callback
        if callback is not None and self._lost:
            asyncio.get_running_loop().call_soon(callback)

    def connection_lost(self) -> None:
        """The connection ended under this stream, whichever side ended it."""
        self._lost = True
        if self._on_loss is not None:
            self._on_loss()

    def take_uncredited(self) -> int:
        """Return and clear the un-consumed credit balance.

        Bytes enqueued but never popped by the app (a handler that finished —
        or was RST — without draining its body).  The actor replays this to
        the CONNECTION window when the stream is released, otherwise the
        shared window leaks shut for every later stream; the stream-level
        window is moot once the stream closes (RFC 9113 §5.1).
        """
        n = self._uncredited
        self._uncredited = 0
        if frames := self._frames:      # a later read returns no credit again
            for i, (payload, end_stream, _) in enumerate(frames):
                frames[i] = payload, end_stream, 0
        return n

    async def __call__(self) -> dict:
        while self._reading:
            await self._next_turn()
        if self._unread:
            return {'type': ASGIEvent.HTTP_DISCONNECT}
        # Before any disconnect: ``put_disconnect`` may have raced
        # ahead of the app's first read while the stream still ended cleanly at
        # HEADERS, and the complete (empty) body must precede any disconnect —
        # otherwise a body-reading handler on a body-less request sees a
        # spurious client disconnect.
        if self._end_of_stream_on_headers and not self._initial_consumed:
            self._initial_consumed = True
            self._done = True
            return {'type': ASGIEvent.HTTP_REQUEST, 'body': b'', 'more_body': False}
        item = await self._take()
        if item is None:
            return {'type': ASGIEvent.HTTP_DISCONNECT}
        payload, end_stream = item
        # Set here, never read here — internals.md §Receive-path invariant.
        if end_stream:
            self._done = True
        return {'type': ASGIEvent.HTTP_REQUEST, 'body': payload,
                'more_body': not end_stream}

    async def _take(self) -> tuple[bytes, bool] | None:
        """The next frame's ``(payload, end_stream)``, once the peer has its
        flow-control credit back; ``None`` after the last one of a stream that
        was cut off.

        Shared by both channels so the credit contract cannot drift between
        them: the peer is credited when the app *reads*, whichever channel it
        reads through.
        """
        self._reading = True
        try:
            while not (frames := self._frames):
                if self._disconnect_pending:
                    return None
                # With nothing more to read, the end of the response is told too.
                sender = self._sender if self._done else None
                if sender is not None:
                    if sender.answered:
                        return None
                    sender.when_answered(self._wake)
                self._arrival = asyncio.get_running_loop().create_future()
                try:
                    await self._arrival
                finally:
                    self._arrival = None
                    if sender is not None:
                        sender.when_answered(None)
            payload, end_stream, credit = frames[0]
            if credit:
                # Once only, and the frame stays until the wait below is over: a
                # read cancelled there leaves it to the next.
                frames[0] = payload, end_stream, 0
                await self._return_credit(credit)
            frames.popleft()
            return payload, end_stream
        finally:
            self._reading = False
            if self._turn is not None:
                self._pass_turn()

    async def _return_credit(self, credit: int) -> None:
        # Decrement before the (interruptible) send so a racing
        # take_uncredited() can never double-credit.
        self._uncredited -= credit
        if (self._was_window_stalled
                and self._uncredited < self._credit_budget):
            # The exemption marks an *interval* we back-pressured, so it has
            # to end when the window reopens: a flag that only ever turns on
            # would let one window-filling burst buy an unlimited drip.  The
            # window restarts rather than resumes, so the exempted interval
            # is not averaged into the next judgement.
            self._was_window_stalled = False
            if self._rate_floor is not None:
                self._rate_floor.reset()
            self._rate_last = None
        assert self._credit_cb is not None
        try:
            await self._credit_cb(credit)
        except Exception:
            # Connection closing/gone — credit no longer matters; the
            # disconnect event is the authoritative teardown signal.
            logger.debug('consume-time WINDOW_UPDATE replay failed',
                         exc_info=True)

    def end(self) -> None:
        """The request is over: what it left unread is the server's to discard."""
        self._unread = not (self._done or self._end_of_stream_on_headers)

    async def next_chunk(self, draining: bool = False) -> bytes | None:
        """The next body chunk, or ``None`` once the stream has ended.

        The H2 half of the native receive channel — same contract as
        [`HTTP1Recipient.next_chunk`][HTTP1Recipient.next_chunk], so ``Connection.body()`` /
        ``stream()`` read one protocol and get both.
        """
        while True:
            if self._unread and not draining:
                raise client_gone(_UNREAD)
            if self._end_of_stream_on_headers:
                self._initial_consumed = self._done = True
            if self._done:
                return None
            if not self._reading:
                break
            await self._next_turn()
        item = await self._take()
        if item is None:
            raise ClientDisconnected()
        payload, end_stream = item
        if end_stream:
            self._done = True
        return payload


class WebSocketRecipient(OneReader, BaseRecipient):
    """Receive complete WebSocket messages, after an initial connect event.

    require_masked=True receives client frames; False receives server frames.
    ws_queue_depth=0 reads inline when the app calls receive(), and each
    ``TICK_S`` reads the frames that arrived while it did not; a positive depth
    uses a bounded read-ahead queue. Both deliver the same events.
    """

    _MAX_FRAME_PAYLOAD: int = 64 * 1024 * 1024

    _MAX_MESSAGE_SIZE: int = 16 * 1024 * 1024

    #: The peer's CLOSE has come: it sends nothing more.
    close_received = False
    #: This side had sent its CLOSE when the session ended.
    closed_first = False

    def __init__(self, reader: AbstractReader, writer: AbstractWriter, *,
                 require_masked: bool = True,
                 dispatcher: EventDispatcher | None = None,
                 conn: Connection | None = None,
                 ws_queue_depth: int = _WS_READ_INLINE,
                 decompressor=None,
                 max_frame_payload: int | None = None,
                 max_message_size: int | None = None,
                 on_message: Callable[[str | bytes], Awaitable[None]] | None = None,
                 has_listeners: Callable[[], bool] | None = None,
                 on_end: Callable[[], Awaitable[None]] | None = None,
                 sender: WebSocketSender | None = None,
                 ws_idle_timeout: float | None = None,
                 ws_pong_timeout: float | None = None,
                 ws_close_timeout: float = 0.0,
                 frame_cap_name: str = 'ws_max_frame_payload',
                 message_cap_name: str = 'ws_max_message_size'):
        super().__init__(reader)
        self._writer = writer
        self._frame_cap_name = frame_cap_name
        self._message_cap_name = message_cap_name
        self._connect_sent = False
        # Late import keeps ``recipient`` importable without the settings stack,
        # for callers that drive a recipient with no Settings populated.
        if max_frame_payload is not None:
            self._max_frame_payload: int = max_frame_payload
        else:
            try:
                self._max_frame_payload = get_settings().ws_max_frame_payload
            except Exception:
                self._max_frame_payload = self._MAX_FRAME_PAYLOAD
        if max_message_size is not None:
            self._max_message_size: int = max_message_size
        else:
            try:
                self._max_message_size = get_settings().ws_max_message_size
            except Exception:
                self._max_message_size = self._MAX_MESSAGE_SIZE
        self._assembler = FragmentAssembler(max_total=self._max_message_size)
        # Per connection, not shared: the budget is what *one* peer may spend.
        try:
            _s = get_settings()
            self._control_meter = RateWindow(_s.frame_rate_limit,
                                             _s.frame_rate_window)
        except Exception:
            self._control_meter = RateWindow(20, 1.0)
        # RFC 6455 §5.1 — a client MUST mask, a server MUST NOT.  Masking is
        # therefore symmetric in one flag: whoever requires it *in* must not mask
        # *out*, so this also decides the recipient's own PONG and CLOSE frames.
        self._require_masked = require_masked
        self._dispatcher = dispatcher
        self._conn = conn
        self._ws_queue_depth = ws_queue_depth
        self._event_queue: asyncio.Queue | None = None
        self._reader_task: asyncio.Task | None = None
        # Inline mode: what was read and the app has not taken.
        self._pending: deque = deque()
        # Stops the inline driver from touching a dead transport.
        self._read_finished = False
        #: The close code, once the session is over: nothing is sent after it.
        #: The peer's, else the one this side sent, else 1006 (RFC 6455 §7.1.5).
        self.terminal_code: int | None = None
        self.terminal_reason: str | None = None     # the peer's
        #: What sends this side's one CLOSE; ``None`` lets this class write it.
        self._sender = sender
        self._close_timeout = ws_close_timeout
        #: Answers the peer's CLOSE and ends the connection, while the app goes on.
        self._ending: asyncio.Task | None = None
        self._answer_wait: asyncio.Timeout | None = None
        # The app has been told; receive() keeps answering a disconnect.
        self._terminal_delivered = False
        # ``None`` disables permessage-deflate, which makes any inbound RSV1=1
        # frame a protocol violation.
        self._decompressor = decompressor
        # Read-time emit adapter for ``websocket_message`` (server path); the
        # dispatcher/conn pair below is the equivalent for a direct drive.
        self._on_message = on_message
        self._has_listeners = has_listeners
        #: Awaited once, when the session is over.
        self._on_end = on_end
        self._on_overdue: Callable[[], None] | None = None
        self._leave_timeout = 0.0
        # The frame a cancelled receive() had begun to read: its header, and
        # its length once that is known.
        self._frame: WSFrameHeader | None = None
        self._frame_length: int | None = None
        self._watchdog: Deadline | None = None
        # The *time* column for a WebSocket connection (env-vars.md,
        # ``BB_WS_IDLE_TIMEOUT``).  Off unless a caller asks: this class is the
        # read side of both roles, and ``RecipientFactory.websocket`` — the
        # server's entry point — is the one place the Settings value is read.
        self._ws_idle_timeout: float = ws_idle_timeout or 0.0
        self._ws_pong_timeout: float = ws_pong_timeout or 30.0
        self._inbound_seq: int = 0
        #: When the handshake must be answered; ``None`` once it is.
        self._answer_by: float | None = None
        #: What the last tick found, and since when it is unchanged.
        self._heard: tuple | None = None
        self._heard_at: float = 0.0
        self._probe_sent_at: float | None = None
        self._probe: asyncio.Task | None = None

    @property
    def peer_gone(self) -> bool:
        """Read by ``Connection.disconnected``."""
        return self.terminal_code is not None

    def _end(self, code: int, reason: str | None = None) -> None:
        """The session is over; the first reason given is the one that counts."""
        if self.terminal_code is None:
            self.terminal_code, self.terminal_reason = code, reason
            self.closed_first = self._sent_code is not None

    def lost(self) -> None:
        """The connection ended without a CLOSE of the peer."""
        self._end(self._sent_code or WSCloseCode.ABNORMAL)

    @property
    def _sent_code(self) -> int | None:
        return self._sender.close_code if self._sender is not None else None

    async def _emit(self, item) -> None:
        """Hand one ASGI event (or an exception to re-raise app-side) to the app.

        The only place the two read modes diverge: eager mode pushes through the
        bounded queue, which is what applies backpressure to a fast peer; inline
        mode drops it in the handoff slot, where the caller one frame up the
        stack is already waiting for it.
        """
        if self._event_queue is None:
            self._pending.append(item)
        elif not self._terminal_delivered:      # else nobody takes it out again
            await self._event_queue.put(item)

    async def _or_keep(self, work: Awaitable[None], item) -> None:
        """Await *work*, due before the app gets *item*; if the receive() that
        read *item* is cancelled there, the next one gets it."""
        try:
            await work
        except asyncio.CancelledError:
            if self._event_queue is None:
                await self._emit(item)
                self._read_finished = self.terminal_code is not None
            raise

    def _receive_error(self, error: ProtocolError) -> Exception:
        return error

    async def _read_step(self) -> bool:
        """Process one frame; return True only when the read side is finished.
        """
        try:
            h = self._frame
            if h is None:
                h = await self._next_frame()
            length = self._frame_length
            if length is None:
                length = self._frame_length = await read_extended_length(
                    self._reader, h.length)
            payload = await read_payload(self._reader, h.masked, length,
                                         max_length=self._max_frame_payload)
        except FramePayloadTooLarge as exc:
            log_cap_hit(self._frame_cap_name,
                        requested=exc.declared,
                        limit=self._max_frame_payload,
                        scope_path=self._conn.path if self._conn else None,
                        protocol='ws')
            raise ProtocolError(
                str(exc),
                close_code=WSCloseCode.MESSAGE_TOO_BIG,
            ) from exc
        except InvalidFrameLength as exc:
            raise ProtocolError(str(exc)) from exc
        except OSError as exc:      # a lost connection ends like one closed without CLOSE
            raise IncompleteReadError(b'') from exc
        self._frame = None

        match h.opcode:
            case WSOpcode.TEXT | WSOpcode.BINARY | WSOpcode.CONTINUATION:
                # A data frame is never terminal.
                await self._handle_data_frame(h.opcode, payload, h.fin, h.rsv1)
                return False
            case WSOpcode.CLOSE | WSOpcode.PING | WSOpcode.PONG:
                return await self._handle_control_frame(h.opcode, payload)
            case _:
                await self._handle_unknown_opcode()
                return True
        # Unreachable — the wildcard arm covers every opcode.  Present so every
        # path has an explicit ``bool`` return (the CodeQL mixed-returns rule).
        return False

    async def _next_frame(self) -> WSFrameHeader:
        """Read the next frame's header and judge it before its payload is read."""
        h = await read_frame_header(self._reader)
        if h.masked != self._require_masked:
            raise ProtocolError('unmasked client frame' if self._require_masked
                                else 'masked server frame')
        self._inbound_seq += 1

        # RFC 6455 §5.5 — control frames MUST have payload ≤125 and
        # MUST NOT be fragmented.  Reject without reading the body.
        if h.opcode in _WS_CONTROL_OPS:
            if not h.fin:
                raise ProtocolError('fragmented control frame')
            if h.length > MAX_CONTROL_PAYLOAD:
                raise ProtocolError(
                    f'control frame payload {h.length} > {MAX_CONTROL_PAYLOAD}')
            # Metered by count (env-vars.md, ``BB_FRAME_RATE_LIMIT``), and
            # checked before the payload is read: the answer to too many is to
            # stop, not to keep reading them faster.
            if self._control_meter.hit():
                log_cap_hit('frame_rate',
                            requested=self._control_meter.count,
                            limit=self._control_meter.limit,
                            scope_path=self._conn.path if self._conn else None,
                            protocol='ws')
                raise ProtocolError(
                    f'control frame rate limit exceeded '
                    f'({self._control_meter.count} in '
                    f'{self._control_meter.window}s)',
                    close_code=WSCloseCode.POLICY_VIOLATION)

        # RFC 6455 §5.2 — RSV bits MUST be 0 unless an extension defining them
        # was negotiated.  RSV1 is permessage-deflate's (RFC 7692); RSV2/RSV3
        # belong to no extension we negotiate, and RSV1 on a control frame is
        # always a violation per RFC 7692 §6.
        if h.rsv2 or h.rsv3:
            raise ProtocolError(
                f'RSV2/RSV3 set without negotiated extension '
                f'(rsv2={h.rsv2} rsv3={h.rsv3})')
        if h.rsv1 and (self._decompressor is None or h.opcode in _WS_CONTROL_OPS):
            raise ProtocolError(
                f'RSV1 set on frame (opcode={h.opcode}) without '
                f'negotiated permessage-deflate')

        self._frame = h
        self._frame_length = h.length if h.length < 126 else None
        return h

    async def _drive_once(self) -> bool:
        """One [`_read_step`][] under the shared error handling.

        Every failure path is terminal and emits exactly one thing for the app
        — a disconnect event or the exception itself — so both drivers can
        treat a True return as "stop reading" without duplicating any of the
        RFC 6455 close-frame handling.
        """
        try:
            return await self._read_step()
        except (asyncio.IncompleteReadError, IncompleteReadError):
            self.lost()
            await self._finish(_WS_CLOSED)
            return True
        except ProtocolError as exc:
            # Raised back to the app on its next receive().
            self._end(exc.close_code)
            await self._finish(self._receive_error(exc), exc.close_code)
            return True
        except Exception as exc:
            self._end(WSCloseCode.INTERNAL_ERROR)
            await self._finish(exc, WSCloseCode.INTERNAL_ERROR)
            return True

    async def _read_loop(self) -> None:
        """Eager driver: read ahead of the app until the read side is done."""
        while not self._read_finished:
            self._read_finished = await self._drive_once()

    def _refuse_oversized_message(self, exc: MessageTooLarge) -> NoReturn:
        """Log the cap hit and raise the 1009 that closes the connection.

        Three ways to outgrow the bound — fragment total, inflate output, a
        single oversized frame — and one thing to do about it.
        """
        log_cap_hit(self._message_cap_name,
                    requested=exc.produced,
                    limit=exc.maximum,
                    scope_path=self._conn.path if self._conn else None,
                    protocol='ws')
        raise ProtocolError(str(exc), close_code=WSCloseCode.MESSAGE_TOO_BIG) from exc

    async def _handle_data_frame(self, opcode, payload: bytes, fin: bool,
                                 rsv1: bool = False) -> None:
        """Handle TEXT/BINARY/CONTINUATION frame.

        Returns nothing deliberately: whether a message was emitted is not a
        signal either driver needs, and a ``bool`` here would invite a reader to
        mistake "a message was emitted" for "the read side is done".
        """
        try:
            result = self._assembler.feed(opcode, payload, fin, rsv1)
        except MessageTooLarge as exc:
            self._refuse_oversized_message(exc)
        if result is None:
            return
        msg_opcode, full_payload, compressed = result
        if compressed:
            assert self._decompressor is not None  # frame loop enforced this
            try:
                full_payload = self._decompressor.decompress(
                    full_payload, max_length=self._max_message_size or None)
            except MessageTooLarge as exc:
                # Ordered before the generic handler on purpose: an inflate
                # bomb is a size refusal (1009), not corrupt data (1002).
                self._refuse_oversized_message(exc)
            except Exception as exc:
                # RFC 7692 §7.1 — a payload that fails to decompress is a
                # connection error.  Treat as PROTOCOL_ERROR (1002).
                raise ProtocolError(
                    f'permessage-deflate decompression failed: {exc}',
                    close_code=1002,
                ) from exc
        elif self._max_message_size and len(full_payload) > self._max_message_size:
            # An unfragmented, uncompressed frame reaches neither bound above:
            # the assembler passes it straight through and there is no inflate
            # step.  Without this the message total would be weaker than the
            # frame cap for the simplest message there is.
            self._refuse_oversized_message(
                MessageTooLarge(len(full_payload), self._max_message_size))
        if msg_opcode == WSOpcode.TEXT:
            try:
                text = full_payload.decode('utf-8')
            except UnicodeDecodeError as e:
                # RFC 6455 §8.1 — invalid UTF-8 in a TEXT message MUST be
                # treated as a CLOSE with status code 1007.
                raise ProtocolError(f'invalid UTF-8 in TEXT message: {e}',
                                    close_code=1007)
            message: str | bytes = text
        else:
            message = full_payload
        # ``websocket_message`` fires HERE, when the message is read, in every
        # mode.  Asked for each message: a listener may be registered at any time.
        if (self._on_message is not None
                and (self._has_listeners is None or self._has_listeners())):
            await self._or_keep(self._on_message(message), message)
        elif self._dispatcher is not None and self._conn is not None:
            is_text = isinstance(message, str)
            await self._dispatcher.emit(Event(
                'websocket_message',
                detail={
                    'conn': self._conn,
                    'text': message if is_text else None,
                    'bytes': None if is_text else message,
                },
            ))
        await self._emit(message)

    async def _handle_control_frame(self, opcode, payload: bytes) -> bool:
        """Handle CLOSE/PING/PONG frame; returns True if the connection should close."""
        if opcode == WSOpcode.CLOSE:
            self.close_received = True
            # RFC 6455 §5.5.1 — an endpoint that has not sent one MUST answer a
            # Close frame, echoing the peer's status code if present; on any
            # violation of the code or the reason text, send 1002 instead.
            code, reason = parse_close(payload) or (WSCloseCode.PROTOCOL_ERROR, None)
            self._end(code, reason)
            await self._finish(_WS_CLOSED, code)
            return True
        if opcode == WSOpcode.PING and self._sent_code is None:
            pong = self._encode_frame(payload, WSOpcode.PONG)
            with contextlib.suppress(OSError):      # the next read finds the loss
                await self._writer.write(pong)
        # PONG: unsolicited pong — silently drop
        return False

    async def _handle_unknown_opcode(self) -> None:
        """Send a CLOSE frame and emit a disconnect event for an unknown opcode."""
        self._end(WSCloseCode.PROTOCOL_ERROR)
        await self._finish(_WS_CLOSED, WSCloseCode.PROTOCOL_ERROR)

    def _encode_frame(self, payload: bytes, opcode: WSOpcode | int) -> bytes:
        """A frame this end sends: masked unless this end is the server."""
        return encode_frame(payload, opcode=opcode,
                            mask=not self._require_masked)

    async def _send_close(self, code: int) -> None:
        """Best-effort CLOSE frame, 1005 being one without a code: the peer's
        socket may already be gone."""
        sent = None if code == WSCloseCode.NO_STATUS_RCVD else code
        with contextlib.suppress(Exception):
            if self._sender is not None:
                await self._sender.close(sent)
            else:
                await self._writer.write(self._encode_frame(close_payload(sent), WSOpcode.CLOSE))

    async def _finish(self, item, answer: int | None = None) -> None:
        """The read side is done, and *item* is the last the app gets: at once,
        for the CLOSE *answer* may wait behind what the peer does not take."""
        ending = self._ending
        if ending is None:
            ending = self._ending = create_eager_task(self._end_connection(answer))
        await self._emit_disconnected(self.terminal_code)
        await self._emit(item)
        if not ending.done():
            await asyncio.sleep(0)      # it has not begun yet where tasks are not eager

    async def _end_connection(self, answer: int | None = None) -> None:
        if answer is not None:
            await self._send_close(answer)
        if self._on_end is not None:
            await self._on_end()

    async def _emit_disconnected(self, code: int) -> None:
        """Emit websocket_disconnected exactly once per connection.

        The de-dup flag rides the same client-disconnect marker the HTTP path
        uses (``disconnected``/``mark_disconnected``), so a native Connection
        needs no WS-specific extra.
        """
        conn = self._conn
        if (self._dispatcher is not None and conn is not None
                and not disconnected(conn)):
            mark_disconnected(conn)
            client = conn.client
            connection_id, path = conn.connection_id, conn.path
            await self._dispatcher.emit(Event(
                'websocket_disconnected',
                detail={
                    'conn':          conn,
                    'connection_id': connection_id,
                    'client_ip':     client[0] if client else '',
                    'path':          path,
                    'code':          code,
                },
            ))

    def _next_has_arrived(self) -> bool:
        """Whether the next frame, or the end, can be read or refused without
        waiting; or is too large to arrive whole before it is read."""
        if self._read_finished:
            return False
        reader, h = self._reader, self._frame
        if reader.ended:
            return True
        buffered = reader.buffered_len()
        if h is None:
            if buffered < 2:
                return False
            (first, second), start = reader.peek(2), 2
            code, length = second & 0x7F, None
            if bool(second & 0x80) != self._require_masked or (first & 8 and code > 125):
                return True         # refused by its header
        else:
            start, code, length = 0, h.length, self._frame_length
        if length is None:
            length = code
            if code >= 126:
                field = start
                start += 2 if code == 126 else 8
                if buffered < start:
                    return False
                length = int.from_bytes(reader.peek(start)[field:], 'big')
        return (length > self._max_frame_payload or reader.full
                or buffered >= start + length + 4 * self._require_masked)

    async def _catch_up(self) -> None:
        """Read what arrived while the app does not read, up to the bounds above."""
        if self._reading:
            return
        self._reading = True
        try:
            pending = self._pending
            octets = sum(map(len, pending))
            while (self._turn is None       # else the app waits: it reads on by itself
                   and octets < _WS_AHEAD_OCTETS and len(pending) < _WS_EVENT_QUEUE_DEPTH
                   and self._next_has_arrived()):
                held = len(pending)
                self._read_finished = await self._drive_once()
                if len(pending) > held and not self._read_finished:
                    octets += len(pending[-1])
        finally:
            self._reading = False
            if self._turn is not None:
                self._pass_turn()

    def watch(self, on_overdue: Callable[[], None], *, answer: float, leave: float) -> None:
        """Call *on_overdue* when the app has not opened the session within
        *answer* seconds (``0``: no limit), or has made no progress for *leave*
        seconds since the session, or the connection, was over."""
        self._on_overdue, self._leave_timeout = on_overdue, leave
        self._answer_by = asyncio.get_running_loop().time() + (answer or float('inf'))
        self._watchdog = Deadline(self._on_tick)
        self._watchdog.arm(_deadline.TICK_S)

    def opened(self) -> None:
        """The handshake is complete: from here on frames are read also while
        the app does not read."""
        self._answer_by = None
        if self._ws_queue_depth and self._event_queue is None:
            self._start_reader()

    def _start_reader(self) -> None:
        self._event_queue = asyncio.Queue(self._ws_queue_depth)
        self._reader_task = asyncio.create_task(self._read_loop())

    def _on_tick(self) -> None:
        self._watchdog.arm(_deadline.TICK_S)
        reader, queue = self._reader, self._event_queue
        now = asyncio.get_running_loop().time()
        closing = self._sent_code is not None and self.terminal_code is None
        if closing and now >= self._answer_due():
            self.give_up()
            closing = False
        over = self.terminal_code is not None or reader.ended
        buffered = reader.buffered_len()
        heard = (over, self._inbound_seq, buffered,
                 len(self._pending) if queue is None else queue.qsize())
        if heard != self._heard:
            self._heard, self._heard_at, self._probe_sent_at = heard, now, None
        elif over:
            if now - self._heard_at >= self._leave_timeout:
                self._heard_at = now
                self._on_overdue()
        elif (0 < self._ws_idle_timeout <= now - self._heard_at and self._answer_by is None
              and not closing and not reader.full):     # else its silence is this side's doing
            self._check_liveness(now)
        if self._answer_by is not None:
            if now >= self._answer_by:
                self._answer_by = float('inf')      # once
                self._on_overdue()
        elif ((buffered or over) and queue is None and not self._reading
              and self._next_has_arrived()):
            self._reader_task = asyncio.create_task(self._catch_up())

    def _check_liveness(self, now: float) -> None:
        """Ask a silent peer whether it is there; close it if it is not."""
        if self._probe_sent_at is None:
            self._probe_sent_at = now
            self._probe = asyncio.create_task(self._probe_peer())
        elif now - self._probe_sent_at >= self._ws_pong_timeout:
            self._probe = asyncio.create_task(self._end_for_unresponsive_peer())

    async def _probe_peer(self) -> None:
        """RFC 6455 §5.5.2 — ask whether the peer is still responsive.

        §5.5.3 obliges a PONG in reply, but anything that arrives clears the
        probe: a peer that is talking to us is alive, and requiring the
        specific answer would close a connection that is merely busy.
        """
        ping = self._encode_frame(b'', WSOpcode.PING)
        with contextlib.suppress(Exception):
            await self._writer.write(ping)

    async def _end_for_unresponsive_peer(self) -> None:
        """Close an unanswered liveness probe with Going Away (1001).

        *on_end* closes the connection, which ends the wait of whoever reads.
        """
        if self.terminal_code is not None:
            return
        logger.info('WebSocket peer did not answer the liveness PING in '
                    '%.1fs — closing 1001', self._ws_pong_timeout)
        self._end(WSCloseCode.GOING_AWAY)
        await self._send_close(WSCloseCode.GOING_AWAY)
        if self._on_end is not None:
            await self._on_end()

    def give_up(self) -> None:
        """The peer has not answered this side's CLOSE in time.  *on_end* closes
        the connection, which ends the wait of whoever reads."""
        self.lost()
        if self._ending is None:
            self._ending = create_eager_task(self._end_connection())

    async def drop_arrived(self) -> None:
        """Read what has come and nobody will take; a CLOSE among it is answered."""
        self._on_message = None
        self._pending.clear()
        if self._event_queue is None and not self._reading:
            await self._catch_up()
            self._pending.clear()

    def _answer_due(self) -> float:
        assert self._sender is not None
        return self._sender.closed_at + self._close_timeout

    async def wait_closed(self) -> None:
        """Read, and drop, what the peer sends before it answers this side's CLOSE."""
        try:
            async with asyncio.timeout_at(self._answer_due()) as self._answer_wait:
                while self.terminal_code is None:
                    await self._next_item()
        except TimeoutError:
            self.give_up()

    def hurry(self, seconds: float) -> None:
        """Give the peer no more than *seconds* from now to answer this side's CLOSE."""
        closed_at = self._sender.closed_at
        if closed_at != float('inf'):       # else the CLOSE is still being written
            seconds += asyncio.get_running_loop().time() - closed_at
        self._close_timeout = min(self._close_timeout, seconds)
        if self._answer_wait is not None:
            self._answer_wait.reschedule(self._answer_due())

    async def shutdown(self) -> None:
        """Stop the watchdog and the read loop, waiting up to 5 seconds, and
        end the session.

        Safe to call repeatedly or before reading starts; never joins itself.
        The caller closes the transport even if the reader does not stop.
        """
        if self._watchdog is not None:
            self._watchdog.disarm()
        task = self._reader_task
        self._reader_task = None
        if (task is not None and task is not asyncio.current_task()
                and not task.done()):
            task.cancel()
            # wait_for would also wait for cancellation to finish.
            try:
                done, _pending = await asyncio.wait(
                    {task}, timeout=_READ_LOOP_JOIN_TIMEOUT)
            except asyncio.CancelledError:
                self._reader_task = task
                raise
            if not done:
                logger.warning(
                    'read-loop task did not stop within %.1fs; leaving it to '
                    'read a dead transport', _READ_LOOP_JOIN_TIMEOUT)
            else:
                try:
                    task.result()
                except asyncio.CancelledError:
                    pass  # Expected: the task was cancelled intentionally.
        ending, self._ending = self._ending, None
        if ending is not None and not ending.done():
            # The peer may take nothing more; the caller ends the connection anyway.
            await asyncio.wait({ending}, timeout=self._close_timeout)
            ending.cancel()
        # Each refers back, to this recipient or to its actor.
        self._watchdog = self._on_message = self._on_end = self._on_overdue = self._conn = None
        self.lost()
        self._sender = None
        self._deliver_end()

    async def _next_item(self):
        """Pop the next thing the read side produced, or ``_WS_CLOSED``.

        The shared body of both channels: a complete message (``str`` /
        ``bytes``), an exception to re-raise app-side, or the close marker.
        Everything above this is encoding; everything below it is the wire.
        """
        if self._terminal_delivered:
            return _WS_CLOSED
        if self._ws_queue_depth:
            if self._event_queue is None:
                self._start_reader()
            return await self._event_queue.get()
        # Only one reader may own the wire across awaits.
        while self._reading:
            if self._pending:
                return self._pending.popleft()
            await self._next_turn()
        self._reading = True
        try:
            while not self._pending and not self._read_finished:
                self._read_finished = await self._drive_once()
        finally:
            self._reading = False
            if self._turn is not None:
                self._pass_turn()
        if not self._pending:
            # The read side finished without leaving anything: the app is
            # reading past the terminal event it already got.
            self._terminal_delivered = True
            return _WS_CLOSED
        return self._pending.popleft()

    def _deliver_end(self) -> None:
        self._terminal_delivered = True
        queue = self._event_queue
        if queue is not None and queue.empty():
            queue.put_nowait(_WS_CLOSED)    # for a reader already waiting on it

    async def await_connect(self) -> None:
        """Consume the opening handshake on the native channel.

        The raw ``(conn, receive, send)`` form reads a ``websocket.connect``
        dict for this; the object form has no use for the envelope, so the
        native channel just records that the handshake was taken.  A peer that
        gave up mid-handshake raises [`WebSocketDisconnect`][], the same
        signal [`next_message`][] gives.
        """
        if not self._connect_sent:
            self._connect_sent = True
            return
        # Already consumed — the caller is re-entering; surface the terminal
        # state rather than silently eating the client's first message.
        if self._terminal_delivered or self._read_finished:
            raise _ws_disconnect(self.terminal_code, self.terminal_reason)

    async def next_message(self) -> str | bytes:
        """The next complete application message: ``str`` text, ``bytes`` binary.

        The native receive channel.  Fragments are already reassembled
        (RFC 6455 §5.4), so what comes back is always a whole message, and the
        Python type *is* the text/binary discriminator — the same contract
        [`blackbull.websocket.WebSocket.receive`][blackbull.websocket.WebSocket.receive] publishes.

        Raises [`WebSocketDisconnect`][blackbull.websocket.WebSocketDisconnect] when the peer
        closes, carrying the RFC 6455 §7.4 status code, and re-raises a
        [`ProtocolError`][] the read side recorded.
        """
        if not self._connect_sent:
            self._connect_sent = True
        item = await self._next_item()
        if item is _WS_CLOSED:
            self._deliver_end()
            raise _ws_disconnect(self.terminal_code, self.terminal_reason)
        if isinstance(item, Exception):
            self._deliver_end()
            raise item
        return item

    async def __call__(self) -> dict:
        """The ASGI receive channel: the same messages, encoded as dicts.

        The only place a ``websocket.*`` receive dict is built, for whoever
        wants that encoding — a raw ``(conn, receive, send)`` handler, or an
        external host.  The object form is [`next_message`][].
        """
        if not self._connect_sent:
            self._connect_sent = True
            return {'type': ASGIEvent.WS_CONNECT}
        item = await self._next_item()
        if item is _WS_CLOSED:
            self._deliver_end()
            event = {'type': ASGIEvent.WS_DISCONNECT, 'code': self.terminal_code}
            if self.terminal_reason is not None:
                event['reason'] = self.terminal_reason
            return event
        if isinstance(item, Exception):
            self._deliver_end()
            raise item
        if isinstance(item, str):
            return {'type': ASGIEvent.WS_RECEIVE, 'text': item, 'bytes': None}
        return {'type': ASGIEvent.WS_RECEIVE, 'text': None, 'bytes': item}



# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

class RecipientFactory:
    """Creates the appropriate ``BaseRecipient`` for the given protocol."""

    @staticmethod
    def http1(reader: AbstractReader, conn: Connection, *,
              body_timeout: float = 0.0,
              framing: tuple[int | None, bool]) -> HTTP1Recipient:
        return HTTP1Recipient(reader, conn, body_timeout=body_timeout,
                              framing=framing)

    @staticmethod
    def http2(frame: FrameBase | None = None,
              queue_depth: int = _HTTP2_STREAM_QUEUE_DEPTH,
              credit_callback: Optional[
                  Callable[[int], Awaitable[None]]] = None,
              credit_budget: int = DEFAULT_INITIAL_WINDOW_SIZE,
              max_body: int | None = None,
              min_rate: float | None = None,
              min_rate_grace: float | None = None,
              sender=None) -> HTTP2Recipient:
        # Forwarded rather than left to the recipient's own per-stream fallback;
        # see ``HTTP2Recipient.__init__``.
        return HTTP2Recipient(frame, queue_depth=queue_depth,
                              credit_callback=credit_callback,
                              credit_budget=credit_budget,
                              max_body=max_body, min_rate=min_rate,
                              min_rate_grace=min_rate_grace, sender=sender)

    @staticmethod
    def websocket(reader: AbstractReader, writer, *,
                  dispatcher: EventDispatcher | None = None,
                  conn: Connection | None = None,
                  ws_queue_depth: int = _WS_READ_INLINE,
                  decompressor=None,
                  on_message: Callable[[str | bytes], Awaitable[None]] | None = None,
                  has_listeners: Callable[[], bool] | None = None,
                  on_end: Callable[[], Awaitable[None]] | None = None,
                  sender: WebSocketSender | None = None) -> WebSocketRecipient:
        if not isinstance(writer, AbstractWriter):
            writer = AsyncioWriter(writer)
        # The liveness probe is read here, not in the recipient: this factory is
        # the *server's* entry point, and the probe answers a question only the
        # server has — how long an untrusted peer may hold a connection.
        _cfg = get_settings()
        return WebSocketRecipient(reader, writer, dispatcher=dispatcher, conn=conn,
                                  ws_queue_depth=ws_queue_depth,
                                  decompressor=decompressor, on_message=on_message,
                                  has_listeners=has_listeners, on_end=on_end, sender=sender,
                                  ws_idle_timeout=_cfg.ws_idle_timeout,
                                  ws_pong_timeout=_cfg.ws_pong_timeout,
                                  ws_close_timeout=_cfg.ws_close_timeout)
