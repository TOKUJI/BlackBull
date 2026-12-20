"""Route registration and dispatch.

RouteGroup is re-exported lazily from app to avoid a circular import.
Handler and middleware contracts are in docs/guide/routing.md.
"""
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Mapping
from contextlib import AsyncExitStack, nullcontext
import dataclasses
from dataclasses import dataclass, field
from enum import Enum
import typing
from typing import Annotated, Any, Callable, NamedTuple, Tuple, Type, Optional, get_args, get_origin
from functools import wraps, partial
from http import HTTPStatus, HTTPMethod
import json
import re
import inspect
import types
from urllib.parse import parse_qsl, unquote_plus
import uuid as _uuid
import warnings

from .di import Depends, _replacement, _resolve_depends
from .params import Cookie, Form, Header, Query
from .errors import HTTPException
from .validation import (ValidationError, _QUERY_COERCERS, _bind_model, _parse_int, _checker, _param_constraints,
                         _plan, _response_fitter, _tests, _unwrap_optional)
from .connection import _is_urlencoded, refuse_scope, stashed_connection
from .native import DictReceive
from .response import (
    Response as _Response, JSONResponse as _JSONResponse,
    StreamingResponse as _StreamingResponse,
)
from .utils import Scheme, do_nothing, is_client_error, is_server_error

# See the module docstring for why RouteGroup is re-exported rather than defined.
def __getattr__(name):
    if name == 'RouteGroup':
        from .app import RouteGroup
        return RouteGroup
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")



import logging

from .protocol.field_grammar import FieldError, media_type, method_token_is_valid
from .protocol.framing import NO_CONTENT_GENERATED_STATUSES
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Converter table
# ---------------------------------------------------------------------------

_CONVERTERS: dict[str, tuple[str, Callable[[str], Any]]] = {
    'str':  (r'[^/]+',                                                                 str),
    'int':  (r'-?[0-9]+',                                                              _parse_int),
    'uuid': (r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}',       _uuid.UUID),
    'path': (r'.+',                                                                    str),
}

_SAMPLE_INPUTS: dict[str, str] = {
    'str':  'test',
    'int':  '42',
    'uuid': '00000000-0000-0000-0000-000000000000',
    'path': 'a/b/c',
}

# Characters that signal regex intent in a string path (after removing
# {param} placeholders).  '.' is deliberately absent — it is common in
# literal paths ('/openapi.json') and harmless.
_REGEX_METACHARS = frozenset('^$*+?()[]|\\')

# Shared empty allowed-methods set returned on trie-lookup hits — hits never
# read it, so one immutable instance avoids a per-hit set() allocation.
_NO_METHODS: frozenset = frozenset()


# ---------------------------------------------------------------------------
# Module-level route-matching helpers (reused by Router and _RouteTrie)
# ---------------------------------------------------------------------------

def _route_scheme_matches(key_scheme: 'Scheme', registered_scheme) -> bool:
    if isinstance(registered_scheme, _AnyScheme):
        return True
    return key_scheme in registered_scheme


def _route_method_matches(key_method, registered_methods: tuple) -> bool:
    return key_method in registered_methods


# ---------------------------------------------------------------------------
# Routing trie — O(path-depth) lookup for string-path routes
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class _TrieNode:
    children: dict[str, '_TrieNode'] = field(default_factory=dict)
    param_child: Optional['_TrieNode'] = None   # matches any single segment
    wildcard_child: Optional['_TrieNode'] = None  # matches rest of path ({name:path})
    # list of (methods_tuple, scheme_key, handler, param_specs)
    # param_specs: tuple of (param_name: str, converter: Callable, is_wildcard: bool)
    entries: list = field(default_factory=list)


class _RouteTrie:
    """Radix trie for O(path-depth) string-path route lookup."""

    def __init__(self) -> None:
        self.root = _TrieNode()
        # Fully-static registered paths → terminal node, keyed on both the raw
        # registered path and its normalized ('/'-joined segments) form, so a
        # canonical request path resolves in one dict probe.  Non-canonical
        # forms (dup/trailing slashes) fall through to the segment walk.
        self._static_full: dict[str, _TrieNode] = {}

    def insert(self, path: str, methods: tuple, scheme_key: Any, handler: Any,
               *, capture_path: bool = True) -> None:
        segments = [s for s in path.split('/') if s]
        node = self.root
        param_specs: list[tuple] = []

        for i, seg in enumerate(segments):
            if seg.startswith('{') and seg.endswith('}'):
                inner = seg[1:-1]
                name, _, spec = inner.partition(':')
                spec = spec or 'str'
                _, converter = _CONVERTERS.get(spec, (None, str))
                if spec == 'path':
                    # Unrejected, ``/a/{p:path}/b`` would register as
                    # ``/a/{p:path}``, silently dropping ``/b``.
                    if i != len(segments) - 1:
                        raise ConfigurationError(
                            f"path converter {seg!r} must be the last segment of "
                            f"route {path!r}: a '{{name:path}}' wildcard consumes "
                            f"all remaining segments, so nothing may follow it."
                        )
                    if capture_path:
                        param_specs.append((name, converter, True))
                    if node.wildcard_child is None:
                        node.wildcard_child = _TrieNode()
                    node.wildcard_child.entries.append(
                        (methods, scheme_key, handler, tuple(param_specs))
                    )
                    return
                param_specs.append((name, converter, False))
                if node.param_child is None:
                    node.param_child = _TrieNode()
                node = node.param_child
            else:
                if seg not in node.children:
                    node.children[seg] = _TrieNode()
                node = node.children[seg]

        node.entries.append((methods, scheme_key, handler, tuple(param_specs)))
        if not param_specs:
            self._static_full[path] = node
            self._static_full['/' + '/'.join(segments)] = node

    def lookup(self, path: str, method: Any, scheme: Any) -> tuple:
        """Return (handler, params, allowed_methods).

        handler is None on miss; allowed_methods is non-empty when the path
        matched but the method was not registered (enables MethodNotApplicable).
        """
        # A probe hit whose entries don't match (method/scheme) still falls
        # through: a param branch may serve the same path with another method.
        node = self._static_full.get(path)
        if node is not None:
            hit = self._match_entries(node.entries, (), method, scheme)
            if hit is not None:
                return (hit[0], hit[1], _NO_METHODS)

        # For a canonical path, split()'s only empty segment is the leading
        # one, stepped over via *start* — so the filtering listcomp is skipped.
        if not path or path.endswith('/') or '//' in path:
            segments = [s for s in path.split('/') if s]
            start = 0
        else:
            segments = path.split('/')
            start = 1 if path[0] == '/' else 0
        n = len(segments)

        # On a miss, collect allowed methods via the recursive walk.
        node = self.root
        idx = start
        caps: tuple = ()
        stack = None
        match_entries = self._match_entries
        while True:
            if idx == n:
                hit = match_entries(node.entries, caps, method, scheme)
                if hit is not None:
                    return (hit[0], hit[1], _NO_METHODS)
            else:
                seg = segments[idx]
                child = node.children.get(seg)
                pc = node.param_child
                wc = node.wildcard_child
                if child is not None:
                    # Record the lower-priority alternatives before descending,
                    # so a dead end below can backtrack to them.
                    if wc is not None:
                        if stack is None:
                            stack = []
                        stack.append((wc, n, caps + ('/'.join(segments[idx:]),)))
                    if pc is not None:
                        if stack is None:
                            stack = []
                        stack.append((pc, idx + 1, caps + (seg,)))
                    node = child
                    idx += 1
                    continue
                if pc is not None:
                    if wc is not None:
                        if stack is None:
                            stack = []
                        stack.append((wc, n, caps + ('/'.join(segments[idx:]),)))
                    node = pc
                    idx += 1
                    caps = caps + (seg,)
                    continue
                if wc is not None:
                    caps = caps + ('/'.join(segments[idx:]),)
                    node = wc
                    idx = n
                    continue
            if not stack:
                break
            node, idx, caps = stack.pop()

        return self._lookup(self.root, segments, start, [], method, scheme)

    @staticmethod
    def _match_entries(entries: list, caps: tuple, method: Any, scheme: Any):
        """First entry whose method, scheme, and converters all accept →
        (handler, params); None when nothing at this terminal matches."""
        for ms, ss, handler, param_specs in entries:
            if method not in ms:
                continue
            if not (isinstance(ss, _AnyScheme) or scheme in ss):
                continue
            try:
                if not param_specs:
                    params = {}
                elif len(param_specs) == 1:
                    name, conv, _ = param_specs[0]
                    params = {name: conv(caps[0])}
                else:
                    params = {name: conv(caps[j])
                              for j, (name, conv, _) in enumerate(param_specs)}
            except (ValueError, TypeError):
                continue
            return (handler, params)
        return None

    def _lookup(self, node: _TrieNode, segments: list, idx: int,
                raw_caps: list, method: Any, scheme: Any) -> tuple:
        """Recursive walk, most specific child first: static > param > wildcard."""
        if idx == len(segments):
            allowed: set = set()
            for (ms, ss, handler, param_specs) in node.entries:
                if not _route_scheme_matches(scheme, ss):
                    continue
                try:
                    params = {name: conv(raw_caps[j])
                              for j, (name, conv, _) in enumerate(param_specs)}
                except (ValueError, TypeError):
                    continue  # converter rejected this segment value
                allowed.update(ms)
                if _route_method_matches(method, ms):
                    return (handler, params, set())
            return (None, {}, allowed)

        seg = segments[idx]
        allowed_all: set = set()

        if seg in node.children:
            h, p, a = self._lookup(
                node.children[seg], segments, idx + 1, raw_caps, method, scheme
            )
            if h is not None:
                return (h, p, set())
            allowed_all.update(a)

        if node.param_child is not None:
            h, p, a = self._lookup(
                node.param_child, segments, idx + 1, raw_caps + [seg], method, scheme
            )
            if h is not None:
                return (h, p, set())
            allowed_all.update(a)

        if node.wildcard_child is not None:
            rest = '/'.join(segments[idx:])
            h, p, a = self._lookup(
                node.wildcard_child, segments, len(segments), raw_caps + [rest], method, scheme
            )
            if h is not None:
                return (h, p, set())
            allowed_all.update(a)

        return (None, {}, allowed_all)


class ConfigurationError(Exception):
    """Raised by Router.validate() when route definitions are inconsistent."""


class _HandledResponseError(Exception):
    """The handler answered for an error; never render a second response."""

    def __init__(self, error: Exception, *, abort: bool = False):
        self.error = error
        self.abort = abort


class _AllMethods(tuple):
    """A mount delegates method policy to its application."""

    def __new__(cls):
        return super().__new__(cls, ('*',))

    def __contains__(self, value):
        return True


class _RequestBodyError(HTTPException):
    """The transport rejected the request body during a read."""


class UnprocessableQuery(ValidationError):
    """RFC 10008 §2.2 — a well-formed QUERY whose contents cannot be processed.

    Raise this from a QUERY handler when the request media type was accepted
    (so 400/415 do not apply) but the query itself is semantically invalid.
    It is answered like any [`ValidationError`][blackbull.ValidationError]:
    ``422 {"errors": {"": detail}}``.
    """

    def __init__(self, detail: str = ''):
        super().__init__({'': detail or 'unprocessable query'})


_NO_PARAMS: Mapping[str, str] = types.MappingProxyType({})


@dataclass(frozen=True, slots=True)
class _RouteInfo:
    template: str
    handler: Callable
    param_specs: Mapping[str, str]
    methods: tuple
    scheme: 'tuple | _AnyScheme'
    name: str | None = None
    # {param_name} written with an explicit ``:converter`` (e.g. {task_id:int}),
    # as opposed to defaulted to 'str'.  Only an explicit spec promises the
    # router itself produces that type, so only these carry a converter →
    # annotation contract for validate() to check: a bare {task_id} is matched
    # as 'str' and re-coerced to the handler's annotation by _adapt_handler, so
    # spec and annotation are *expected* to differ there.
    explicit_param_specs: frozenset = field(default_factory=frozenset)
    response_model: Any = None
    status: HTTPStatus | None = None
    # The parameter plan of a simplified HTTP handler; None for any other.
    plan: tuple | None = None


class RouteInfo(NamedTuple):
    """Immutable snapshot of a single registered route entry.

    Returned by [`BlackBull.get_routes`][BlackBull.get_routes].  One entry is produced per
    ``(route, method)`` pair — a route registered with
    ``methods=[GET, POST]`` yields two ``RouteInfo`` records.

    Attributes:
        method: HTTP method string (e.g. ``"GET"``, ``"BREW"``).
        path: URL template (e.g. ``"/api/echo/{name}"``).
        name: Endpoint name, or ``""`` if the route was registered unnamed.
    """
    method: str
    path: str
    name: str = ""


class _AnyScheme:
    """Match any scheme when registration omits it.
    """

_ANY_SCHEME = _AnyScheme()


class PathNotRegistered(KeyError):
    """Raised when no registered path matches the requested path."""


class MethodNotApplicable(Exception):
    """Raised when the path exists but the HTTP method is not allowed."""
    def __init__(self, allowed_methods):
        self.allowed_methods = tuple(allowed_methods)
        super().__init__(f"Method not allowed. Allowed: {self.allowed_methods}")

def _middleware_param(fn) -> str | None:
    """Return the middleware-chaining parameter name for *fn*, or None.

    Checks for 'call_next' first (Starlette/FastAPI convention), then falls
    back to 'inner' (legacy BlackBull convention) for backwards compatibility.
    """
    return _middleware_name(inspect.signature(fn).parameters)


def _middleware_name(params) -> str | None:
    if 'call_next' in params:
        return 'call_next'
    if 'inner' in params:
        return 'inner'
    return None


def has_middleware_param(fn) -> bool:
    return _middleware_param(fn) is not None


has_inner = has_middleware_param  # backward-compat alias


#: The presence of both channels alone decides full form vs simplified; the
#: name of the leading context param is not part of the test, because a
#: simplified handler never takes ``receive``/``send`` (those are the
#: framework's channels, not request data).
_CHANNEL_PARAMS = frozenset({'receive', 'send'})


def _is_simplified_handler(fn) -> bool:
    """Return True if *fn* lacks the full (conn, receive, send) signature.

    Middlewares (call_next/inner) and variadic handlers (*args/**kwargs) are
    never considered simplified — they can already accept any arguments.
    """
    params = inspect.signature(fn).parameters
    if _middleware_name(params) is not None:
        return False
    for p in params.values():
        if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            return False
    return not _CHANNEL_PARAMS.issubset(params)


def _to_jsonable(value: Any) -> Any:
    """Recursively turn dataclass instances into dicts so ``json.dumps`` works.

    Lists and dicts of dataclasses are also walked.  Anything that's already
    JSON-friendly is returned unchanged.
    """
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if isinstance(value, list):
        return [_to_jsonable(v) for v in value]
    if isinstance(value, tuple):
        return [_to_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: _to_jsonable(v) for k, v in value.items()}
    return value


def _is_body_dataclass_annotation(ann: Any) -> bool:
    """``True`` when *ann* is a Python dataclass (the deserialization target)."""
    return ann is not inspect.Parameter.empty and dataclasses.is_dataclass(ann)


def _decode_json_body(cls: Any, raw: bytes, handler_name: str) -> Any:
    """Malformed JSON is ``400``; JSON that does not fit *cls* is a ``422`` [`ValidationError`][]."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:  # also too deeply nested
        raise HTTPException(
            HTTPStatus.BAD_REQUEST,
            f'malformed JSON body for handler {handler_name!r}: {exc}',
        ) from exc
    return _bind_model(cls, data, raw=raw)


def _lookup_mro(handlers: dict, target_type: type):
    """Find the most specific registered handler, or None."""
    fn = handlers.get(target_type)
    if fn is not None:
        return fn
    for base in target_type.__mro__[1:]:
        fn = handlers.get(base)
        if fn is not None:
            return fn
    return None


_BODY_TYPES = (bytes, str)


def _native_sender(status):
    code = status or HTTPStatus.OK

    async def send_native(result, conn, receive, send):
        if result is None:
            if status is not None:
                await send(_Response(b'', code))
            return True
        if isinstance(result, _Response):
            await send(result)
        elif isinstance(result, _BODY_TYPES):
            await send(_Response(result, code))
        elif isinstance(result, (dict, list)):
            await send(_JSONResponse(_to_jsonable(result), code))
        elif isinstance(result, _StreamingResponse):
            await result(conn, receive, send)
        elif inspect.isasyncgen(result):
            await _StreamingResponse(result, status=code)(conn, receive, send)
        elif dataclasses.is_dataclass(result) and not isinstance(result, type):
            await send(_JSONResponse(dataclasses.asdict(result), code))
        else:
            return False
        return True

    return send_native


_DEFAULT_SENDER = _native_sender(None)


async def _send_no_content(status, result, conn, receive, send) -> bool:
    if result is None:
        await send(_Response(b'', status))
        return True
    if isinstance(result, (_Response, _StreamingResponse)):
        return await _DEFAULT_SENDER(result, conn, receive, send)
    raise TypeError(f'a {status.value} route returns None or a Response; '
                    f'got {type(result).__name__!r}')


def _result_sender(status, response_model):
    if response_model is not None:
        fit = _response_fitter(response_model)
        code = status or HTTPStatus.OK

        async def send_model(result, conn, receive, send):
            await send(_JSONResponse(fit(result), code))
            return True

        return send_model
    if status is None:
        return _DEFAULT_SENDER
    if status in NO_CONTENT_GENERATED_STATUSES:
        return partial(_send_no_content, status)
    return _native_sender(status)


async def _send_unsupported(result, conn, receive, send, converters, fn_name: str, send_result) -> None:
    if converters and (conv := _lookup_mro(converters, type(result))) is not None:
        value = conv(result)
        if await send_result(value, conn, receive, send):
            return
        raise TypeError(
            'a registered converter must return a Response, StreamingResponse, '
            f'bytes, str, dict, list, dataclass, or None; got {type(value).__name__!r}')
    raise TypeError(
        f"Simplified handler {fn_name!r} returned unsupported type "
        f"{type(result).__name__!r}.  Return a Response, str, bytes, "
        f"dict, list, or None, or register a converter with "
        f"app.register_converter({type(result).__name__}, ...)."
    )


def _validate_success_status(status) -> HTTPStatus:
    """*status* as a declarable success status, else ValueError."""
    status = HTTPStatus(status)
    if not 200 <= status < 300:
        raise ValueError(f'status declares a 2xx success status; got {status.value}')
    return status


# ---------------------------------------------------------------------------
# Simplified-handler parameter classification
# ---------------------------------------------------------------------------

class _FieldSpec(NamedTuple):
    """Registration-time plan for one query, header or cookie parameter;
    *name* is its name on the wire and *type* the item type of a list."""
    name: str
    type: type
    coercer: Callable[[str], Any]
    required: bool
    default: Any
    many: bool = False


# Sentinel distinguishing "key absent from the query string" from any value.
_QUERY_MISSING = object()

#: Shared empty lookup for handlers with no declared query parameters.
_NO_QUERY: dict = {}


def _declared_query_values(raw: bytes, by_raw_name: dict[bytes, str],
                           names: dict[str, str]) -> dict[str, bytes]:
    """Raw values for the declared query names only, keyed by parameter and
    last occurrence winning.

    A field without ``=`` is present with an empty value, as in
    ``parse_qsl(..., keep_blank_values=True)``.  Extra fields are skipped
    without decoding; a percent-encoded name is decoded because the full
    parse decoded names too.
    """
    values: dict[str, bytes] = {}
    for part in raw.split(b'&'):
        if not part:
            continue
        name, sep, value = part.partition(b'=')
        if not sep:
            value = b''
        declared = by_raw_name.get(name)
        if declared is None and b'%' in name:
            declared = names.get(unquote_plus(name.decode('latin-1')))
        if declared is not None:
            values[declared] = value
    return values


def _declared_query_lists(raw: bytes, by_raw_name: dict[bytes, str],
                          names: dict[str, str], many: frozenset[str]) -> dict:
    """[`_declared_query_values`][], with every value of a *many* parameter in order."""
    values: dict = {}
    for part in raw.split(b'&'):
        if not part:
            continue
        name, sep, value = part.partition(b'=')
        if not sep:
            value = b''
        declared = by_raw_name.get(name)
        if declared is None and b'%' in name:
            declared = names.get(unquote_plus(name.decode('latin-1')))
        if declared in many:
            values.setdefault(declared, []).append(value)
        elif declared is not None:
            values[declared] = value
    return values


def _parsed_query(raw: bytes, names: dict[str, str], many: frozenset[str] = frozenset()) -> dict:
    """[`_declared_query_lists`][] for a non-ASCII name, from a full latin-1 parse."""
    values: dict = {}
    for key, value in parse_qsl(raw.decode('latin-1'), keep_blank_values=True):
        declared = names.get(key)
        if declared in many:
            values.setdefault(declared, []).append(value)
        elif declared is not None:
            values[declared] = value
    return values


def _absent(spec: _FieldSpec, where: str, fn_name: str):
    """The value of an absent parameter: its default, or a 400 when required."""
    if spec.required:
        detail = f'missing required {where} for handler {fn_name!r}'
        raise _Unbound(detail, HTTPException(HTTPStatus.BAD_REQUEST, detail))
    return list(spec.default) if spec.many and spec.default is not None else spec.default


def _coerced(spec: _FieldSpec, raw, where: str, encoded: bool):
    """*raw* as *spec*'s type, or a 400; *encoded* raw is undecoded query bytes."""
    try:
        return _coerce_declared_query(spec, raw) if encoded else spec.coercer(raw)
    except (ValueError, TypeError) as exc:
        shown = unquote_plus(raw.decode('latin-1')) if encoded else raw
        detail = f'{where}: cannot coerce {shown!r} to {spec.type.__name__}'
        raise _Unbound(detail, HTTPException(HTTPStatus.BAD_REQUEST, detail)) from exc


# Binder-only kinds: one parse of a query with a list parameter, then each list.
_QUERY_PARSE, _QUERY_MANY = object(), object()
_FORM_CONN = ' conn'


def _coerce_declared_query(spec: _FieldSpec, raw: bytes) -> Any:
    """Coerce one raw declared value, decoding only when the fast path cannot:
    an ASCII digit run, optionally after '-', is what ``_parse_int`` accepts."""
    if spec.type is int:
        digits = raw[1:] if raw[:1] == b'-' else raw
        if digits.isdigit():  # ASCII only, as _parse_int requires
            return int(raw)
    return spec.coercer(unquote_plus(raw.decode('latin-1')))


def _conn_of(target, receive):
    """Reuse a Connection or recover/build one from an ASGI scope.

    Bind receive only if unset. Replacing the actor's raw recipient with the
    router's disconnect wrapper recreates a reference cycle through conn.
    """
    conn, built = stashed_connection(target, receive)
    if built and isinstance(target, dict):
        # An *input* ``path_params`` key on a bare scope seeds
        # ``conn.path_params``, for external callers and for unit tests that
        # drive a wrapper directly.  The framework's own writes go the other
        # way, through ``_set_path_params``.
        seed = target.get('path_params')
        if seed:
            conn.path_params.update(seed)
    if conn._receive is None:
        conn._receive = receive.raw if type(receive) is DictReceive else receive
    return conn


def _with_path_params(fn, params: dict):
    """Wrap route *fn* to record *params* before it runs."""
    async def _inject(conn, receive, send):
        try:
            _set_path_params(conn, receive, params)
        except FieldError:
            return await refuse_scope(conn, send)
        return await fn(conn, receive, send)
    _copy_route_hooks(_inject, fn)
    return _inject


def _set_path_params(target, receive, params: dict) -> None:
    """Record matched URL path params on the request's [`Connection`][],
    where the handler reads them back as ``conn.path_params``.

    The no-param fast return keeps a no-param route from ever touching
    ``conn.path_params``, so its lazy backing dict is never allocated.
    """
    if not params:
        return
    _conn_of(target, receive).path_params.update(params)


def _path_param_names(path: str) -> set[str]:
    """The ``{name}`` placeholders declared in a route *path*."""
    return {m.group(1) for m in Router._param_pattern.finditer(path)}


def _schemes(scheme):
    return _ANY_SCHEME if scheme is None or isinstance(scheme, _AnyScheme) else _to_tuple(scheme)


def _scope_types(scheme) -> set[str]:
    """The ``conn.type`` values a route registered for *scheme* can serve."""
    if scheme is _ANY_SCHEME:
        return {'http', 'websocket'}
    return {str(s) for s in scheme if s in (Scheme.http, Scheme.websocket)}


def _is_websocket_route(scheme) -> bool:
    """True when *scheme* selects the WebSocket surface and nothing else.

    A route registered for both schemes keeps the HTTP adaptation: its handler
    has to satisfy the HTTP contract (return a response), and a WebSocket
    object would be the wrong argument for half its traffic.  An omitted
    scheme (``_ANY_SCHEME``) is likewise not WebSocket-only.
    """
    return scheme is not _ANY_SCHEME and bool(scheme) and all(s == Scheme.websocket for s in scheme)


class _ParamKind(Enum):
    """Registration-time handler parameter classification.
    """
    PATH = 'path'
    CONN = 'conn'
    BODY = 'body'
    DATACLASS = 'dataclass'
    DEPENDS = 'depends'
    QUERY = 'query'
    WS = 'ws'
    HEADER = 'header'
    COOKIE = 'cookie'
    FORM = 'form'


_QUERY, _CONN, _PATH, _BODY, _DATACLASS, _WS = (
    _ParamKind.QUERY, _ParamKind.CONN, _ParamKind.PATH, _ParamKind.BODY,
    _ParamKind.DATACLASS, _ParamKind.WS)

#: Recognised only on an *un*annotated parameter; ``ws: WebSocket`` works
#: under any name.
_WS_PARAM_NAMES = frozenset({'ws', 'websocket'})


def _annotations(fn, params, include_extras: bool = False) -> dict:
    """*fn*'s parameter annotations, each resolved on its own so one that
    does not resolve (left as written) leaves the others usable."""
    globalns = getattr(inspect.unwrap(fn), '__globals__', {})
    out = {}
    for n, p in params.items():
        out[n] = p.annotation
        if p.annotation is inspect.Parameter.empty:
            continue
        one = types.SimpleNamespace(__annotations__={n: p.annotation}, __globals__=globalns)
        try:
            out[n] = typing.get_type_hints(one, include_extras=include_extras)[n]
        except Exception:
            pass  # unresolvable: keep it as written for the caller to judge
    return out


_BODY_KINDS = (_ParamKind.BODY, _ParamKind.DATACLASS, _ParamKind.FORM)
_WIRE_KINDS = (_ParamKind.QUERY, _ParamKind.HEADER, _ParamKind.COOKIE)
_CONSTRAINED_KINDS = _WIRE_KINDS + (_ParamKind.PATH,)
_MARKER_KINDS = {Header: _ParamKind.HEADER, Cookie: _ParamKind.COOKIE,
                 Query: _ParamKind.QUERY, Form: _ParamKind.FORM}


def _markers(fn, extras: dict) -> dict:
    """``{parameter: marker}`` for each parameter whose ``Annotated`` names a source."""
    out = {}
    for name, ann in extras.items():
        ann = _unwrap_optional(ann)
        if get_origin(ann) is not Annotated:
            continue
        found = [m for m in get_args(ann)[1:] if type(m) in _MARKER_KINDS]
        if len(found) > 1:
            raise TypeError(f"handler {fn.__name__!r}: parameter {name!r} declares "
                            f"more than one source: {found!r}")
        if found:
            out[name] = found[0]
    return out


def _list_item(fn, name: str, target, extra) -> tuple[bool, Any]:
    """``(True, item)`` for ``list[item]``, else ``(False, target)``; *extra* is
    the annotation with its ``Annotated`` metadata, which no binder checks on an item."""
    if get_origin(target) is not list:
        return False, target
    extra = _unwrap_optional(extra)
    if get_origin(extra) is Annotated:
        extra = _unwrap_optional(get_args(extra)[0])
    if any(get_origin(a) is Annotated for a in get_args(extra)):
        raise TypeError(f"handler {fn.__name__!r}: parameter {name!r} annotates a list "
                        f"item; constrain the list itself (MinLen/MaxLen)")
    args = get_args(target)
    return True, args[0] if len(args) == 1 else None


def _field_spec(key: str, target, coercer, default, many: bool) -> _FieldSpec:
    required = default is inspect.Parameter.empty
    return _FieldSpec(name=key, type=target, coercer=coercer, required=required,
                      default=None if required else default, many=many)


def _marked(fn, name: str, ann, extra, default, marker, websocket: bool) -> tuple:
    """The plan entry of a parameter whose ``Annotated`` names its source."""
    kind = _MARKER_KINDS[type(marker)]
    where = f"handler {fn.__name__!r}: parameter {name!r}"
    if kind is _ParamKind.FORM:
        if websocket or not (isinstance(ann, type) and _is_body_dataclass_annotation(ann)):
            raise TypeError(f"{where}: Form() binds an HTTP form body to a dataclass")
        if default is not inspect.Parameter.empty:
            raise TypeError(f"{where}: a Form() parameter has no default")
        return (name, kind, ann)
    many, target = _list_item(fn, name, _unwrap_optional(ann), extra)
    coercer = _QUERY_COERCERS.get(target) if isinstance(target, type) else None
    if coercer is None or (many and kind is _ParamKind.COOKIE):
        raise TypeError(f"{where}: {marker!r} reads str, int, float or bool"
                        + ('' if kind is _ParamKind.COOKIE else ', or a list of one'))
    key = marker.name or (name.replace('_', '-') if kind is _ParamKind.HEADER else name)
    if kind is _ParamKind.HEADER and not (key.isascii() and method_token_is_valid(key.encode('ascii'))):
        raise TypeError(f"{where}: {key!r} is not a header field name")
    return (name, kind, _field_spec(key, target, coercer, default, many))


def _param_plan(fn, path_param_names: set = frozenset(), *,
                websocket: bool = False) -> tuple[tuple, ...]:
    """Classify parameters once at registration as ``(name, kind, payload)``;
    reject unresolvable forms with TypeError.

    HTTP: path placeholders win, then ``body``/``conn``/``connection``, then
    ``Connection`` (or a bare ``request``), dataclass bodies and query params,
    bare ones as ``str``.  WebSocket: ``WebSocket`` and ``Connection``
    annotations (or their bare names) win, query params must be annotated and
    there is no body.  See docs/getting-started/first-app.md.
    """
    from .connection import Connection as _Conn  # noqa: PLC0415 — cycle-safe
    from .websocket import WebSocket as _WS      # noqa: PLC0415 — cycle-safe

    what = 'WebSocket handler' if websocket else 'Simplified handler'
    params = inspect.signature(fn).parameters
    annotations = _annotations(fn, params)
    extras = _annotations(fn, params, include_extras=True)
    markers = _markers(fn, extras)

    plan: list[tuple] = []
    for name, p in params.items():
        ann = annotations[name]
        default = p.default
        is_dep = isinstance(default, Depends)
        bare = ann is inspect.Parameter.empty
        if name in markers:
            if is_dep or name in path_param_names:
                raise TypeError(f"{what} {fn.__name__!r}: parameter {name!r} declares "
                                f"{markers[name]!r}, so it can be neither a path param "
                                f"nor a Depends(...).")
            plan.append(_marked(fn, name, ann, extras[name], default, markers[name], websocket))
            continue
        if websocket:
            if ann is _WS or (bare and name in _WS_PARAM_NAMES):
                reserved = (_ParamKind.WS, 'the WebSocket object')
            elif ann is _Conn or (bare and name in ('conn', 'connection')):
                reserved = (_ParamKind.CONN, 'the Connection')
            elif name in path_param_names:
                reserved = (_ParamKind.PATH, None)
            else:
                reserved = None
        elif name in path_param_names:
            reserved = (_ParamKind.PATH, None)
        elif name == 'scope':
            # Must precede the query fallback: an unannotated ``scope`` would
            # otherwise bind the query key "scope" instead of failing.
            raise TypeError(
                f"Simplified handler {fn.__name__!r}: parameter 'scope' is not "
                f"supported — BlackBull threads a Connection, not an ASGI scope "
                f"dict, so the name misdescribes what would be injected. Rename "
                f"it to 'conn' and use the typed attributes (conn.headers, "
                f"conn.query_string, conn.cookies, conn.state, conn.extensions). "
                f"Full-form handlers (conn, receive, send) are unaffected — "
                f"their parameters are positional.")
        elif name in ('body', 'conn', 'connection'):
            reserved = (_ParamKind.BODY if name == 'body' else _ParamKind.CONN,
                        f'the request {name}')
        else:
            reserved = None
        if reserved is not None:
            kind, owner = reserved
            if is_dep:
                if kind is _ParamKind.PATH:
                    raise TypeError(
                        f"{what} {fn.__name__!r}: parameter {name!r} is a path "
                        f"param of {sorted(path_param_names)!r} and cannot carry "
                        f"a Depends default.")
                raise TypeError(
                    f"{what} {fn.__name__!r}: parameter {name!r} is reserved for "
                    f"{owner} and cannot carry a Depends default — rename the "
                    f"parameter.")
            plan.append((name, kind, None if bare else
                         _unwrap_optional(ann) if kind is _ParamKind.PATH else ann))
        elif is_dep:
            plan.append((name, _ParamKind.DEPENDS, default))
        elif not websocket and (ann is _Conn or (name == 'request' and bare)):
            # ``Request`` is an alias of ``Connection``.
            plan.append((name, _ParamKind.CONN, None))
        elif not websocket and _is_body_dataclass_annotation(ann):
            plan.append((name, _ParamKind.DATACLASS, ann))
        else:
            target = (None if websocket else str) if bare else _unwrap_optional(ann)
            many, target = _list_item(fn, name, target, extras[name])
            coercer = _QUERY_COERCERS.get(target) if isinstance(target, type) else None
            if coercer is None:
                if websocket:
                    got = 'no annotation' if bare else getattr(ann, '__name__', repr(ann))
                    raise TypeError(
                        f"WebSocket handler {fn.__name__!r}: cannot resolve parameter "
                        f"{name!r} ({got}).  Expected 'ws: WebSocket' (or the bare "
                        f"name 'ws'/'websocket'), 'conn: Connection', a path param of "
                        f"{sorted(path_param_names)!r}, a Depends(...) default, or a "
                        f"query param annotated str/int/float/bool (optionally "
                        f"`| None`) — a WebSocket query param must carry its "
                        f"annotation, it is not inferred.  A WebSocket has no request "
                        f"body, so body and dataclass params have no WebSocket form.  "
                        f"For full control, declare the raw '(conn, receive, send)' "
                        f"signature instead.")
                raise TypeError(
                    f"Simplified handler {fn.__name__!r}: cannot resolve "
                    f"parameter {name!r}. Expected a path param of "
                    f"{sorted(path_param_names)!r}, 'body', 'conn', a "
                    f"parameter annotated with Connection (or named 'request'), "
                    f"a dataclass body param, a Depends(...) default, or a "
                    f"query param annotated str/int/float/bool "
                    f"(optionally `| None`) or a list of one.")
            plan.append((name, _ParamKind.QUERY, _field_spec(name, target, coercer, default, many)))

    read: dict = {}
    for name, kind, payload in plan:
        if kind in _WIRE_KINDS:
            key = (kind, payload.name.lower() if kind is _ParamKind.HEADER else payload.name)
            if key in read:
                raise TypeError(f"{what} {fn.__name__!r}: parameters {read[key]!r} and "
                                f"{name!r} both read {kind.value} {payload.name!r}")
            read[key] = name
    if sum(1 for _, kind, _ in plan if kind in _BODY_KINDS) > 1:
        raise TypeError(
            f"Simplified handler {fn.__name__!r}: more than one parameter would "
            f"consume the request body.  Pick one of 'body', a dataclass-typed "
            f"parameter or a Form.")
    for _, kind, ann in plan:
        if kind in (_ParamKind.BODY, _ParamKind.DATACLASS) and _is_body_dataclass_annotation(ann):
            _plan(ann, False)  # an unsupported constraint fails here, not per request
    return tuple(plan)


class _Unbound(Exception):
    """A request value could not be bound to a handler parameter.

    ``http`` is what an HTTP handler answers with; a WebSocket handshake is
    refused with the message instead.
    """

    def __init__(self, detail: str, http: Exception) -> None:
        super().__init__(detail)
        self.http = http


def _parameter_constraints(fn, names) -> dict[str, tuple]:
    """Constraints of *fn*'s parameters among *names* (query and path).

    A default must satisfy its own constraints, so a binder may check every
    bound value without knowing which were sent.
    """
    params = inspect.signature(fn).parameters
    hints = _annotations(fn, params, include_extras=True)
    out = {}
    for name in names:
        ann = hints.get(name)
        if isinstance(ann, str) and 'Annotated' in ann:
            raise TypeError(f"handler {fn.__name__!r}: cannot resolve the annotation "
                            f"of parameter {name!r}, so its constraints would go "
                            f"unenforced")
        try:
            constraints = _param_constraints(ann)
        except TypeError as exc:
            raise TypeError(f'parameter {name!r}: {exc}') from exc
        if not constraints:
            continue
        default = params[name].default if name in params else None
        if default is not inspect.Parameter.empty and default is not None:
            message = _checker(constraints)(default)
            if message is not None:
                raise TypeError(f"handler {fn.__name__!r}: default {default!r} of "
                                f"parameter {name!r} breaks its constraint: {message}")
        out[name] = constraints
    return out


def _binder(plan: tuple, has_query: bool, fn):
    """``bind(conn, ws)``: *fn*'s keyword arguments for *plan*, which holds
    neither the body nor Depends.  A value breaking an annotated constraint
    is refused with a 422."""
    fn_name = fn.__name__
    constraints = _parameter_constraints(
        fn, [name for name, kind, _ in plan if kind in _CONSTRAINED_KINDS])
    query_specs = tuple((name, payload) for name, kind, payload in plan
                        if kind is _QUERY)
    query_names = {spec.name: name for name, spec in query_specs}
    # A 422 names a parameter as the client sent it.
    wire = {name: payload.name for name, kind, payload in plan if kind in _WIRE_KINDS}
    # A non-ASCII parameter name keeps the full parser: its raw spelling is
    # ambiguous between latin-1 and UTF-8, and that is not the hot path.
    fast_query = bool(query_specs) and all(key.isascii() for key in query_names)
    if fast_query:
        query_by_raw = {key.encode('ascii'): name for key, name in query_names.items()}
    many = frozenset(name for name, spec in query_specs if spec.many)
    if many:
        # One parse serves every query parameter, so it runs as the first entry.
        has_query = False
        plan = ((None, _QUERY_PARSE, None),) + tuple(
            (name, _QUERY_MANY, (payload, f'query parameter {payload.name!r}'))
            if kind is _QUERY and payload.many else (name, kind, payload)
            for name, kind, payload in plan)
    plan = tuple(
        (name, kind, (payload, payload.name.lower().encode('ascii'), f'header {payload.name!r}'))
        if kind is _ParamKind.HEADER else
        (name, kind, (payload, f'cookie {payload.name!r}')) if kind is _ParamKind.COOKIE else
        (name, kind, payload)
        for name, kind, payload in plan)

    def bind(conn, ws) -> dict:
        kwargs: dict = {}
        if has_query:
            raw_qs = conn.query_string or b''
            if fast_query:
                query = (_declared_query_values(raw_qs, query_by_raw, query_names)
                         if raw_qs else _NO_QUERY)
            else:
                query = _parsed_query(raw_qs, query_names) if raw_qs else _NO_QUERY
        for name, kind, payload in plan:
            if kind is _CONN:
                kwargs[name] = conn
            elif kind is _QUERY:
                raw = query.get(name, _QUERY_MISSING)
                if raw is _QUERY_MISSING:
                    if payload.required:
                        detail = f'missing required query parameter {payload.name!r} for handler {fn_name!r}'
                        raise _Unbound(detail, HTTPException(HTTPStatus.BAD_REQUEST, detail))
                    kwargs[name] = payload.default
                else:
                    try:
                        kwargs[name] = (_coerce_declared_query(payload, raw)
                                        if fast_query else payload.coercer(raw))
                    except (ValueError, TypeError) as exc:
                        shown = unquote_plus(raw.decode('latin-1')) if isinstance(raw, bytes) else raw
                        detail = (f'query parameter {payload.name!r}: cannot coerce {shown!r} '
                                  f'to {payload.type.__name__}')
                        raise _Unbound(detail, HTTPException(HTTPStatus.BAD_REQUEST, detail)) from exc
            elif kind is _PATH:
                raw = conn.path_params.get(name, '')
                if payload is not None and not isinstance(raw, payload[0]):
                    try:
                        kwargs[name] = payload[1](raw)
                    except (ValueError, TypeError) as exc:
                        detail = f'path param {name!r}: cannot coerce {raw!r} to {payload[0].__name__}'
                        raise _Unbound(detail, HTTPException(HTTPStatus.NOT_FOUND, detail)) from exc
                else:
                    kwargs[name] = raw
            elif kind is _WS:
                kwargs[name] = ws
            elif kind is _QUERY_PARSE:
                raw_qs = conn.query_string or b''
                query = (_NO_QUERY if not raw_qs else
                         _declared_query_lists(raw_qs, query_by_raw, query_names, many) if fast_query else
                         _parsed_query(raw_qs, query_names, many))
            elif kind is _QUERY_MANY:
                spec, where = payload
                raws = query.get(name)
                kwargs[name] = (_absent(spec, where, fn_name) if raws is None
                                else [_coerced(spec, raw, where, fast_query) for raw in raws])
            elif kind is _ParamKind.HEADER:
                spec, key, where = payload
                fields = conn.headers.getlist(key)
                if not fields:
                    kwargs[name] = _absent(spec, where, fn_name)
                elif spec.many:  # RFC 9110 §5.6.1: one list, however many lines
                    kwargs[name] = [_coerced(spec, item, where, False) for _, v in fields
                                    for part in v.decode('latin-1').split(',')
                                    if (item := part.strip(' \t'))]
                else:
                    kwargs[name] = _coerced(spec, fields[-1][1].decode('latin-1'), where, False)
            elif kind is _ParamKind.COOKIE:
                spec, where = payload
                raw = conn.cookies.get(spec.name)
                kwargs[name] = _absent(spec, where, fn_name) if raw is None else _coerced(spec, raw, where, False)
            else:  # unreachable: callers pass a plan without DEPENDS
                raise AssertionError(f'unexpected param kind {kind!r} for {name!r}')
        return kwargs

    if not constraints:
        return bind
    tests = tuple((name, holds, bound, message) for name, c in constraints.items()
                  for holds, bound, message in _tests(c))

    def checked(conn, ws) -> dict:
        kwargs = bind(conn, ws)
        errors = None
        for name, holds, bound, message in tests:
            value = kwargs[name]
            if value is not None and not holds(value, bound):
                errors = errors or {}
                errors.setdefault(wire.get(name, name), message)
        if errors:
            exc = ValidationError(errors)
            raise _Unbound(f'parameters: {exc}', exc)
        return kwargs
    return checked


_NO_TEARDOWN = nullcontext()


def _teardown_scope(depends_plan: tuple):
    """The per-request context factory: an AsyncExitStack when a provider
    needs teardown (an async generator), else one shared no-op context."""
    if any(dep._kind == Depends._ASYNC_GEN for _, dep in depends_plan):
        return AsyncExitStack
    return lambda: _NO_TEARDOWN


def _overridden(depends_plan: tuple, overrides: dict) -> tuple:
    """``(plan, teardown scope)`` with each overridden provider replaced."""
    plan = tuple((name, _replacement(overrides[dep.provider], dep.use_cache)
                  if dep.provider in overrides else dep)
                 for name, dep in depends_plan)
    return plan, _teardown_scope(plan)


async def _resolved(depends_plan: tuple, kwargs: dict, stack: AsyncExitStack | None) -> dict:
    cache: dict = {}
    for name, dep in depends_plan:
        kwargs[name] = await _resolve_depends(dep, stack, cache)
    return kwargs


def _split_plan(plan: tuple) -> tuple[tuple, tuple, bool, tuple | None]:
    """``(bind plan, depends plan, has query, body entry)``.  The body entry
    binds last, so a bad path or query param is refused unread."""
    bind = []
    depends = []
    body = None
    has_query = False
    for entry in plan:
        name, kind, payload = entry
        if kind is _ParamKind.DEPENDS:
            depends.append((name, payload))
        elif kind is _BODY or kind is _DATACLASS:
            body = entry
        elif kind is _PATH:
            spec = (payload, _QUERY_COERCERS.get(payload, payload)) if isinstance(payload, type) else None
            bind.append((name, kind, spec))
        else:
            has_query |= kind is _QUERY
            bind.append(entry)
    return tuple(bind), tuple(depends), has_query, body


def _body_value(entry: tuple, raw: bytes, fn_name: str):
    _name, kind, ann = entry
    if kind is _DATACLASS or _is_body_dataclass_annotation(ann):
        return _decode_json_body(ann, raw, fn_name)
    return raw


def _adapt_websocket_handler(fn, path: str = '', overrides: dict | None = None):
    """Adapt object handlers with one WebSocket and dependency lifetime per connection.

    A pooled Depends resource may remain held for the whole session.
    """
    from .websocket import WebSocket as _WS  # noqa: PLC0415 — cycle-safe

    bind_plan, depends_plan, has_query, _ = _split_plan(
        _param_plan(fn, _path_param_names(path), websocket=True))

    # The overwhelmingly common shape — a lone ``ws`` — gets a wrapper with no
    # per-connection argument assembly at all.
    if not depends_plan and len(bind_plan) == 1 and bind_plan[0][1] is _ParamKind.WS:
        @wraps(fn)
        async def _ws_wrapper(conn, receive, send):
            await fn(_WS(conn, receive, send))
        return _ws_wrapper

    bind = _binder(bind_plan, has_query, fn)
    teardown_scope = _teardown_scope(depends_plan)

    @wraps(fn)
    async def _ws_plan_wrapper(conn, receive, send):
        ws = _WS(conn, receive, send)
        # Bind what cannot fail on a resource *before* any Depends: a
        # connection about to be refused never acquires one.
        try:
            kwargs = bind(conn, ws)
        except _Unbound as exc:
            await _ws_reject(ws, str(exc))
            return
        if not depends_plan:
            await fn(**kwargs)
            return
        # Teardown is bound to the ``async with``, so it runs on an exception
        # out of the handler exactly as on a clean return.
        if overrides:
            plan, scope = _overridden(depends_plan, overrides)
        else:
            plan, scope = depends_plan, teardown_scope
        async with scope() as stack:
            await fn(**await _resolved(plan, kwargs, stack))

    return _ws_plan_wrapper


async def _ws_reject(ws, detail: str) -> None:
    """Reject a WebSocket handshake whose declared params could not be bound.

    Called before the handler runs, so the client's ``connect()`` fails rather
    than opening and immediately closing.
    """
    logger.info(f'WebSocket handshake rejected: {detail}')
    await ws.reject(_Response(detail.encode(), status=HTTPStatus.BAD_REQUEST,
                              content_type='text/plain; charset=utf-8'))


def _adapt_handler(fn, path: str, converters: dict | None = None, response_model: Any = None,
                   overrides: dict | None = None, status: HTTPStatus | None = None,
                   plan: tuple | None = None):
    """Adapt a simplified HTTP handler.  Without ``Depends`` it gets the plain
    wrapper, which holds no dependency machinery and binds nothing for a
    handler without parameters."""
    path_param_names: set[str] = _path_param_names(path)
    if plan is None:
        plan = _param_plan(fn, path_param_names)

    # A default on a path param is the one registration-time signal that the
    # author may have meant a query param, so say so now rather than let the
    # shadowing surprise them at request time.
    for name, p in inspect.signature(fn).parameters.items():
        if name in path_param_names and p.default is not inspect.Parameter.empty:
            warnings.warn(
                f"Simplified handler {fn.__name__!r}: parameter {name!r} matches "
                f"a path placeholder in {path!r}; its default is never used and "
                f"the path value shadows any '?{name}=' query key. Rename the "
                f"parameter (or the placeholder) if you meant a query param.",
                UserWarning, stacklevel=3)

    form = next((entry for entry in plan if entry[1] is _ParamKind.FORM), None)
    if form is not None:
        # The binder hands the form wrapper the Connection under a key no
        # parameter can have.
        plan = tuple(entry for entry in plan if entry is not form) + ((_FORM_CONN, _CONN, None),)
    bind_plan, depends_plan, has_query, body = _split_plan(plan)
    bind = _binder(bind_plan, has_query, fn) if bind_plan or body else None
    is_async = inspect.iscoroutinefunction(fn)
    fn_name = fn.__name__

    if form is not None:
        form_name, model, form_handler, form_is_async = form[0], form[2], fn, is_async

        @wraps(form_handler)
        async def fn(**kwargs):
            conn = kwargs.pop(_FORM_CONN)
            if not _is_urlencoded(conn.headers):
                raise HTTPException(HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                                    'expected an application/x-www-form-urlencoded body')
            kwargs[form_name] = await conn.form(model)
            return (await form_handler(**kwargs)) if form_is_async else form_handler(**kwargs)
        is_async = True

    send_result = _result_sender(status, response_model)

    if not depends_plan:
        @wraps(fn)
        async def _wrapper(conn, receive, send):
            try:
                conn = _conn_of(conn, receive)
            except FieldError:
                return await refuse_scope(conn, send)
            if bind is not None:
                try:
                    kwargs = bind(conn, None)
                except _Unbound as exc:
                    raise exc.http from exc.__cause__
                if body is not None:
                    kwargs[body[0]] = _body_value(body, await conn.body(), fn_name)
                result = (await fn(**kwargs)) if is_async else fn(**kwargs)
            else:
                result = (await fn()) if is_async else fn()
            if not await send_result(result, conn, receive, send):
                await _send_unsupported(result, conn, receive, send, converters, fn_name, send_result)
            return None
        return _wrapper

    teardown_scope = _teardown_scope(depends_plan)

    @wraps(fn)
    async def _depends_wrapper(conn, receive, send):
        try:
            conn = _conn_of(conn, receive)
        except FieldError:
            return await refuse_scope(conn, send)
        if bind is None:
            kwargs = {}
        else:
            try:
                kwargs = bind(conn, None)
            except _Unbound as exc:
                raise exc.http from exc.__cause__
            if body is not None:
                kwargs[body[0]] = _body_value(body, await conn.body(), fn_name)
        if overrides:
            plan, scope = _overridden(depends_plan, overrides)
        else:
            plan, scope = depends_plan, teardown_scope
        async with scope() as stack:
            kwargs = await _resolved(plan, kwargs, stack)
            result = (await fn(**kwargs)) if is_async else fn(**kwargs)
            # Send inside the stack's scope so provider teardown runs after
            # the client has the response (LIFO on the stack).
            if not await send_result(result, conn, receive, send):
                await _send_unsupported(result, conn, receive, send, converters, fn_name, send_result)
        return None

    return _depends_wrapper


QUERY: str = 'QUERY'
"""The HTTP QUERY method (RFC 10008) — safe, idempotent, cacheable, with a
request body.

``http.HTTPMethod`` has no ``QUERY`` member (RFC 10008 postdates the 3.15
feature freeze; earliest stdlib arrival is 3.16), so BlackBull exports the
method as a plain string usable anywhere a method is accepted::

    from blackbull import QUERY

    @app.route(path='/search', methods=[QUERY])
    async def search(body: bytes): ...

Because ``http.HTTPMethod`` is a ``StrEnum``, this string stays equal- and
hash-compatible with a future ``HTTPMethod.QUERY`` member — routes
registered with it need no migration.
"""


def _validate_method_token(method: str) -> None:
    # ``isascii`` first: encoding a lone surrogate would raise and hide the
    # message the caller needs.
    if (not method.isascii()
            or not method_token_is_valid(method.encode('ascii'))):
        raise ValueError(
            f"Invalid HTTP method token {method!r}: RFC 9110 §5.6.2 requires "
            "a non-empty sequence of visible ASCII tchar characters."
        )


def _to_tuple(value: Any) -> tuple:
    """
    Normalise a value into a tuple.
    Strings and other non-iterables are wrapped in a single-element tuple.
    Any other iterable is converted with tuple().
    """
    if isinstance(value, tuple):
        return value
    if isinstance(value, Iterable) and not isinstance(value, str):
        return tuple(value)
    return (value,)


# Route metadata applies to all responses, including errors.
# Request guards run before dispatch and may raise HTTPException.

_ROUTE_HOOK_ATTRS = ('_bb_response_headers', '_bb_request_guard')


def _copy_route_hooks(dst: Callable, src: Callable) -> None:
    """Propagate any route hooks from *src* onto *dst*.

    Used when the router re-wraps a handler (e.g. the path-param ``_inject``
    closure in [`Router._resolve`][Router._resolve]) so the hooks survive to the
    dispatcher.
    """
    for attr in _ROUTE_HOOK_ATTRS:
        value = getattr(src, attr, None)
        if value is not None:
            setattr(dst, attr, value)


def _accept_query_hooks(media_types: Iterable[str]):
    """Build the ``(response_headers, request_guard)`` hooks implementing the
    ``accept_query`` route option, whose contract is on [`BlackBull.route`][BlackBull.route].

    Serialising the header through [`serialize_list`][] is what validates
    each media type, so an invalid entry raises ``ValueError`` at registration
    rather than producing a malformed header per response.
    """
    from .protocol.structured_fields import Token, serialize_list  # noqa: PLC0415

    types = list(media_types)
    if not types:
        raise ValueError('accept_query must list at least one media type')
    header = serialize_list([(Token(mt), {}) for mt in types])
    accepted = frozenset(mt.strip().lower() for mt in types)
    response_headers = ((b'accept-query', header),)

    def guard(conn) -> None:
        if conn.method != 'QUERY':
            return
        media = request_media_type(conn)
        if not media:
            raise HTTPException(HTTPStatus.BAD_REQUEST,
                                'QUERY request requires a Content-Type')
        if media not in accepted:
            raise HTTPException(HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                                f'unsupported query media type {media!r}')

    return response_headers, guard


def request_media_type(conn) -> str:
    """Return the request's media type (``Content-Type`` sans parameters),
    lowercased; ``''`` when no Content-Type is present.
    """
    return media_type(conn.headers.get(b'content-type', b'')).decode('latin-1')


class _LookupCache:
    """Bound route lookup cache; cache_max=0 disables caching.
    """
    __slots__ = ('cache_max', '_store')

    def __init__(self, cache_max: int) -> None:
        self.cache_max: int = cache_max
        self._store: OrderedDict = OrderedDict()

    def get(self, key):
        """Return ``(hit: bool, result)``.  Refreshes LRU order only when the
        cache is full, so ordering work is skipped until eviction is imminent."""
        store = self._store
        if key in store:
            if len(store) >= self.cache_max:
                store.move_to_end(key)
            return True, store[key]
        return False, None

    def set(self, key, result) -> None:
        """Store *result* under *key*, evicting the least-recently-used entry
        when the cache is full."""
        if self.cache_max <= 0:
            return
        store = self._store
        if len(store) >= self.cache_max:
            store.popitem(last=False)
        store[key] = result

    def clear(self) -> None:
        self._store.clear()

    def __contains__(self, key) -> bool:
        return key in self._store

    def __len__(self) -> int:
        return len(self._store)


# http://taichino.com/programming/1538
class Router:
    """
    String paths live in the routing trie (sole store, including
    ``{param}`` segments); raw ``re.Pattern`` routes live in
    ``self._raw_regex`` and are scanned only on a trie miss.
    """
    _param_pattern = re.compile(r'\{([a-zA-Z_]\w*?)(?::([a-zA-Z_]\w*?))?\}', flags=re.ASCII)

    _DEFAULT_CACHE_MAX: int = 2048

    #: The ``conn.type`` values whose registrations hand ``receive`` to user
    #: code, which makes the app wrap it (BBD011).
    exposes_receive: frozenset[str] = frozenset()

    def __init__(self, cache_max: int = _DEFAULT_CACHE_MAX):
        self._route_info: list[_RouteInfo] = []
        self._named_routes: dict[str, _RouteInfo] = {}
        self._frozen: bool = False
        self._trie = _RouteTrie()
        self._string_paths: set[str] = set()  # answers __contains__ / __repr__
        self._raw_regex: dict = {}
        # (path, method, scheme) → resolved handler, cleared on registration.
        self._cache: _LookupCache = _LookupCache(cache_max)
        # Empty by default (falsy) so the common return paths never consult it,
        # and shared by reference with every adapted handler, so a converter
        # registered after a route is still honoured.
        self._converters: dict[type, Callable] = {}
        self._dependency_overrides: dict[Callable, Callable] = {}
        self._methods: set[str] = set(HTTPMethod)

    def recognizes(self, method: str) -> bool:
        """*method* is a standard method or one a route registers (RFC 9110 §9.1)."""
        return method in self._methods

    @property
    def cache_max(self) -> int:
        """The lookup cache's entry bound; 0 disables caching.  Writable, so
        the cache can be retuned after construction."""
        return self._cache.cache_max

    @cache_max.setter
    def cache_max(self, value: int) -> None:
        self._cache.cache_max = value

    def register_converter(self, type_: type, converter: Callable) -> None:
        """Register *converter* to turn a handler that returns *type_* into a
        sendable (a Response, str/bytes, or JSON-able)."""
        self._converters[type_] = converter

    def __setitem__(
        self,
        key: (Tuple[str | re.Pattern, str | HTTPMethod | Iterable[str | HTTPMethod]]
              | Tuple[str | re.Pattern, str | HTTPMethod | Iterable[str | HTTPMethod],
                      Scheme | Iterable[Scheme] | None]),
        value: Any,
    ):
        """Register *value* under ``(path, methods)`` or ``(path, methods,
        scheme)``, routing the path to whichever of the two stores the class
        docstring describes.  An omitted scheme is stored as ``_ANY_SCHEME``.
        """
        self._register(key, value)

    def _register(self, key, value, *, capture_path: bool = True) -> None:
        if self._frozen:
            raise RuntimeError(
                "Router is frozen — routes cannot be added after startup validation")

        self._cache.clear()

        if len(key) == 3:
            path, methods, scheme = key
        elif len(key) == 2:
            path, methods = key
            scheme = _ANY_SCHEME          # omitted -> match any scheme
        else:
            raise ValueError(
                f"key must be a 2- or 3-element tuple (path, methods) or "
                f"(path, methods, scheme), got: {key!r}"
            )

        methods = _to_tuple(methods)
        for m in methods:
            if isinstance(m, str):
                _validate_method_token(m)
        if not isinstance(methods, _AllMethods):
            self._methods.update(methods)
        scheme_key = _schemes(scheme)

        logger.debug("setitem key=%r", key)

        if isinstance(path, str):
            # Validate converter specs up front — the trie itself defaults an
            # unknown spec to str, which would silently mis-register the route.
            for m in self._param_pattern.finditer(path):
                spec = m.group(2) or 'str'
                if spec not in _CONVERTERS:
                    raise ValueError(
                        f"Unknown converter {spec!r} in path {path!r}. "
                        f"Valid converters: {sorted(_CONVERTERS)}")

            # A regex source string passed as a str path matches nothing, since
            # string paths are literal — reject it loudly rather than 404.
            stripped = self._param_pattern.sub('', path)
            if any(c in _REGEX_METACHARS for c in stripped):
                raise ValueError(
                    f"Path {path!r} contains regex metacharacters; string "
                    f"paths are matched literally (with {{param}} "
                    f"placeholders). Pass a compiled re.Pattern for custom "
                    f"regex routes.")

            self._trie.insert(path, methods, scheme_key, value,
                              capture_path=capture_path)
            self._string_paths.add(path)

        elif isinstance(path, re.Pattern):
            self._raw_regex[(path, methods, scheme_key)] = value

        else:
            logger.error(f"Unexpected type for path: {key!r}")
            raise TypeError(f"path must be str or re.Pattern, got: {path!r}")


    def __getitem__(
        self,
        key: Tuple[str, str | HTTPMethod, Scheme],
    ):
        """
        key: (path: str, method: str | HTTPMethod, scheme: Scheme)

        The query→miss→resolve→store flow; ``_resolve`` does the matching.
        A repeat of the same key skips resolution entirely after the first hit.
        """
        hit, result = self._cache_get(key)
        if hit:
            return result

        result = self._resolve(key)
        self._cache_set(key, result)
        return result

    def _cache_get(self, key: Tuple[str, str | HTTPMethod, Scheme]):
        """Return ``(hit: bool, result)`` for *key*."""
        return self._cache.get(key)

    def _cache_set(self, key: Tuple[str, str | HTTPMethod, Scheme], result) -> None:
        self._cache.set(key, result)

    def _resolve(
        self,
        key: Tuple[str, str | HTTPMethod, Scheme],
    ):
        """Resolve through the trie or regex fallback; raise on a miss.
        """
        key_path, key_method, key_scheme = key

        h, params, trie_allowed = self._trie.lookup(key_path, key_method, key_scheme)
        if h is not None:
            return _with_path_params(h, params) if params else h

        # With no re.Pattern routes registered — the common case — a trie miss
        # is the whole answer and raises here.
        if not self._raw_regex:
            if trie_allowed:
                raise MethodNotApplicable(trie_allowed)
            raise PathNotRegistered(key_path)

        allowed_methods: set = set(trie_allowed)
        for (pattern, ms, ss), fn in self._raw_regex.items():
            m = pattern.match(key_path)
            if not m:
                continue
            if not _route_scheme_matches(key_scheme, ss):
                continue
            allowed_methods.update(ms)
            if self._method_matches(key_method, ms):
                logger.debug("raw-regex hit: pattern=%r fn=%r", pattern, fn)
                if gdict := m.groupdict():
                    return _with_path_params(fn, gdict)
                return fn

        logger.debug("No match: key=%r allowed=%r", key, allowed_methods)
        if allowed_methods:
            raise MethodNotApplicable(allowed_methods)
        raise PathNotRegistered(key_path)

    def __contains__(self, item) -> bool:
        """
        Accept either a plain str (path only) or a (path, method, scheme) tuple.
        True when the path was registered verbatim as a string route, or when
        any raw re.Pattern route matches it.
        """
        if isinstance(item, tuple):
            path = item[0]
        else:
            path = item

        if path in self._string_paths:
            return True

        for (pattern, *_) in self._raw_regex:
            m = pattern.match(path)
            if m:
                logger.debug("%r matches %r? %r", pattern, path, m)
                return True

        return False

    def __repr__(self) -> str:
        return (
            f"{self.__class__.__name__}("
            f"paths={sorted(self._string_paths)!r}, "
            f"raw_regex={self._raw_regex!r})"
        )

    @staticmethod
    def _method_matches(key_method, registered_methods: tuple) -> bool:
        """Return True if key_method matches any entry in registered_methods.

        ``HTTPMethod`` is a ``StrEnum``, so a registered member compares equal
        to the plain token and the two forms are interchangeable.  The match is
        exact: ``'get'`` does not match ``HTTPMethod.GET``.
        """
        return key_method in registered_methods

    def route_fn(self,
                 methods: str | HTTPMethod | Iterable[str | HTTPMethod] = [HTTPMethod.GET],
                 path: str | re.Pattern = '/',
                 scheme: Scheme | Iterable[Scheme] = Scheme.http,
                 name: str | None = None,
                 accept_query: Iterable[str] | None = None,
                 response_model: Any = None,
                 status: int | None = None):
        """Return a decorator that registers the decorated handler.

        See [`BlackBull.route`][BlackBull.route] for ``accept_query``.
        """
        logger.debug('Router.route_fn() is called.')
        if status is not None:
            status = _validate_success_status(status)
        scheme = _schemes(scheme)
        methods = _to_tuple(methods)
        for m in methods:
            if isinstance(m, str):
                _validate_method_token(m)
        hooks = _accept_query_hooks(accept_query) if accept_query is not None else None

        def register(fn):
            logger.debug(f'Router.route_fn.register() is called. {fn}')

            original = fn
            fn, plan = self._adapt(fn, path, scheme, response_model, status)

            if hooks is not None:
                fn._bb_response_headers, fn._bb_request_guard = hooks

            logger.debug((path, methods, scheme))
            self[(path, methods, scheme)] = fn

            self._record_route(path, original, name, methods, scheme, response_model, status, plan)
            return fn

        return register

    def _adapt(self, fn, path, scheme, response_model=None, status=None) -> tuple:
        """``(handler, plan)``: *fn* adapted to ``(conn, receive, send)`` when it
        is a simplified handler, as a WebSocket handler on a WebSocket-only
        route, and the parameter plan of a simplified HTTP handler, else None."""
        simplified = _is_simplified_handler(fn)
        websocket = simplified and _is_websocket_route(scheme)
        if (response_model is not None or status is not None) and (not simplified or websocket):
            raise TypeError('response_model and status apply only to a simplified HTTP handler')
        if response_model is not None and status in NO_CONTENT_GENERATED_STATUSES:
            raise TypeError(f'a {status.value} route sends no content for response_model')
        if not simplified:
            self.exposes_receive |= _scope_types(scheme)
            return fn, None
        if websocket:
            return _adapt_websocket_handler(fn, path, self._dependency_overrides), None
        plan = _param_plan(fn, _path_param_names(path))
        return _adapt_handler(fn, path, self._converters, response_model, self._dependency_overrides,
                              status, plan), plan

    def _register_chain(self, functions, path, methods, scheme,
                        name: str | None = None, original_handler=None,
                        accept_query: Iterable[str] | None = None,
                        response_model: Any = None,
                        status: HTTPStatus | None = None,
                        plan: tuple | None = None):
        """Build a middleware chain from *functions* and register it.

        ``accept_query``'s hooks attach to the chain wrapper, not to the inner
        handler; see [`BlackBull.route`][BlackBull.route] for what the option means.
        """
        if not isinstance(functions, Iterable):
            raise TypeError(f'{functions} is not iterable.')

        fns = list(functions)
        self.exposes_receive |= _scope_types(scheme)
        param = _middleware_param(fns[-1])
        if param is not None:
            inner_chain = partial(fns[-1], **{param: do_nothing})
        else:
            inner_chain = fns[-1]

        for fn in fns[-2::-1]:
            param = _middleware_param(fn)
            if param is None:
                raise ValueError(f'{fn} does not have "inner" or "call_next" in its parameters.')
            inner_chain = partial(fn, **{param: inner_chain})

        # The wrapper takes the three positional channels and nothing else, so
        # _resolve injects path params onto the Connection rather than passing
        # them as kwargs the outermost middleware would reject.
        _ic = inner_chain
        async def _chain_wrapper(conn, receive, send):
            return await _ic(conn, receive, send)

        if accept_query is not None:
            _chain_wrapper._bb_response_headers, _chain_wrapper._bb_request_guard = \
                _accept_query_hooks(accept_query)

        self[(path, methods, scheme)] = _chain_wrapper
        self._record_route(path, original_handler or fns[-1], name, methods, scheme,
                           response_model, status, plan)

    def _record_route(self, path: 'str | re.Pattern', handler: Callable,
                      name: str | None,
                      methods: tuple, scheme: tuple | _AnyScheme,
                      response_model: Any = None,
                      status: HTTPStatus | None = None,
                      plan: tuple | None = None) -> None:
        """Store route metadata for validation, url_path_for, and OpenAPI.

        *path* may be a raw ``re.Pattern`` route (the documented custom-regex
        form): its source string becomes the template and it has no
        ``{param}`` specs — path params come from the pattern's named groups
        at match time.
        """
        if isinstance(path, re.Pattern):
            template, param_specs, explicit_param_specs = path.pattern, {}, frozenset()
        else:
            template = path
            matches = list(self._param_pattern.finditer(path))
            param_specs = {m.group(1): (m.group(2) or 'str') for m in matches}
            explicit_param_specs = frozenset(m.group(1) for m in matches if m.group(2))
        info = _RouteInfo(
            template=template,
            handler=handler,
            param_specs=types.MappingProxyType(param_specs) if param_specs else _NO_PARAMS,
            methods=methods,
            scheme=scheme,
            name=name,
            explicit_param_specs=explicit_param_specs,
            response_model=response_model,
            status=status,
            plan=plan,
        )
        if name is not None:
            if name in self._named_routes:
                raise ValueError(f"Duplicate route name {name!r}")
            self._named_routes[name] = info
        self._route_info.append(info)

    def url_path_for(self, name: str, /, **params) -> str:
        """Return the path for the named route with *params* substituted.

        Raises KeyError if the name is unknown, ValueError if required params
        are missing.
        """
        if name not in self._named_routes:
            raise KeyError(f"No route named {name!r}")
        info = self._named_routes[name]
        missing = info.param_specs.keys() - params.keys()
        if missing:
            raise ValueError(f"url_path_for({name!r}): missing params {sorted(missing)}")
        return self._param_pattern.sub(lambda m: str(params[m.group(1)]), info.template)

    def get_routes(self) -> list[RouteInfo]:
        """Return a snapshot of all registered routes as [`RouteInfo`][].

        Routes are returned in registration order.  A route registered with
        multiple methods (e.g. ``methods=[GET, POST]``) produces one entry
        per method, in the order the methods were declared.  The returned
        list is a fresh shallow copy — callers may sort, filter, or mutate
        it without affecting the live router.
        """
        routes: list[RouteInfo] = []
        for info in self._route_info:
            name = info.name or ""
            for method in info.methods:
                routes.append(RouteInfo(
                    method=method.value if isinstance(method, HTTPMethod) else str(method),
                    path=info.template,
                    name=name,
                ))
        return routes

    def http_routes(self) -> Iterator[_RouteInfo]:
        """Yield each route served over HTTP, in registration order, duplicates included."""
        for info in self._route_info:
            if _route_scheme_matches(Scheme.http, info.scheme):
                yield info

    def validate(self) -> None:
        """Check all route definitions for consistency, then freeze the router.

        Checks performed:

        - Every converter spec names a known converter.
        - Every path param appears in the handler signature (simplified handlers).
        - Converter output type matches the handler's annotation.

        Raises [`ConfigurationError`][] listing all violations found.
        Sets ``self._frozen = True`` on success so no further routes can
        be added.  Called once at app boot from [`BlackBull.run`][BlackBull.run]
        or [`serve`][blackbull.app.serve] — handler bugs that violate the contract
        surface before the first request is served, not after.
        """
        from beartype.door import die_if_unbearable
        from beartype.roar import BeartypeDoorHintViolation, BeartypeException

        errors: list[str] = []

        for info in self._route_info:
            for param_name, spec in info.param_specs.items():
                if spec not in _CONVERTERS:
                    errors.append(
                        f"Route {info.template!r}: unknown converter {spec!r} "
                        f"for {{{param_name}}}")
                    continue

                try:
                    sig = inspect.signature(info.handler)
                except (ValueError, TypeError):
                    continue

                p = sig.parameters.get(param_name)
                if p is None:
                    continue

                # beartype's code generator cannot handle an unresolved string
                # annotation, which is what inspect returns under PEP 563.
                try:
                    hints = typing.get_type_hints(info.handler)
                except Exception:
                    hints = {}
                annotation = hints.get(param_name, inspect.Parameter.empty)
                if annotation is inspect.Parameter.empty:
                    continue

                # See ``_RouteInfo.explicit_param_specs`` for why bare params
                # are exempt from the type-match check.
                if param_name not in info.explicit_param_specs:
                    continue

                _regex_str, converter_fn = _CONVERTERS[spec]
                sample = converter_fn(_SAMPLE_INPUTS[spec])
                try:
                    die_if_unbearable(sample, annotation)
                except BeartypeDoorHintViolation as exc:
                    errors.append(
                        f"Route {info.template!r} param {param_name!r}: "
                        f"converter {spec!r} yields {type(sample).__name__!r} "
                        f"but annotation is {annotation!r}: {exc}")
                except BeartypeException:
                    pass  # beartype's own failure is not the route's fault

        if errors:
            raise ConfigurationError('\n'.join(errors))

        self._frozen = True

    def route(self, methods: str | HTTPMethod | Iterable[str | HTTPMethod] = [HTTPMethod.GET],
              path: str | re.Pattern = '/', scheme: Scheme | Iterable[Scheme] = Scheme.http,
              functions: list = [], middlewares: list = [],
              name: str | None = None,
              accept_query: Iterable[str] | None = None,
              response_model: Any = None,
              status: int | None = None):
        """Register a function or middleware chain in the routing table.

        Three calling conventions:
        1. Decorator with no extra middlewares (``functions`` and ``middlewares``
           both empty) — returns a decorator via ``route_fn``.
        2. ``functions=[...]`` — registers a pre-built chain immediately;
           returns None (same as before).
        3. ``middlewares=[...]`` — returns a decorator; the decorated handler is
           appended to the middleware list before the chain is registered.

        ``name`` registers the route for use with ``url_path_for()``.
        ``accept_query`` is documented on [`BlackBull.route`][BlackBull.route], which
        delegates here.
        """
        logger.debug('Router.route() is called. functions=%r middlewares=%r', functions, middlewares)

        if self._frozen:
            raise RuntimeError(
                "Router is frozen — routes cannot be added after startup validation")

        if functions or middlewares:
            if status is not None:
                status = _validate_success_status(status)
            scheme = _schemes(scheme)
            methods = _to_tuple(methods)

        if functions:
            fns = list(functions)
            original = fns[-1]
            fns[-1], plan = self._adapt(fns[-1], path, scheme, response_model, status)
            self._register_chain(fns, path, methods, scheme,
                                 name=name, original_handler=original,
                                 accept_query=accept_query, response_model=response_model,
                                 status=status, plan=plan)
            return lambda fn: fn

        if middlewares:
            def decorator(fn):
                adapted, plan = self._adapt(fn, path, scheme, response_model, status)
                self._register_chain(list(middlewares) + [adapted],
                                     path, methods, scheme,
                                     name=name, original_handler=fn,
                                     accept_query=accept_query, response_model=response_model,
                                     status=status, plan=plan)
                return fn
            return decorator

        return self.route_fn(methods, path, scheme, name=name,
                             accept_query=accept_query, response_model=response_model,
                             status=status)


class ErrorRouter:
    """Resolve error handlers by exception MRO, status, then default."""

    #: As [`Router.exposes_receive`][], for a full-form error handler.
    exposes_receive: frozenset[str] = frozenset()

    def __init__(self, default: Callable | None = None):
        self._status_handlers: dict[HTTPStatus, Callable] = {}
        self._exc_handlers: dict[Type[BaseException], Callable] = {}
        self._default = default

    def __setitem__(self, key: HTTPStatus | Type[BaseException], fn: Callable):
        """Register *fn* as the handler for a status or an exception class.

        The status must be 4xx or 5xx: the annotation admits any
        ``HTTPStatus``, but registering a handler for, say, ``200`` raises
        ``ValueError``.
        """
        if not _is_simplified_handler(fn):
            self.exposes_receive = frozenset({'http'})
        if isinstance(key, HTTPStatus):
            if not is_client_error(key) and not is_server_error(key):
                raise ValueError(f"{key} is not an error status (4xx/5xx).")
            self._status_handlers[key] = fn
        elif isinstance(key, type) and issubclass(key, BaseException):
            self._exc_handlers[key] = fn
        else:
            raise TypeError(
                f"Key must be an HTTPStatus or an exception class, got {key!r}"
            )

    def __call__(self, key: HTTPStatus | Type[BaseException]) -> Callable:
        """Decorator form: ``@errors(HTTPStatus.NOT_FOUND)``."""
        def decorator(fn: Callable) -> Callable:
            self[key] = fn
            return fn
        return decorator

    def __getitem__(
        self, key: HTTPStatus | Type[BaseException] | BaseException,
    ) -> Callable | None:
        if isinstance(key, HTTPStatus):
            return self._status_handlers.get(key, self._default)
        return self.resolve(key if isinstance(key, type) else type(key))

    def resolve(
        self, exc_class: Type[BaseException],
        status: HTTPStatus | None = None,
    ) -> Callable | None:
        """Use *status* after an exception MRO miss, before the default."""
        if not issubclass(exc_class, BaseException):
            raise TypeError(f"Expected an exception class, got {exc_class!r}")

        if self._exc_handlers and (handler := _lookup_mro(self._exc_handlers, exc_class)) is not None:
            return handler
        if status is None:
            return self._default
        return self._status_handlers.get(status, self._default)

    def __contains__(self, key: HTTPStatus | Type[BaseException] | BaseException) -> bool:
        return self[key] is not None
