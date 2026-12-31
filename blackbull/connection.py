"""Native request representation.

ASGI scopes exist only at compatibility boundaries. Keep conversion fields
in _CONNECTION_FIELDS; state and extensions remain shared after conversion.
"""
import builtins
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, AsyncIterator, Callable, NamedTuple, TypeVar, overload
from urllib.parse import parse_qsl

from .env import get_settings
from .errors import HTTPException
from .headers import Headers
from .validation import _bind_model
from .native import NativeResponse, NativeWSMessage, raw_receive
from .protocol.field_grammar import host_field_value, media_type, normalized_fields
from .request import (collect_body, stream_body, cookies_from_headers,
                      ClientDisconnected, _json_or_none)

_T = TypeVar('_T')

__all__ = ['Connection', 'ClientDisconnected', 'CONNECTION_STASH_KEY',
           'disconnected', 'mark_disconnected']


def disconnected(target) -> bool:
    """True if the client disconnected mid-request. Accepts either a native
    [`Connection`][] (the ``app(conn, …)`` path) or an ASGI ``scope`` dict
    (the ``BB_FORCE_ASGI_SCOPE`` / external-server path)."""
    if isinstance(target, Connection):
        return target.disconnected
    return bool(target.get('_disconnected'))


def mark_disconnected(target) -> None:
    """Record a mid-request client disconnect on a [`Connection`][] or an
    ASGI ``scope`` dict (idempotent — caller guards on [`disconnected`][])."""
    if isinstance(target, Connection):
        target._disconnected = True
    else:
        target['_disconnected'] = True


# Compatibility scope key for reusing the actor-owned Connection.
CONNECTION_STASH_KEY = '_connection'

#: By scope type.  From 2.4 on, an HTTP app may rely on ``send`` to raise once
#: the client has left, and not listen for ``http.disconnect``.
_ASGI_INFO = {'http': {'version': '3.0', 'spec_version': '2.4'},
              'websocket': {'version': '3.0', 'spec_version': '2.2'}}


# Field registry shared by native/ASGI conversions.

class _FieldSpec(NamedTuple):
    """One `Connection` field's relationship to the ASGI scope.

    ``scope_key is None`` marks a **Connection-only** field (``path_params``,
    ``connection_id``, and the private caches) — present on the object but not
    part of the derived ASGI scope, so the conversions skip it.
    """
    attr: str
    scope_key: str | None
    to_scope: Callable[[Any], Any] | None
    from_scope: Callable[[Any], Any] | None


def _identity(v: Any) -> Any:
    return v


def _parse_qsl(data: bytes, max_fields: int | None = None) -> list[tuple[str, str]]:
    """Parse ``application/x-www-form-urlencoded`` / query-string *data* into
    ``(key, value)`` pairs, keeping blank values and decoding UTF-8 with
    ``errors='replace'`` (a malformed query never crashes a handler).
    ``ValueError`` for more than *max_fields*, before any is decoded."""
    return parse_qsl(data.decode('utf-8', errors='replace'), keep_blank_values=True,
                     max_num_fields=max_fields)


def _is_urlencoded(headers: Headers) -> bool:
    """True when the request ``Content-Type`` is urlencoded form data.

    The media type is parsed — split on ``;``, stripped, compared as a token —
    rather than searched for as a substring of the whole header, so a
    ``Content-Type`` that merely contains ``application/x-www-form-urlencoded``
    (or smuggles it in a parameter) is not misread as a form."""
    return (media_type(headers.get(b'content-type', b''))
            == b'application/x-www-form-urlencoded')


def _headers_to_scope(h: Headers) -> list:
    return list(h)                       # Headers iterates as (name, value) pairs


def _headers_from_scope(v: Any) -> Headers:
    return Headers.from_lowered(normalized_fields(v))


def _tuple_to_list(v):
    return list(v) if v is not None else None


def _list_to_tuple(v):
    return tuple(v) if v is not None else None


# Order here is also the emission order of as_scope() (minus the leading
# generated ``asgi`` key). Keep it stable.
_CONNECTION_FIELDS: list[_FieldSpec] = [
    # -- scope-mapped: round-trip through as_scope() / from_scope() ----------
    _FieldSpec('type',         'type',         _identity, _identity),
    _FieldSpec('http_version', 'http_version', _identity, _identity),
    _FieldSpec('method',       'method',       _identity, _identity),
    _FieldSpec('scheme',       'scheme',       _identity, _identity),
    _FieldSpec('path',         'path',         _identity, _identity),
    _FieldSpec('raw_path',     'raw_path',     _identity, _identity),
    _FieldSpec('query_string', 'query_string', _identity, _identity),
    _FieldSpec('root_path',    'root_path',    _identity, _identity),
    _FieldSpec('headers',      'headers',      _headers_to_scope, _headers_from_scope),
    _FieldSpec('client',       'client',       _tuple_to_list, _list_to_tuple),
    _FieldSpec('server',       'server',       _tuple_to_list, _list_to_tuple),
    _FieldSpec('state',        'state',        _identity, _identity),
    _FieldSpec('extensions',   'extensions',   _identity, _identity),
    # -- Connection-only: not part of the ASGI scope (scope_key=None) --------
    _FieldSpec('_path_params',   None, None, None),   # lazy; exposed via the path_params property
    _FieldSpec('connection_id',  None, None, None),   # opaque id, set at accept
    _FieldSpec('_asterisk_form', None, None, None),   # H1 OPTIONS * marker
    _FieldSpec('_body',          None, None, None),   # body cache
    _FieldSpec('_body_read',     None, None, None),   # body-drained flag
    _FieldSpec('_cookies',       None, None, None),   # parsed-cookies cache
    _FieldSpec('_query',         None, None, None),   # parsed-query cache (last-value)
    _FieldSpec('_query_list',    None, None, None),   # parsed-query cache (multivalue)
    _FieldSpec('_form',          None, None, None),   # parsed-form cache
    _FieldSpec('_receive',       None, None, None),   # ASGI receive channel
    _FieldSpec('_disconnected',  None, None, None),   # client-disconnect flag (actor→app)
    _FieldSpec('_ws',            None, None, None),   # WebSocket handshake internals bag
]


# Scope conversions share this subset of the field registry.
_SCOPE_FIELDS: list[_FieldSpec] = [s for s in _CONNECTION_FIELDS if s.scope_key is not None]
_DIRECT_SCOPE_KEYS = tuple(s.attr for s in _SCOPE_FIELDS
                           if s.from_scope is _identity and s.attr == s.scope_key)
_CONVERTED_SCOPE_FIELDS = tuple(s for s in _SCOPE_FIELDS if s.attr not in _DIRECT_SCOPE_KEYS)


def _scope_fields() -> list[_FieldSpec]:
    """Registry entries that participate in the ASGI scope round-trip."""
    return _SCOPE_FIELDS


def stashed_connection(target, receive) -> tuple['Connection', bool]:
    """Return (Connection, freshly_built), reusing the request's stash.

    Only an external scope without a stash needs conversion. Callers apply their
    own state/path-parameter linking to a freshly built connection.
    """
    # Native path: the actor/app hands the typed Connection straight
    # through, so ``target`` *is* the Connection — return it, nothing to build.
    if isinstance(target, Connection):
        return target, False
    conn = target.get(CONNECTION_STASH_KEY) if isinstance(target, dict) else None
    if conn is not None:
        return conn, False
    conn = Connection.from_scope(target, receive)
    if isinstance(target, dict):
        target[CONNECTION_STASH_KEY] = conn
    return conn, True


async def refuse_scope(scope: dict, send) -> None:
    """Answer an ASGI *scope* that [`Connection.from_scope`][] refused as the
    native parsers answer the same request: a bare 400, or close 1002 before
    accept for WebSocket."""
    if scope.get('type') == 'websocket':
        await send(NativeWSMessage.close(code=1002))
    else:
        await send(NativeResponse(status=400, header=[], body=b''))


def bind_receive_channel(target, receive) -> None:
    """Bind the raw receive channel once.

    Never store a disconnect wrapper that captures conn: that creates a reference
    cycle. Preserve a receive channel already bound by an external ASGI host.
    """
    conn = target if isinstance(target, Connection) else (
        target.get(CONNECTION_STASH_KEY) if isinstance(target, dict) else None)
    if conn is not None and conn._receive is None:
        conn._receive = receive


# ---------------------------------------------------------------------------
# The Connection object
# ---------------------------------------------------------------------------

class _Hosted:
    """The ``asgi`` of an external server, whose promises replace BlackBull's own.
    Unset, at no cost, on a request of BlackBull's server."""

    __slots__ = ('_asgi',)


@dataclass(slots=True)
class Connection(_Hosted):
    """One HTTP (or WebSocket) request — the single internal representation.

    Its creator builds it to the request contract: header names are lowercase
    tchar, values carry no edge SP/HTAB and no CTL, ``host`` is at most one
    valid authority, and ``scheme`` is lowercase.  The HTTP/1.1 and HTTP/2
    parsers and [`from_scope`][] do; code that builds one directly must too.
    The router, dispatcher, middleware and handlers rely on it and check
    nothing again.  The ASGI ``scope`` dict is a *derived* view
    ([`as_scope`][]). ``Request`` is a deprecated alias of this class.
    """

    # -- request identity (always set by the parser) ----------------------
    method: str
    path: str
    raw_path: bytes
    headers: Headers                     # always a Headers; never a raw list

    # -- identity present in any conformant ASGI http scope ----------------
    query_string: bytes = b''
    http_version: str = '1.1'
    scheme: str = 'http'

    # -- transport (filled after parse) -----------------------------------
    # ASGI 3.0 allows the port to be ``None`` (e.g. a Unix-socket server, or
    # httpx.ASGITransport which sends ``server: ['testserver', None]``), so the
    # port element is ``int | None``.
    client: tuple[str, int | None] | None = None
    server: tuple[str, int | None] | None = None

    # -- mutable per-request state ----------------------------------------
    state: dict[str, Any] = field(default_factory=dict)
    # Path parameters are lazily allocated and excluded from equality.
    # Converter outputs need not be strings.
    _path_params: dict[str, Any] | None = field(default=None, compare=False, repr=False)
    root_path: str = ''
    type: str = 'http'
    extensions: dict[str, dict] = field(default_factory=dict)
    connection_id: str = ''

    # -- internal (not part of the ASGI scope; excluded from equality) -----
    _asterisk_form: bool = field(default=False, repr=False)
    # A list while [`body`][] is reading: what has arrived so far.
    _body: bytes | list[bytes] | None = field(default=None, compare=False, repr=False)
    _body_read: bool = field(default=False, compare=False, repr=False)
    _cookies: dict[str, str] | None = field(default=None, compare=False, repr=False)
    # Lazily-parsed query caches, mirroring ``cookies``. ``_query_list`` holds
    # the full ``parse_qsl`` result (every value); ``_query`` is the derived
    # last-value-wins view. Split so ``conn.query_list`` returns the multivalue
    # dict and ``conn.query`` never re-parses the raw ``query_string`` to fold it.
    _query: dict[str, str] | None = field(default=None, compare=False, repr=False)
    _query_list: dict[str, list[str]] | None = field(default=None, compare=False, repr=False)
    # Lazily-parsed ``application/x-www-form-urlencoded`` body cache.
    _form: dict[str, str] | None = field(default=None, compare=False, repr=False)
    # Bind only the raw receive recipient; a wrapper capturing conn forms a cycle.
    _receive: Callable | None = field(default=None, compare=False, repr=False)
    # Set by ``mark_disconnected``; ``disconnected`` also reads the bound
    # channel's ``peer_gone``, which is how an HTTP request learns of it.
    _disconnected: bool = field(default=False, compare=False, repr=False)
    # Native-only WebSocket handshake data; never add it to an ASGI scope.
    _ws: dict[str, Any] | None = field(default=None, compare=False, repr=False)

    # ---- path params (lazy — allocated on first access) ------------------

    @property
    def _is_head(self) -> bool:
        return self.state.get('_original_method', self.method) in ('HEAD', b'HEAD')

    @property
    def disconnected(self) -> bool:
        """True once the client dropped mid-request.

        A long-running handler polls this to abandon work whose answer nobody
        is waiting for::

            for row in rows:
                if conn.disconnected:
                    break

        It goes true when the server notices the peer gone (a body read
        that found it closed, a write it refused, an HTTP/2 reset), not the
        instant the peer's FIN lands.  The module-level [`disconnected`][]
        reads the same state at the two ASGI boundaries, where it may live on
        a ``scope`` dict instead.
        """
        return self._disconnected or getattr(self._receive, 'peer_gone', False) is True

    @property
    def path_params(self) -> dict[str, Any]:
        """Router-assigned parameters with converter-coerced values.
        """
        if self._path_params is None:
            self._path_params = {}
        return self._path_params

    @path_params.setter
    def path_params(self, value: dict[str, Any]) -> None:
        self._path_params = value

    # ---- WebSocket subprotocols (derived from the request header) ---------

    @property
    def subprotocols(self) -> list[str]:
        """Return the client's WebSocket subprotocol offers in order."""
        return [
            member.decode('utf-8', errors='replace')
            for _, raw in self.headers.getlist(b'sec-websocket-protocol')
            for part in raw.split(b',')
            if (member := part.strip(b' \t'))
        ]

    # ---- ASGI conversion — generated from _CONNECTION_FIELDS --------------

    def as_scope(self) -> dict:
        """Generate a fresh ASGI 3.0 scope dict (the single native→ASGI point).

        Mutations of the returned dict do not affect the Connection, except
        that ``state`` and ``extensions`` are shared by reference so a
        buffering middleware's writes reach the handler.
        """
        scope: dict = {'asgi': self._asgi_info()}
        for spec in _SCOPE_FIELDS:
            scope[spec.scope_key] = spec.to_scope(getattr(self, spec.attr))
        return scope

    @classmethod
    def from_scope(cls, scope: dict, receive: Any = None) -> 'Connection':
        """Build a Connection from an external ASGI scope.

        The result keeps the contract of a natively parsed Connection: header
        names are lowercase tchar, values carry no edge SP/HTAB and no CTL,
        ``host`` is at most one valid authority, and ``scheme`` is lowercase.
        Raises ``FieldError`` for headers that cannot meet it.  Unknown keys
        are ignored; missing optional keys take the field defaults.
        """
        kwargs = {key: scope[key] for key in _DIRECT_SCOPE_KEYS if key in scope}
        for spec in _CONVERTED_SCOPE_FIELDS:
            if spec.scope_key in scope:
                kwargs[spec.attr] = spec.from_scope(scope[spec.scope_key])
        if 'headers' in kwargs:
            host_field_value(kwargs['headers'].getlist(b'host'))
        if 'scheme' in kwargs:
            kwargs['scheme'] = kwargs['scheme'].lower()
        # A conformant ASGI http/websocket scope always carries method, path,
        # and headers, but default them so ``from_scope`` is total and never
        # raises on a partial scope (e.g. a hand-built one in a unit test, or a
        # minimal lifespan-adjacent scope).
        kwargs.setdefault('method', 'GET')
        kwargs.setdefault('path', '')
        if 'headers' not in kwargs:
            kwargs['headers'] = Headers([])
        # ASGI ``raw_path`` is optional; default it to the encoded path.
        if 'raw_path' not in kwargs:
            kwargs['raw_path'] = kwargs.get('path', '').encode('utf-8')
        conn = cls(**kwargs)
        conn._receive = raw_receive(receive)
        conn._asgi = scope.get('asgi')
        return conn

    def _asgi_info(self) -> dict:
        return (getattr(self, '_asgi', None) or _ASGI_INFO[self.type]).copy()

    def to_asgi_scope(self, *, force_asgi: bool = False) -> dict:
        """Build the compatibility scope with its native Connection stashed.

        force_asgi exercises both conversions. Preserve Connection-only OPTIONS
        state across that rebuild. The caller adds protocol-specific fields afterward;
        state and extensions remain shared for late updates.
        """
        if force_asgi:
            # Dual-path conformance lane (§4.3): emit a **pure** ASGI scope — the
            # exact shape an external server (uvicorn) delivers — with NO stashed
            # Connection. The server's job ends at ``Connection → scope``; the app
            # then does ``scope → Connection`` via ``from_scope`` at dispatch,
            # exercising *both* conversion directions on every request. ``headers``
            # stays the ASGI list-of-tuples form (``as_scope``); the app normalizes
            # it to [`Headers`][] at its entry, as it does for real uvicorn input.
            scope = self.as_scope()
            if self._asterisk_form:
                scope['_asterisk_form'] = True
            return scope

        # Native hot path — direct build, Headers object placed as-is.
        scope = self._scope_contents()
        scope[CONNECTION_STASH_KEY] = self
        return scope

    def _scope_contents(self) -> dict:
        """Build scope entries without the stashed Connection key.

        state and extensions share references; headers remains a Headers object.
        Use only at an ASGI boundary.
        """
        client = self.client
        server = self.server
        scope = {
            'asgi': self._asgi_info(),
            'type': self.type,
            'http_version': self.http_version,
            'method': self.method,
            'scheme': self.scheme,
            'path': self.path,
            'raw_path': self.raw_path,
            'query_string': self.query_string,
            'root_path': self.root_path,
            'headers': self.headers,
            'client': list(client) if client is not None else None,
            'server': list(server) if server is not None else None,
            'state': self.state,
            'extensions': self.extensions,
        }
        if self._asterisk_form:
            scope['_asterisk_form'] = True
        return scope

    # ---- body access (single-drain cache) --------------------------------

    async def body(self) -> bytes:
        """Return the complete request body, draining ``receive`` at most once.

        Every call (and [`json`][] / [`text`][]) returns all of it: a later
        one, one made while another reads, and one made after another was
        cancelled. A mid-body disconnect raises [`ClientDisconnected`][],
        each time. Raises ``RuntimeError`` if [`stream`][] already consumed
        the body — the channel is a single drain, so there is nothing left to
        buffer.
        """
        body = self._body
        if body is None:
            if self._body_read:
                raise RuntimeError(
                    'Connection.body() unavailable: stream() has already consumed '
                    'the request body incrementally.')
            self._body_read = True
            body = self._body = []
        if isinstance(body, list):
            await collect_body(self._receive, body)
            if self._body is body:      # the first of the calls that shared it
                self._body = body[0] if len(body) == 1 else b''.join(body)
        return self._body  # type: ignore[return-value]

    async def stream(self) -> AsyncIterator[bytes]:
        """Yield body chunks once; mutually exclusive with body/json/text buffering.

        Mixing modes raises RuntimeError; mid-body disconnect raises ClientDisconnected.
        """
        if self._body_read:
            raise RuntimeError(
                'Connection.stream() cannot run after body()/json()/text() '
                'has already drained (and buffered) the request body.')
        self._body_read = True
        async for chunk in stream_body(self._receive):
            yield chunk

    def _body_chunks(self) -> AsyncIterator[bytes]:
        """The body as [`stream`][] yields it, or as [`body`][] buffered it."""
        if self._body is None:
            return self.stream()
        return self._buffered_chunks()

    async def _buffered_chunks(self) -> AsyncIterator[bytes]:
        data = await self.body()
        block = 256 << 10
        for offset in range(0, len(data), block):
            yield data[offset:offset + block]

    async def json(self) -> Any:
        """Parse the cached body as JSON (``None`` on empty/invalid input)."""
        return _json_or_none(await self.body())

    async def text(self, encoding: str = 'utf-8') -> str:
        """Decode the cached body as text (``errors='replace'``)."""
        return (await self.body()).decode(encoding, errors='replace')

    @property
    def cookies(self) -> dict[str, str]:
        """Cookies from the ``Cookie`` header, parsed once and cached."""
        if self._cookies is None:
            self._cookies = cookies_from_headers(self.headers)
        return self._cookies

    # ---- parsed query params (lazy, mirroring cookies) --------------------

    @property
    def query_list(self) -> dict[str, list[str]]:
        """Return all query values per key, parsed once; query keeps only the last value.
        """
        if self._query_list is None:
            values: dict[str, list[str]] = {}
            for k, v in _parse_qsl(self.query_string):
                values.setdefault(k, []).append(v)
            self._query_list = values
        return self._query_list

    @property
    def query(self) -> dict[str, str]:
        """Query params as ``dict[str, str]``, parsed once and cached.

        Last value wins on repeated keys (``?tag=a&tag=b`` → ``{'tag': 'b'}``).
        This is the honest exit for what the declared-parameter form cannot
        express — keys not known at registration time. It
        does **not** coerce types (that is the declared form's job, which also
        answers a malformed value with 400 rather than a silent fallback).
        """
        if self._query is None:
            self._query = {k: vs[-1] for k, vs in self.query_list.items()}
        return self._query

    @overload
    async def form(self) -> dict[str, str]:
        """The fields as strings."""

    @overload
    async def form(self, model: builtins.type[_T]) -> _T:
        """The fields bound to *model*."""

    async def form(self, model: builtins.type | None = None) -> Any:
        """``application/x-www-form-urlencoded`` body, parsed once and cached.

        With a dataclass *model*, returns an instance built from the fields:
        numbers are parsed, an absent ``bool`` is ``False``, an empty optional
        field is ``None`` and unknown fields (a CSRF token) are ignored.
        Anything else raises [`ValidationError`][blackbull.ValidationError].

        Reads the body through [`body`][], so a later [`json`][] /
        [`text`][] call reuses the cached bytes.  On a non-form
        ``Content-Type`` (or no body) it returns ``{}`` rather than raising,
        and does not touch the body.  A form of more than ``BB_FORM_MAX_FIELDS``
        fields is answered ``413``.  For multipart uploads declare a
        ``Form()`` dataclass with [`UploadFile`][blackbull.UploadFile] fields.
        """
        if self._form is None:
            if _is_urlencoded(self.headers):
                await self._urlencoded_form()
            else:
                self._form = {}
        if model is None:
            return self._form
        return _bind_model(model, self._form, raw=None)

    async def _urlencoded_form(self) -> dict[str, str]:
        if self._form is None:
            body = await self.body()
            limit = get_settings().form_max_fields
            try:
                self._form = dict(_parse_qsl(body, limit or None))
            except ValueError as exc:
                raise HTTPException(HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                                    f'more than {limit} form fields') from exc
        return self._form
