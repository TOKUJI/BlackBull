"""Response caching middleware (RFC 9111 — HTTP Caching).

Caches successful GET/HEAD responses in a per-worker, in-memory LRU and
replays them without running the handler.  It reads ``Cache-Control`` in both
directions, generates a weak ETag when the handler supplies none, answers
``If-None-Match`` with a 304, and keys variants by ``Vary``.  There is no
invalidation API and nothing is shared between workers: restart the worker, or
wait out the lifetime.  ``docs/guide/middleware.md`` tabulates the constructor.
"""
from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from collections.abc import Iterable
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import NamedTuple
from urllib.parse import urlsplit

from ..connection import Connection
from ..headers import Headers
from ..headers import _owned_response_fields
from ..native import NativeResponse
from ..protocol.field_grammar import (
    FIELD_VALUE_ALLOWED_SET, TCHAR_SET, if_none_match_hit, list_members)
from .utils import as_middleware

#: Narrower than RFC 9110 §15's heuristically cacheable set: caching an error
#: is rarely what an application meant.
_DEFAULT_CACHEABLE_STATUSES = frozenset({200, 203, 300, 301, 308, 404, 410, 414, 451})

_DEFAULT_CACHEABLE_METHODS = frozenset({'GET', 'HEAD'})

#: Clamp on a stated lifetime, so a parseable-but-absurd ``max-age`` cannot
#: overflow an entry's expiry (RFC 9111 §4.2.1).  Clamping shortens, never
#: widens.
_MAX_DELTA_SECONDS = 365 * 24 * 60 * 60

#: Response directives that forbid storing it (RFC 9111 §5.2.2).
_UNSTORABLE = frozenset((b'no-store', b'private', b'no-cache'))

#: Cap on the variants one base key holds, so a peer varying an ``Accept-*``
#: header cannot grow one bucket without bound.
_MAX_VARIANTS_PER_KEY = 16

#: A varying request value longer than this is kept as its digest.
_MAX_KEPT_VALUE = 256

#: RFC 9110 §15.4.5 — representation metadata a 304 should not repeat; the
#: stored response's other fields go out as they would on its 200.
_NOT_IN_304 = frozenset({b'content-type', b'content-encoding', b'content-language',
                         b'content-length', b'last-modified'})



class _StoredResponse(NamedTuple):
    """A cached response as data, so every replay builds a fresh message.

    A ready-made object cannot be handed out twice: middleware below this one
    append to a response's header list in place, growing the entry per hit.
    """
    status: int
    header: list[tuple[bytes, bytes]]
    #: ``header`` less ``_NOT_IN_304``.
    not_modified_header: list[tuple[bytes, bytes]]
    body: bytes
    etag: bytes
    expires_at: float
    stored_at: float

    def response(self, inm: bytes | None, *, conditional_only: bool = False) -> NativeResponse | None:
        """The stored response, or a 304 when *inm* matches it.  With
        *conditional_only*, None in place of the stored response."""
        if inm and 200 <= self.status < 300 and if_none_match_hit(inm, self.etag):
            status, fields, body = 304, self.not_modified_header, b''
        elif conditional_only:
            return None
        else:
            status, fields, body = self.status, self.header, self.body
        header = fields.copy()
        header.add_valid(b'age', str(max(0, int(self.age()))).encode())
        return NativeResponse.complete(status, header, body)

    def expired(self, now: float | None = None) -> bool:
        return (now if now is not None else time.monotonic()) >= self.expires_at

    def age(self, now: float | None = None) -> float:
        """Seconds since the origin generated the response: ``stored_at`` is
        back-dated by the arriving ``Age``, so this is the whole age, not the
        residency (§4.2.3)."""
        return (now if now is not None else time.monotonic()) - self.stored_at


class _Variants:
    """Everything cached for one base key.

    The ``Vary`` field names sit beside the entries they key, so they cannot be
    evicted ahead of them — which a second LRU over the names would allow.
    """
    __slots__ = ('vary_fields', 'entries')

    def __init__(self, vary_fields: tuple[bytes, ...] = ()):
        self.vary_fields = vary_fields
        self.entries: OrderedDict[tuple, _StoredResponse] = OrderedDict()


@as_middleware
class Cache:
    """Per-worker in-memory response cache."""

    def __init__(
        self,
        max_age: int = 300,
        *,
        max_entries: int = 1024,
        cacheable_methods: frozenset[str] | set[str] | tuple[str, ...] = _DEFAULT_CACHEABLE_METHODS,
        cacheable_statuses: frozenset[int] | set[int] | tuple[int, ...] = _DEFAULT_CACHEABLE_STATUSES,
        cache_authenticated: bool = False,
        generate_etag: bool = True,
    ):
        if max_age <= 0:
            raise ValueError(f'max_age must be > 0; got {max_age}')
        if max_entries <= 0:
            raise ValueError(f'max_entries must be > 0; got {max_entries}')
        self._max_age = max_age
        self._max_entries = max_entries
        self._cacheable_methods = frozenset(cacheable_methods)
        self._cacheable_statuses = frozenset(cacheable_statuses)
        self._cache_authenticated = cache_authenticated
        self._generate_etag = generate_etag
        self._store: OrderedDict[tuple, _Variants] = OrderedDict()

    async def __call__(self, conn, receive, send, call_next):
        # The app converts an external host's scope once, on the way in, so
        # every middleware sees a native Connection: the only requests to
        # decline here are the non-HTTP ones.
        if (conn.type != 'http' or conn.method not in self._cacheable_methods
                or (conn.method not in _DEFAULT_CACHEABLE_METHODS
                    and (b'if-none-match' in conn.headers or _may_have_body(conn)))):
            await call_next(conn, receive, send)
            return
        if not self._cache_authenticated and b'authorization' in conn.headers:
            # RFC 9111 §3.5 — shared only when the application opted in.
            await call_next(conn, receive, send)
            return

        cc = conn.headers.get_combined(b'cache-control')
        directives = None if cc is None else _parse_directives(cc)
        if cc is not None and _must_not_store(directives):
            await call_next(conn, receive, send)
            return

        origin = _origin(conn)
        if origin is None:
            # No unambiguous origin: bypass rather than share a bucket.
            await call_next(conn, receive, send)
            return
        # Mounts and middleware can rewrite ``path`` apart from ``raw_path``.
        base_key = (conn.method, origin, conn.root_path, conn.path, conn.raw_path,
                    conn.query_string)
        variants = self._store.get(base_key)
        vary_fields = variants.vary_fields if variants else ()
        variant_key = _variant_key(vary_fields, conn.headers) if vary_fields else ()
        entry = variants.entries.get(variant_key) if variants else None

        # --- cache hit? ---
        if (entry is not None and not entry.expired()
                and _may_reuse(entry, directives,
                               None if cc is not None
                               else conn.headers.get_combined(b'pragma'))):
            self._store.move_to_end(base_key)
            variants.entries.move_to_end(variant_key)
            await send(entry.response(conn.headers.get_combined(b'if-none-match')))
            return

        # --- cache miss: hand the response to a capture, which decides ---
        capture = _Capture(self, conn, send, base_key, vary_fields, variant_key)
        await call_next(conn, receive, capture.send)
        await capture.release()         # a handler that never sent a body

    def _storable(self, status: int | None,
                  directives: list[tuple[bytes, bytes | None]] | None) -> bool:
        """RFC 9111 §3 / §5.2.2 — whether this response may be stored.

        An unreadable field (``None``) could be stating a directive that forbids it.
        """
        return (status in self._cacheable_statuses and directives is not None
                and not any(name in _UNSTORABLE for name, _ in directives))

    def _remember(self, base_key: tuple, key: tuple,
                  vary_fields: tuple[bytes, ...], status: int,
                  headers: list[tuple[bytes, bytes]],
                  directives: list[tuple[bytes, bytes | None]], body: bytes,
                  etag: bytes) -> _StoredResponse:
        """Store one response, evicting whatever makes room for it."""
        stated = _stated_freshness(headers, directives)
        # Only a response that states no usable lifetime takes the default.
        ttl = self._max_age if stated is None else stated
        now = time.monotonic() - _incoming_age(headers)
        bucket = self._store.get(base_key)
        if bucket is None:
            bucket = _Variants(vary_fields)
            self._store[base_key] = bucket
        elif bucket.vary_fields != vary_fields:
            # Keys built from the old Vary field names are unreachable now.
            bucket.vary_fields = vary_fields
            bucket.entries.clear()
        stored = _owned_response_fields(headers)
        stored.discard(b'age')
        entry = bucket.entries[key] = _StoredResponse(
            status=status, header=stored,
            not_modified_header=stored.without(_NOT_IN_304),
            body=body, etag=etag,
            expires_at=now + ttl, stored_at=now)
        bucket.entries.move_to_end(key)
        self._store.move_to_end(base_key)
        while len(bucket.entries) > _MAX_VARIANTS_PER_KEY:
            bucket.entries.popitem(last=False)
        while len(self._store) > self._max_entries:
            self._store.popitem(last=False)
        return entry

    def _etag(self, body: bytes) -> bytes:
        # Weak: what is hashed is the body, while a variant served to another
        # client may differ in encoding or negotiation.
        return b'W/"' + hashlib.sha256(body).hexdigest()[:16].encode() + b'"'


class _Capture:
    """The response of one cache miss, held until its body is known.

    Whether a response can be stored is only settled once its body has
    arrived: a generated ETag belongs in the header arm *before* the first
    byte leaves, and a response that never completes must still reach the
    client in order.  Keeping that state here leaves
    [`Cache.__call__`][blackbull.middleware.cache.Cache] the hit/miss decision
    alone.
    """
    __slots__ = ('_cache', '_request_fields', '_if_none_match', '_send', '_base_key',
                 '_looked_up_fields', '_variant_key', '_held',
                 '_status', '_headers', '_directives', '_vary_fields', '_released')

    def __init__(self, cache: 'Cache', conn: Connection, send,
                 base_key: tuple, vary_fields: tuple[bytes, ...], variant_key: tuple):
        self._cache = cache
        # What the client sent: the layers inside may change ``conn.headers``.
        self._request_fields = list(conn.headers)
        self._if_none_match = conn.headers.get_combined(b'if-none-match')
        self._send = send
        self._base_key = base_key
        #: The key the lookup used, and the ``Vary`` fields it is made from.
        self._looked_up_fields = vary_fields
        self._variant_key = variant_key
        self._held: list[NativeResponse] = []
        self._status: int | None = None
        self._headers: list[tuple[bytes, bytes]] = []
        self._directives: list[tuple[bytes, bytes | None]] | None = None
        self._vary_fields: tuple[bytes, ...] | None = ()
        self._released = False

    async def release(self) -> None:
        """Send everything held, once, in the order it arrived."""
        if not self._released:
            for buffered in self._held:
                await self._send(buffered)
            self._held.clear()
            self._released = True

    async def _forward(self, event) -> None:
        """Give up on storing this response, keeping the events in order."""
        self._held.append(event)
        await self.release()

    async def send(self, event) -> None:
        """Take one response event, holding it while it may still be stored."""
        if self._released:
            await self._send(event)
            return
        if (not isinstance(event, NativeResponse)
                or event._extension is not None
                or event.expects_trailers
                or event._trailers is not None):
            # Nothing about this shape can be stored, and the rest of the
            # response has to follow it out unchanged.
            await self._forward(event)
            return
        if event._header is not None:
            self._status = event.status
            self._headers = event._header.copy()
            self._vary_fields = _vary_fields(self._headers)
            self._directives = _response_directives(self._headers)
            # ``Vary: *`` and an unstorable status or directive are settled by
            # the header alone: stop holding the body as well.
            if (self._vary_fields is None
                    or not self._cache._storable(self._status, self._directives)):
                await self._forward(event)
                return
        if event._body is None:
            self._held.append(event)                # the header arm alone
            return
        if event.more_body or self._status is None:
            await self._forward(event)
            return

        body = bytes(event._body)
        self._held.append(event)
        etag = _response_etag(self._headers)
        if etag is None and self._cache._generate_etag:
            etag = self._cache._etag(body)
            # The live response and the stored copy must agree on it.
            self._headers.append((b'etag', etag))
            for buffered in self._held:
                if buffered._header is not None:
                    buffered.header = self._headers
                    break
        if etag is not None:
            key = (self._variant_key if self._vary_fields == self._looked_up_fields
                   else _variant_key(self._vary_fields, Headers(self._request_fields)))
            entry = self._cache._remember(self._base_key, key,
                                          self._vary_fields, self._status,
                                          self._headers, self._directives, body, etag)
            inm = self._if_none_match
            if inm and (reply := entry.response(inm, conditional_only=True)) is not None:
                self._held.clear()
                self._released = True
                await self._send(reply)
                return
        await self.release()


# --- header inspection helpers ---------------------------------------------

def _origin(conn: Connection) -> tuple[str, str, int] | None:
    """Return the request's origin ``(scheme, host, port)``, or ``None`` for a
    scheme other than http/https or no authority.

    Relies on the Connection contract: ``scheme`` is lowercase and ``host`` is
    at most one valid authority.  Host case and an explicit default port do not
    make a different origin (RFC 9110 §4.3.1).
    """
    scheme = conn.scheme
    default_port = {'http': 80, 'https': 443}.get(scheme)
    if default_port is None:
        return None
    host_field = conn.headers.get(b'host')
    if host_field:
        authority = host_field.decode('ascii')
    elif conn.server is not None:
        host, port = conn.server
        # ASGI server tuples use an unbracketed IPv6 address; URI
        # authority syntax needs brackets to distinguish it from a port.
        authority = (f'[{host}]'
                     if ':' in host and not host.startswith('[') else host)
        if port is not None:
            authority += f':{port}'
    else:
        return None
    try:
        parts = urlsplit('//' + authority)
        host, port = parts.hostname, parts.port
    except ValueError:  # a port beyond 65535
        return None
    if not host:
        return None
    # urlsplit lowercases the hostname; brackets keep an IP literal distinct
    # from a registered name.
    return (scheme, f'[{host}]' if authority.startswith('[') else host,
            default_port if port is None else port)


def _must_not_store(directives: list[tuple[bytes, bytes | None]] | None) -> bool:
    """RFC 9111 §5.2.1.5 — a request ``no-store``, or a field we cannot read (``None``).

    A field nobody can read might be stating one, and a wrong reading cannot
    undo the response it stored.
    """
    return directives is None or _has(directives, b'no-store')


def _is_field_content(octet: int) -> bool:
    """RFC 9110 §5.5 field-content — the octets this parser lets a quoted
    directive value hold.  That is what ``quoted-string`` admits between its
    quotes, plus the ``"`` and ``\\`` this parser is deliberately lenient
    about."""
    return octet in FIELD_VALUE_ALLOWED_SET


def _parse_directives(value: bytes) -> list[tuple[bytes, bytes | None]] | None:
    """The ``(name, value)`` directives of one field, or ``None`` if unreadable.

    RFC 9111 §5.2 — ``#cache-directive``, a directive being
    ``token [ "=" ( token / quoted-string ) ]`` — walked on the raw bytes,
    because ``parse_http_list`` drops the backslash of a quoted-pair and its
    pieces cannot tell an escaped quote from the one that closes a value.
    Names come back lowercased, as the RFC compares them.  A field that breaks
    the grammar is unreadable and its callers act on nothing in it.
    """
    pairs: list[tuple[bytes, bytes | None]] = []
    pos = 0
    while True:
        # OWS sits around a comma and around the whole list, never elsewhere.
        while pos < len(value) and value[pos] in (0x20, 0x09):
            pos += 1
        if pos == len(value):
            return pairs
        if value[pos] == 0x2C:
            pos += 1                    # an empty member is ignored (§5.6.1.1)
            continue
        start = pos
        while pos < len(value) and value[pos] in TCHAR_SET:
            pos += 1
        name = value[start:pos].lower()
        if not name:
            return None                 # a quote or comma where a name belongs
        if pos < len(value) and value[pos] == 0x3D:
            pos += 1
            if pos < len(value) and value[pos] == 0x22:
                pos += 1
                out = bytearray()
                while True:
                    if pos == len(value):
                        return None                     # unterminated string
                    octet = value[pos]
                    pos += 1
                    if octet == 0x22:
                        break                           # the closing quote
                    if octet == 0x5C:
                        if pos == len(value):
                            return None                 # nothing to pair with
                        octet = value[pos]
                        pos += 1
                    if not _is_field_content(octet):
                        return None                     # not a quoted-string
                    out += bytes((octet,))
                pairs.append((name, bytes(out)))
            else:
                start = pos
                while pos < len(value) and value[pos] in TCHAR_SET:
                    pos += 1
                if pos == start:
                    return None             # '=' with no value
                pairs.append((name, value[start:pos]))
        else:
            pairs.append((name, None))
        while pos < len(value) and value[pos] in (0x20, 0x09):
            pos += 1
        if pos == len(value):
            return pairs
        if value[pos] != 0x2C:
            return None                     # a directive ends at a comma
        pos += 1


def _has(directives: Iterable[tuple[bytes, bytes | None]], name: bytes) -> bool:
    """Whether *name* is among *directives*, whatever its value."""
    return any(key == name for key, _ in directives)


def _response_directives(fields: Iterable[tuple[bytes, bytes]]
                         ) -> list[tuple[bytes, bytes | None]] | None:
    """The directives of every ``Cache-Control`` field, in order, or ``None``
    when any of them is unreadable."""
    directives: list[tuple[bytes, bytes | None]] = []
    for name, value in fields:
        if name == b'cache-control':
            pairs = _parse_directives(value)
            if pairs is None:
                return None
            directives += pairs
    return directives


def _smallest(directives: Iterable[tuple[bytes, bytes | None]],
              name: bytes) -> int | None:
    """The smallest value *directives* state for *name*, or ``None``.

    Repeated directives resolve to the most restrictive reading (RFC 9111
    §4.2.1 allows the first occurrence or a stale one); a value that is not a
    number leaves it unstated.
    """
    values = []
    for key, raw in directives:
        if key != name or raw is None:
            continue
        sign, digits = ((raw[:1], raw[1:]) if raw[:1] in (b'-', b'+')
                        else (b'', raw))
        if not digits.isdigit():
            continue
        try:
            values.append(int(raw))
        except ValueError:               # more digits than int() will read
            values.append(-1 if sign == b'-' else _MAX_DELTA_SECONDS)
    return max(0, min(min(values), _MAX_DELTA_SECONDS)) if values else None


def _incoming_age(fields: Iterable[tuple[bytes, bytes]]) -> int:
    """The response's ``Age`` in seconds (RFC 9111 §4.2.3).

    Absent or unreadable reads as 0: an age the origin did not state is not
    evidence of staleness.
    """
    for name, value in fields:
        if name != b'age':
            continue
        try:
            return max(0, min(int(value.strip()), _MAX_DELTA_SECONDS))
        except ValueError:
            return 0
    return 0


def _date_seconds(value: bytes) -> float | None:
    """An HTTP-date as a POSIX timestamp, or ``None`` if it does not parse."""
    try:
        when = parsedate_to_datetime(value.decode('latin-1'))
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


def _expires_in(fields: Iterable[tuple[bytes, bytes]]) -> int | None:
    """Freshness from ``Expires``, or ``None`` when there is no such field.

    RFC 9111 §5.3: the lifetime is ``Expires − Date`` (the wall clock when the
    origin sent no usable ``Date``) and an unparsable value means the past.
    The earliest ``Expires`` against the latest ``Date`` is the conservative
    reading of a repeated field, and this is consulted only when neither
    ``s-maxage`` nor ``max-age`` stated a lifetime.
    """
    expires = [_date_seconds(v) for n, v in fields if n == b'expires']
    if not expires:
        return None
    if any(when is None for when in expires):
        return 0
    dates = [_date_seconds(v) for n, v in fields if n == b'date']
    base = max([when for when in dates if when is not None], default=time.time())
    return max(0, min(int(min(expires) - base), _MAX_DELTA_SECONDS))


def _stated_freshness(fields: Iterable[tuple[bytes, bytes]],
                      directives: list[tuple[bytes, bytes | None]]) -> int | None:
    """The response's own lifetime, or ``None`` when it states none.

    ``s-maxage`` overrides ``max-age`` (§5.2.2.10), and either overrides ``Expires``.
    """
    for name in (b's-maxage', b'max-age'):
        stated = _smallest(directives, name)
        if stated is not None:
            return stated
    return _expires_in(fields)


def _may_reuse(entry: _StoredResponse,
               directives: list[tuple[bytes, bytes | None]] | None,
               pragma: bytes | None) -> bool:
    """Check request validation requirements (RFC 9111 §5.2.1, §5.4).

    *directives* are the request's readable Cache-Control, ``None`` without
    one; *pragma* counts only then. no-cache forbids reuse; max-age refuses
    older entries (age zero may satisfy max-age=0); an unreadable Pragma
    requires validation. min-fresh, max-stale and only-if-cached are unsupported.
    """
    if directives is None:
        if pragma is None:
            return True
        pairs = _parse_directives(pragma)
        return pairs is not None and not _has(pairs, b'no-cache')
    # The name alone: ``no-cache="field"`` still asks for validation, and this
    # cache does not validate per field (§5.2.2.4).
    if _has(directives, b'no-cache'):
        return False
    limit = _smallest(directives, b'max-age')
    return limit is None or entry.age() <= limit


def _vary_fields(fields: Iterable[tuple[bytes, bytes]]
                 ) -> tuple[bytes, ...] | None:
    """The response's ``Vary`` field names, lowercased and sorted.

    ``None`` is ``Vary: *``, unstorable by a shared cache (RFC 9110 §12.5.5);
    no ``Vary`` yields ``()``, the key of the one non-varying entry.
    """
    names: set[bytes] = set()
    for name, value in fields:
        if name != b'vary':
            continue
        for token in list_members(value):
            if token == b'*':
                return None
            names.add(token)
    return tuple(sorted(names))


def _variant_key(vary_fields: tuple[bytes, ...], headers: Headers) -> tuple:
    """The key of one variant: the request's values for those field names."""
    return tuple([_varying_value(headers, name) for name in vary_fields])


def _varying_value(headers: Headers, name: bytes) -> bytes | tuple[bytes] | None:
    """All lines of one field, ``None`` when absent; a long value as a digest,
    in a tuple so that no value a client sends can equal it."""
    if name == b'cookie':
        # Its lines join with ``; `` (RFC 9113 §8.2.3).
        lines = headers.getlist(name)
        value = b'; '.join([line for _, line in lines]) if lines else None
    else:
        value = headers.get_combined(name)
    if value is not None and len(value) > _MAX_KEPT_VALUE:
        return (hashlib.sha256(value).digest(),)
    return value


def _may_have_body(conn: Connection) -> bool:
    """Whether the request has content, or cannot be known to have none."""
    if b'transfer-encoding' in conn.headers:
        return True
    length = conn.headers.get(b'content-length')
    if length or conn.http_version.startswith('1'):
        return length not in (b'', b'0')
    return getattr(conn._receive, '_end_of_stream_on_headers', False) is not True


def _response_etag(fields: Iterable[tuple[bytes, bytes]]) -> bytes | None:
    """The response's own ``ETag``, or ``None``."""
    return next((value for name, value in fields if name == b'etag'),
                None)
