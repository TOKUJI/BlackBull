"""Negotiated body compression.

Optional codec installs change the available set. Preserve Vary so shared
caches cannot replay an encoded body to a client that refused its coding.
"""
import asyncio
import functools
import gzip
import threading
from collections.abc import Callable
from ..connection import Connection
from ..deprecations import _warn_deprecated
from ..env import Settings, get_settings
from ..headers import _MinimalResponseHeaders
from ..native import NativeResponse
from ..protocol.framing import is_informational
from ..server.cap_log import log_cap_hit
from ._accept_encoding import select_encoding
from .utils import as_middleware

from ..protocol.field_grammar import list_members, media_type


class _ConfiguredDefault(int):
    """Keep numeric defaults; identity distinguishes omission from an explicit equal value."""

    __slots__ = ()


_MIN_SIZE = _ConfiguredDefault(Settings.compression_min_size)
_EXECUTOR_THRESHOLD = _ConfiguredDefault(Settings.compression_executor_threshold)
_MAX_INFLIGHT = _ConfiguredDefault(Settings.compression_max_inflight)
_BROTLI_QUALITY = _ConfiguredDefault(Settings.brotli_quality)

# Skip compressed/binary media. Do not skip font/ wholesale: TTF, OTF and
# SFNT still need compression, while WOFF and WOFF2 are already compressed.
_SKIP_CONTENT_TYPES = (
    'image/',
    'audio/',
    'video/',
    'font/woff',
    'font/woff2',
    'application/font-woff',
    'application/font-woff2',
    'application/zip',
    'application/gzip',
    'application/x-gzip',
    'application/x-brotli',
    'application/zstd',
    'application/x-zstd',
    'application/pdf',
    'application/wasm',
)


# ---------------------------------------------------------------------------
# Codec detection and selection
# ---------------------------------------------------------------------------

def _detect_codecs(brotli_quality: int = Settings.brotli_quality) -> dict[str, Callable[[bytes], bytes]]:
    available: dict[str, Callable[[bytes], bytes]] = {}
    try:
        import brotli  # type: ignore[import-untyped]
        available['br'] = functools.partial(brotli.compress, quality=brotli_quality)
    except ImportError:
        pass  # brotli not installed → 'br' codec unavailable.
    try:
        import zstandard  # type: ignore[import-untyped]
        # Concurrent jobs must not share a ZstdCompressor.
        available['zstd'] = zstandard.compress
    except ImportError:
        pass  # zstandard not installed → 'zstd' codec unavailable.
    available['gzip'] = functools.partial(gzip.compress, compresslevel=6)
    return available


def _merge_vary(headers: _MinimalResponseHeaders,
                field: bytes = b'Accept-Encoding') -> None:
    """Ensure the response ``Vary`` header lists *field* (RFC 9110 §12.5.5).

    A compressed response's body depends on the request ``Accept-Encoding``;
    without ``Vary: Accept-Encoding`` a shared cache may replay the encoded
    body to a client that sent ``identity``/no ``Accept-Encoding``.
    Folds *field* into an existing ``Vary`` (no duplicate token; a pre-existing
    ``Vary: *`` already covers everything and is left untouched); otherwise
    appends ``Vary: Accept-Encoding``.  Mutates *headers* in place.
    """
    field_l = field.lower()
    for i, (k, v) in enumerate(headers):
        if k == b'vary':
            tokens = list_members(v)
            if b'*' in tokens or field_l in tokens:
                return
            headers[i] = (k, v + b', ' + field)
            return
    headers.add(b'vary', field)


def _stamp_vary_if_compressible(header: _MinimalResponseHeaders, status: int) -> bool:
    """Whether *header* describes a body worth compressing; stamps ``Vary``.

    The decision point shared by every native exit: a compressible
    Content-Type that is not already encoded is a compression candidate, and
    its body varies by ``Accept-Encoding`` on *all* outcomes — compressed,
    too small, executor at cap, or handed to ``sendfile`` — so ``Vary`` is
    stamped here rather than only where compression succeeds.  Mutates
    *header* in place (zero-copy; the caller owns the list).
    """
    if status == 206:
        return False
    ct = next((value for name, value in header if name == b'content-type'), b'')
    ct_str = media_type(ct).decode('ascii', errors='ignore')
    if ct_str.startswith(_SKIP_CONTENT_TYPES):
        return False
    if any(k in (b'content-encoding', b'content-range') for k, _ in header):
        return False
    _merge_vary(header)
    return True


def _consume_outcome(future) -> None:
    """Read an offload's outcome, so an abandoned failure is not logged as an
    unretrieved exception."""
    if not future.cancelled():
        future.exception()


class _Permit:
    """One offload's permit, returned once.

    Two paths return it — the worker's ``finally``, and the submitting
    coroutine when the executor refuses the job — and only one of them can.
    """

    __slots__ = ('_middleware', '_returned')

    def __init__(self, middleware: 'Compression') -> None:
        self._middleware = middleware
        self._returned = False

    def release(self) -> None:
        with self._middleware._executor_lock:
            if not self._returned:
                self._returned = True
                self._middleware._executor_inflight -= 1


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------

@as_middleware
class Compression:
    """Compress the response body using the best codec the
    client accepts (br > zstd > gzip, in server-preference order).

    Bodies smaller than *min_size* bytes are forwarded uncompressed.
    Responses with already-compressed Content-Types (image/*, video/*, etc.)
    are forwarded uncompressed.
    brotli and zstandard are optional — if not installed the middleware
    falls back gracefully to gzip or no compression.

    BlackBull middleware convention::

        from blackbull.middleware import Compression

        @app.route(path='/', middlewares=[Compression()])
        async def handler(conn, receive, send): ...
    """

    def __init__(self, min_size: int = _MIN_SIZE,
                 executor_threshold: int = _EXECUTOR_THRESHOLD,
                 executor_max_inflight: int = _MAX_INFLIGHT,
                 brotli_quality: int = _BROTLI_QUALITY):
        if brotli_quality is not _BROTLI_QUALITY and not 0 <= brotli_quality <= 11:
            raise ValueError('brotli_quality must be between 0 and 11')
        if (min_size is _MIN_SIZE or executor_threshold is _EXECUTOR_THRESHOLD
                or executor_max_inflight is _MAX_INFLIGHT or brotli_quality is _BROTLI_QUALITY):
            cfg = get_settings()
            if min_size is _MIN_SIZE:
                min_size = cfg.compression_min_size
            if executor_threshold is _EXECUTOR_THRESHOLD:
                executor_threshold = cfg.compression_executor_threshold
            if executor_max_inflight is _MAX_INFLIGHT:
                executor_max_inflight = cfg.compression_max_inflight
            if brotli_quality is _BROTLI_QUALITY:
                brotli_quality = cfg.brotli_quality
        self._min_size = min_size
        self._executor_threshold = executor_threshold
        # Concurrency cap on executor offloads.  When at cap, fall back to
        # uncompressed rather than queueing — keeps the asyncio default
        # thread pool from growing an unbounded backlog under burst load
        # (the collapse mode a static-asset workload triggers).
        self._executor_max_inflight = executor_max_inflight
        self._executor_inflight: int = 0
        # The offload's own thread returns the permit, so the counter is shared.
        self._executor_lock = threading.Lock()
        self._available = _detect_codecs(brotli_quality=brotli_quality)
        # Bound the selection cache: its header-byte keys are peer-controlled.
        self._codec_cache: dict[bytes, tuple[str, Callable[[bytes], bytes]] | None] = {}

    def _select_codec(self, accept_header: bytes) -> tuple[str, Callable[[bytes], bytes]] | None:
        """Select an installed accepted codec in server order: br, zstd, gzip.

        Ignore positive q-value ordering; q=0 forbids a codec. Return None on no overlap.
        """
        cache = self._codec_cache
        if accept_header in cache:
            return cache[accept_header]
        codec = select_encoding(accept_header, self._available)
        result = (codec, self._available[codec]) if codec is not None else None
        if len(cache) < 256:
            cache[accept_header] = result
        return result

    async def _compress(self, compressor: Callable[[bytes], bytes],
                        body: bytes) -> bytes | None:
        """Offload compression under the in-flight admission cap.

        Return None at the cap so callers serve uncompressed. This limits outstanding
        work, not duration; small bodies are compressed inline by the caller.
        """
        loop = asyncio.get_running_loop()
        # At the admission cap, serve uncompressed rather than queue more work.
        with self._executor_lock:
            inflight = self._executor_inflight
            capped = (self._executor_max_inflight > 0
                      and inflight >= self._executor_max_inflight)
            if not capped:
                self._executor_inflight = inflight + 1
        if capped:
            log_cap_hit('compression_max_inflight',
                        requested=inflight + 1,
                        limit=self._executor_max_inflight,
                        protocol='compression')
            return None

        permit = _Permit(self)

        def run() -> bytes:
            try:
                return compressor(body)
            finally:
                # The permit follows the work: a cancelled request leaves this
                # thread running.
                permit.release()

        try:
            future = loop.run_in_executor(None, run)
        except BaseException:
            permit.release()
            raise
        future.add_done_callback(_consume_outcome)
        # A cancelled request must not drop the submitted work: this thread is
        # the only thing that returns its permit.
        return await asyncio.shield(future)

    @staticmethod
    def _vary_ensuring_send(send):
        async def vary_send(event):
            if (isinstance(event, NativeResponse)
                    and (event._extension is None or event.push is None)
                    and event._header is not None):
                _stamp_vary_if_compressible(event._header, event.status)
            await send(event)
        return vary_send

    async def __call__(self, conn, receive, send, call_next):
        if not isinstance(conn, Connection):
            _warn_deprecated('BBD015', 'calling Compression with a scope dict', stacklevel=None)
            await call_next(conn, receive, send)
            return

        accept = conn.headers.get_combined(b'accept-encoding') or b''
        selection = self._select_codec(accept)
        if selection is None:
            # No codec the client accepts (e.g. no/identity Accept-Encoding).
            # We won't compress, but the response may still be *compressible*,
            # so a downstream shared cache needs Vary: Accept-Encoding — else it
            # stores this identity variant under the bare key and replays it to a
            # later client that does accept an encoding.
            await call_next(conn, receive, self._vary_ensuring_send(send))
            return

        codec_name, compressor = selection
        start_forwarded = False
        skip_compression = False
        # A header-arm NativeResponse awaiting its body (the StaticFiles
        # shape).  Held, never expanded, so the pair can be merged back into
        # one object at the decision point.
        pending_header = None

        async def _emit_native_complete(status, header, body,
                                        original=None) -> None:
            if _stamp_vary_if_compressible(header, status) and len(body) >= self._min_size:
                threshold = self._executor_threshold
                if threshold > 0 and len(body) >= threshold:
                    compressed = await self._compress(compressor, body)
                else:
                    # Below the offload threshold: compress synchronously on
                    # the loop — no coroutine hop on the common small-body
                    # (json-comp) range.
                    compressed = compressor(body)
                if compressed is not None:
                    # The compressed body is a different size; strip any
                    # upstream content-length and replace it with the
                    # post-compression length (keeps H1 keepalive framing and
                    # strict H2 clients correct).
                    existing = header.copy()
                    existing.discard(b'content-length')
                    existing.add(b'content-encoding', codec_name.encode())
                    existing.add(b'content-length', str(len(compressed)).encode())
                    await send(NativeResponse.complete(status, existing, compressed))
                    return
            # Uncompressed forward: pre-encoded / non-compressible / too-small
            # / executor-at-cap.  Vary is already stamped on *header* when this
            # response was a candidate, so either way the object carries the
            # correct cache key.
            await send(original if original is not None else NativeResponse(
                status=status, header=header, body=body))

        async def _release_pending(held) -> None:
            """Send held headers before a streaming body or pathsend; stop compressing.

            The sender requires a preceding start for pathsend.
            """
            nonlocal start_forwarded, skip_compression
            _stamp_vary_if_compressible(held._header, held.status)
            await send(held)
            start_forwarded = True
            skip_compression = True

        async def intercepting_send(event):
            nonlocal skip_compression, start_forwarded
            nonlocal pending_header
            # Keep complete and split head/body responses native; expanding them to
            # ASGI would duplicate boundary work. Trailers retain the event lane.
            if (isinstance(event, NativeResponse)
                    and (event._extension is None or event.push is None)):
                # Once its headers have left, a streamed response cannot be
                # collected again. Forward subsequent events without changing
                # their objects or order.
                if start_forwarded and skip_compression:
                    await send(event)
                    return

                held, pending_header = pending_header, None
                if held is not None:
                    if (event._header is None and event._body is not None
                            and not event.more_body
                            and not event.expects_trailers
                            and event._trailers is None):
                        # The terminal body for the held header: the two
                        # halves are a complete response again.
                        await _emit_native_complete(
                            held.status, held._header, event._body)
                        start_forwarded = True
                        return
                    # A streamed chunk, trailers, or a second header — give up
                    # on compressing and relay both in order.
                    await _release_pending(held)
                    await send(event)
                    return

                if (not skip_compression
                        and not start_forwarded
                        and event._header is not None
                        and event._body is not None
                        and not event.more_body
                        and not event.expects_trailers
                        and event._trailers is None):
                    await _emit_native_complete(
                        event.status, event._header, event._body,
                        original=event)
                    start_forwarded = True
                    return

                if is_informational(int(event.status)):
                    # An interim carries no content, so holding it for a
                    # body waits for one that cannot come.
                    await send(event)
                    return

                if (not skip_compression
                        and not start_forwarded
                        and event._header is not None
                        and event._body is None
                        and not event.expects_trailers
                        and event._trailers is None):
                    # Header arm alone.  Hold it — the body that follows
                    # completes the response, and the compress decision needs
                    # both.  Nothing is on the wire yet, so holding costs no
                    # ordering; the tail releases it if no body ever arrives.
                    pending_header = event
                    return

                # Every remaining native shape — a sendfile form, a
                # trailer-bearing response, a streaming chunk with no held
                # header.  None can be compressed: we either never see the
                # bytes (sendfile) or no longer hold them in one piece.
                # Decide once, then relay verbatim.
                if event._header is not None:
                    _stamp_vary_if_compressible(event._header, event.status)
                    start_forwarded = True
                skip_compression = True
                await send(event)
                return

            # A push message or an event the native seam does not
            # model.  Uncompressible for the same reason; release a held
            # header first so the sender has its headers before the thing that
            # depends on them.
            if pending_header is not None:
                held, pending_header = pending_header, None
                await _release_pending(held)
            skip_compression = True
            await send(event)

        await call_next(conn, receive, intercepting_send)

        if pending_header is not None:
            # A header arm with no body event behind it (a handler that sent
            # headers and stopped).  Release it rather than swallow the
            # response.
            held, pending_header = pending_header, None
            _stamp_vary_if_compressible(held._header, held.status)
            await send(held)
            return

        # Every other path already emitted its response inside
        # ``intercepting_send`` — the native seam decides and sends in one
        # place, so there is no buffered tail left to flush here.
