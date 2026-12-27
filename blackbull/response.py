"""HTTP and WebSocket response objects. See docs/guide/requests-and-responses.md
for send and streaming contracts.
"""
import asyncio
import inspect
import json
import logging
from collections.abc import AsyncIterator, Mapping
from http import HTTPStatus

from .headers import _as_response_fields
from .protocol.field_grammar import COOKIE_OCTETS, COOKIE_PATH_OCTETS, TCHAR_OCTETS
from .protocol.framing import NO_CONTENT_GENERATED_STATUSES
from .deprecations import _warn_deprecated
from .native import NativeResponse, WarnedDict, _native_from_asgi
from .request import ClientDisconnected

logger = logging.getLogger(__name__)



def _normalize_headers(headers, default_content_type=None) -> list[tuple[bytes, bytes]]:
    """Return a Mapping or pair iterable as ``(bytes, bytes)`` pairs, in order.

    str names/values must encode as ASCII (else UnicodeEncodeError); a bad
    shape raises TypeError.  The field grammar is checked when a
    NativeResponse is built from the pairs, not here.
    With a default, allow one explicit Content-Type and fill it in when absent.
    """
    if not headers:
        return [] if default_content_type is None else [default_content_type]
    items = headers.items() if isinstance(headers, Mapping) else headers
    out: list[tuple[bytes, bytes]] = []
    found_content_type = False
    for pair in items:
        if isinstance(pair, (str, bytes, bytearray)):
            raise TypeError(
                'Response headers must be a mapping or an iterable of '
                f'(name, value) pairs; got a bare {type(pair).__name__} '
                f'element {pair!r}')
        try:
            k, v = pair
        except (TypeError, ValueError):
            raise TypeError(
                'each header must be a (name, value) pair; '
                f'got {pair!r}') from None
        if isinstance(k, str):
            k = k.encode('ascii')
        if isinstance(v, str):
            v = v.encode('ascii')
        if type(k) is not bytes or type(v) is not bytes:
            if not isinstance(k, (bytes, bytearray)) or not isinstance(v, (bytes, bytearray)):
                raise TypeError(
                    'header name and value must be str or bytes; got '
                    f'({type(k).__name__}, {type(v).__name__})')
            k, v = bytes(k), bytes(v)
        if default_content_type is not None and k.lower() == b'content-type':
            if found_content_type:
                raise ValueError('multiple Content-Type headers')
            found_content_type = True
        out.append((k, v))
    if default_content_type is not None and not found_content_type:
        out.insert(0, default_content_type)
    return out


#: ``content-type`` pairs by the ``str`` they came from, each with its field
#: list already checked (``None`` when the value breaks the field grammar, so
#: the conversion refuses it); bounded, since a content type is almost always
#: a constant of the application.
_CONTENT_TYPE_PAIRS: dict[str, tuple] = {}
_CONTENT_TYPE_PAIRS_MAX = 64


def _content_type_pair(content_type) -> tuple:
    """Return ``(pair, checked)``: the ``content-type`` pair for
    *content_type* and, when it keeps the response-field contract, that pair
    as a checked field list to copy instead of checking it again."""
    entry = _CONTENT_TYPE_PAIRS.get(content_type) if type(content_type) is str else None
    if entry is None:
        [pair] = _normalize_headers([(b'content-type', content_type)])
        try:
            checked = _as_response_fields([pair])
        except (TypeError, ValueError):
            checked = None
        entry = (pair, checked)
        if type(content_type) is str and len(_CONTENT_TYPE_PAIRS) < _CONTENT_TYPE_PAIRS_MAX:
            _CONTENT_TYPE_PAIRS[content_type] = entry
    return entry


async def _emit_response(send, body: bytes, status, headers) -> None:
    """Send one complete NativeResponse with an integer status; *headers* is
    any iterable of pairs, copied and checked as the NativeResponse is built."""
    await send(NativeResponse.complete(int(status), headers, body))


class Response:
    """HTTP body, status and headers; return from a handler or pass to BlackBull send.

    An arbitrary ASGI host's raw send does not accept Response objects.
    """

    #: Cached default Content-Type, reused only while it leads the headers.
    _checked = (None, None)

    def __init__(self, content: str | bytes,
                 status: HTTPStatus | int = HTTPStatus.OK,
                 content_type: str = 'text/html; charset=utf-8',
                 headers: Mapping | list | None = None):
        if isinstance(content, str):
            self.body = content.encode()
        elif isinstance(content, bytes):
            self.body = content
        else:
            raise TypeError(f'Response expects str or bytes, got {type(content)}')
        self.status = status
        # A dict or a list of (name, value) pairs; str or bytes names/values.
        # See _normalize_headers for the accepted shapes and the ASCII /
        # RFC 9110 §5.5 coercion rules.
        self._checked = _content_type_pair(content_type)
        if headers:
            self.headers = _normalize_headers(headers, self._checked[0])
        else:
            self.headers = [self._checked[0]]

    async def __call__(self, conn, receive, send) -> None:
        """Send a complete native response when invoked directly.

        Normalized Response sends use to_native and bypass this method.
        """
        await _emit_response(send, self.body, self.status, self.headers)

    def to_native(self) -> NativeResponse:
        """Convert this response to the unified native message (one send).

        The native-path serialiser: a complete ``Response`` becomes a single
        [`NativeResponse`][blackbull.native.NativeResponse] carrying status, headers,
        and body — one object, one ``send``.  Symmetric with
        [`NativeResponse.to_asgi`][NativeResponse.to_asgi] (the boundary conversion); streaming
        response types drive themselves and are not converted here.
        """
        headers = self.headers
        pair, checked = self._checked
        # Reuse the checked content-type only while it is still the leading
        # field; whatever the application added after it is checked here.
        if checked is not None and headers and headers[0] is pair:
            fields = checked.copy()
            if len(headers) > 1:
                fields.extend(headers[1:])
        else:
            fields = headers
        return NativeResponse.complete(int(self.status), fields, self.body)


class JSONResponse(Response):
    """JSON response; return from a handler or pass to BlackBull send.
    """

    def __init__(self, content,
                 status: HTTPStatus | int = HTTPStatus.OK,
                 headers: Mapping | list | None = None):
        super().__init__(json.dumps(content).encode(), status, 'application/json', headers)


class RedirectResponse(Response):
    """Redirect with an empty body and Location; default status is 302.

    url must be ASCII; percent-encode non-ASCII characters first.
    """

    def __init__(self, url: str,
                 status: HTTPStatus | int = HTTPStatus.FOUND,
                 headers: Mapping | list | None = None):
        merged = [(b'location', url.encode('ascii'))]
        if headers:
            merged.extend(headers.items() if isinstance(headers, Mapping) else headers)
        super().__init__(b'', status=status, headers=merged)


def cookie_header(name: str, value: str, path: str = '/',
                  http_only: bool = True) -> tuple[bytes, bytes]:
    """Build a ``set-cookie`` header tuple for response headers.

    Raises ``ValueError`` for a *name* that is not a token, a *value* outside
    RFC 6265 cookie-octets (optionally double-quoted), or a *path* with ';' or
    a control character: each would rewrite or break the cookie.
    """
    if not _octets_within(name, TCHAR_OCTETS) or not name:
        raise ValueError(f'cookie name {name!r} is not an RFC 9110 token')
    bare = value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value
    if not _octets_within(bare, COOKIE_OCTETS):
        raise ValueError(f'cookie value {value!r} is outside RFC 6265 cookie-octets')
    if not _octets_within(path, COOKIE_PATH_OCTETS):
        raise ValueError(f'cookie path {path!r} contains ";" or a control character')
    flags = '; HttpOnly' if http_only else ''
    return (b'set-cookie',
            f'{name}={value}; Path={path}{flags}; SameSite=Lax'.encode())


def _octets_within(text: str, allowed: bytes) -> bool:
    return text.isascii() and not text.encode().translate(None, allowed)


async def _abandon(iterator) -> None:
    """Close a suspended generator without masking a send failure."""
    if inspect.isasyncgen(iterator):
        try:
            await iterator.aclose()
        except Exception:  # noqa: BLE001
            logger.exception('streamed response generator cleanup raised')


class _WhileConnected:
    """Cancel the body once *conn*'s connection is lost, or on [`end`][], and
    raise ``ClientDisconnected`` in place of that cancel."""

    __slots__ = ('_watch', '_task', '_cancels', 'lost')

    def __init__(self, conn):
        self._watch = getattr(getattr(conn, '_receive', None), 'watch_loss', None)
        self._task = None
        self.lost = False

    def __enter__(self):
        self._task = task = asyncio.current_task()
        self._cancels = task.cancelling()
        if self._watch is not None:
            self._watch(self.end)

    def end(self):
        if self._task is not None and not self.lost:
            self.lost = True
            self._task.cancel()

    def __exit__(self, exc_type, exc, tb):
        task, self._task = self._task, None
        if self._watch is not None:
            self._watch(None)
        if (self.lost and task.uncancel() <= self._cancels
                and (exc_type is None or exc_type is asyncio.CancelledError)):
            raise ClientDisconnected() from None


class StreamingResponse:
    """Stream from an async iterator; finalize the generator on completion, cancellation or a failed send.

    Return from a handler, pass to BlackBull send, or invoke as (conn, receive, send).
    """

    def __init__(self, content: AsyncIterator,
                 *,
                 status: int = 200,
                 headers: Mapping | list | None = None,
                 media_type: str = 'text/plain'):
        self._source = self._content = content
        self._status = status
        [default] = _normalize_headers([(b'content-type', media_type)])
        self._headers = _normalize_headers(headers, default)

    async def __call__(self, conn, receive, send) -> None:
        h = list(self._headers)
        if self._status in NO_CONTENT_GENERATED_STATUSES or getattr(conn, '_is_head', False):
            await _abandon(self._source)
            # Keep an unknown HEAD length unknown, even without a first chunk.
            await send(NativeResponse(status=self._status, header=h, body=b'', more_body=True))
            await send(NativeResponse(body=b''))
            return
        await send(NativeResponse(status=self._status, header=h))
        try:
            with _WhileConnected(conn):
                async for chunk in self._content:
                    if isinstance(chunk, str):
                        chunk = chunk.encode()
                    if chunk:
                        await send(NativeResponse(body=chunk, more_body=True))
        except BaseException:
            await _abandon(self._content)
            raise
        await send(NativeResponse(body=b'', more_body=False))


def _validate_sse_metadata(name: str, value, *, reject_nul: bool = False) -> str:
    """Return one metadata value only when it remains one SSE field."""
    text = str(value)
    if '\r' in text or '\n' in text or (reject_nul and '\x00' in text):
        prohibited = 'CR, LF, or NUL' if reject_nul else 'CR or LF'
        raise ValueError(f'SSE {name} must not contain {prohibited}')
    return text


def _format_sse_event(event) -> bytes:
    """Format one SSE event per the WHATWG HTML Living Standard §9.2.6.

    Accepted shapes:

    * ``str`` / ``bytes`` — a bare message; emitted as ``data: <text>\\n\\n``.
    * ``Mapping`` — fields plucked by key (``data``, ``event``, ``id``,
      ``retry``).  ``data`` may be a string with embedded newlines (each
      line emits its own ``data:`` field per the spec).  Bytes and bytearrays
      use strict UTF-8; other non-string ``data`` is JSON-serialised.  ``id``
      and ``event`` are coerced to string, with CR/LF rejected in both and NUL
      rejected in ``id``; ``retry`` is coerced to int milliseconds.  Unknown
      keys are ignored.

    Returns the encoded UTF-8 bytes; the caller pushes them down a
    [`StreamingResponse`][] (or any ASGI body sink) directly.
    """
    if isinstance(event, bytes):
        text = event.decode('utf-8')
        return _sse_data_lines(text) + b'\n'
    if isinstance(event, str):
        return _sse_data_lines(event) + b'\n'
    if isinstance(event, Mapping):
        out = bytearray()
        ev = event.get('event')
        if ev is not None:
            value = _validate_sse_metadata('event', ev)
            out += b'event: ' + value.encode('utf-8') + b'\n'
        eid = event.get('id')
        if eid is not None:
            value = _validate_sse_metadata('id', eid, reject_nul=True)
            out += b'id: ' + value.encode('utf-8') + b'\n'
        retry = event.get('retry')
        if retry is not None:
            out += b'retry: ' + str(int(retry)).encode('ascii') + b'\n'
        data = event.get('data')
        if data is not None:
            if isinstance(data, (bytes, bytearray)):
                payload = bytes(data).decode('utf-8')
            elif isinstance(data, str):
                payload = data
            else:
                payload = json.dumps(data)
            out += _sse_data_lines(payload)
        out += b'\n'
        return bytes(out)
    raise TypeError(
        f"SSE event must be str, bytes, or Mapping; got {type(event).__name__}")


def _sse_data_lines(text: str) -> bytes:
    """Encode *text* as one or more ``data: ...\\n`` lines.

    CR, LF, and CRLF split into multiple ``data:`` fields per WHATWG
    §9.2.5, so the client reconstructs logical lines joined by ``\\n``.
    Empty and trailing lines are preserved.
    """
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    return b''.join(b'data: ' + line.encode('utf-8') + b'\n'
                    for line in text.split('\n'))


class EventSourceResponse(StreamingResponse):
    """Format str, UTF-8 bytes or data/event/id/retry mappings as SSE.

    Data line endings are normalized. Reject CR/LF in event/id and NUL in id.
    Defaults to text/event-stream and Cache-Control: no-cache; headers may override.
    """

    def __init__(self, content: AsyncIterator,
                 *,
                 status: int = 200,
                 headers: Mapping | list | None = None):
        super().__init__(
            content,
            status=status, headers=headers,
            media_type='text/event-stream',
        )
        self._content = self._encode(content)
        if not any(k.lower() == b'cache-control' for k, _ in self._headers):
            self._headers.append((b'cache-control', b'no-cache'))

    @staticmethod
    async def _encode(events):
        """Translate a stream of events into pre-formatted SSE byte chunks."""
        try:
            async for event in events:
                yield _format_sse_event(event)
        except BaseException:
            await _abandon(events)
            raise


def WebSocketResponse(content) -> dict:
    """Build an ASGI ``websocket.send`` event dict from *content*.

    - ``str``  → ``{'type': 'websocket.send', 'text': content}``
    - ``bytes`` → ``{'type': 'websocket.send', 'bytes': content}``
    - anything else → JSON-serialised into the ``text`` field

    Pass the result directly to the ASGI ``send`` callable::

        await send(WebSocketResponse('hello'))
    """
    _warn_deprecated('BBD013')
    if isinstance(content, str):
        return WarnedDict({'type': 'websocket.send', 'text': content})
    if isinstance(content, bytes):
        return WarnedDict({'type': 'websocket.send', 'bytes': content})
    return WarnedDict({'type': 'websocket.send', 'text': json.dumps(content)})


def wrap_native_send(raw_send, conn=None, *, warn_dicts: bool = True):
    """Normalize handler and middleware emissions to native HTTP messages.

    Response objects and the ``(bytes, status, headers)`` form become a
    ``NativeResponse``. HTTP event dicts are converted too; with *warn_dicts*,
    every plain dict warns (BBD010). Unknown events, WebSocket dicts and
    native messages pass through.  A silent stream sent here ends with its
    client only if *conn* is given.
    """
    # Rebuilt per request, so unannotated: an annotation costs ~90 ns per
    # creation (tests/architecture/test_per_request_closure_annotations.py).
    # Accepted shape: event is a Response, StreamingResponse, bytes-like, dict
    # or native message; status and headers apply to the bytes form only.
    async def _send(event, status=HTTPStatus.OK, headers=()):
        if isinstance(event, Response):
            await raw_send(event.to_native())
        elif type(event) is NativeResponse:
            await raw_send(event)
        elif isinstance(event, StreamingResponse):
            # The nested adapter closes over raw_send, not itself or stream;
            # request adapters must remain reclaimable by refcounting alone.
            await event(conn, None, wrap_native_send(raw_send, warn_dicts=warn_dicts))
        elif isinstance(event, (bytes, bytearray, memoryview)):
            body = bytes(event) if not isinstance(event, bytes) else event
            await raw_send(NativeResponse(status=int(status),
                                          header=list(headers),
                                          body=body))
        elif isinstance(event, dict):
            native = _native_from_asgi(event)
            if type(event) is dict:
                if warn_dicts:
                    _warn_deprecated('BBD010')
                if native is event:
                    # Accounted for here, as BBD010 or as BBD012's own dicts.
                    native = WarnedDict(event)
            await raw_send(native)
        else:
            await raw_send(event)

    return _send
