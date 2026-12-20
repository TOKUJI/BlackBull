"""Where a simplified handler parameter comes from, declared in ``Annotated``.

``Header``, ``Cookie`` and ``Query`` read one scalar (``str``, ``int``,
``float``, ``bool``, optionally ``| None``); ``Header`` and ``Query`` also read
``list[...]`` of one.  ``name`` is the name on the wire; omitted, it is the
parameter name, with ``_`` read as ``-`` for a header.  ``Form`` reads an
``application/x-www-form-urlencoded`` body into a dataclass, or a
``multipart/form-data`` one when the dataclass has [`UploadFile`][] fields.
"""
from collections.abc import Mapping
from dataclasses import dataclass, is_dataclass
from enum import Enum
import inspect
import types
import warnings
from typing import Annotated, Any, Callable, NamedTuple, get_args, get_origin, get_type_hints

from .di import Depends
from .multipart import _MultipartForm, UploadFile
from .protocol.field_grammar import method_token_is_valid
from .validation import (_QUERY_COERCERS, _checker, _input_fields, _param_constraints, _plan,
                         _unwrap_optional)


@dataclass(frozen=True, slots=True)
class Header:
    """A request header field; matched case-insensitively."""
    name: str | None = None


@dataclass(frozen=True, slots=True)
class Cookie:
    """A cookie from the ``Cookie`` header."""
    name: str | None = None


@dataclass(frozen=True, slots=True)
class Query:
    """A query parameter under a name other than the parameter's."""
    name: str | None = None


@dataclass(frozen=True, slots=True)
class Form:
    """The form body, bound to the annotated dataclass.  The limits apply to a
    multipart form: past one the request is answered ``413``."""
    max_parts: int = 1000
    max_field_size: int = 1 << 20
    max_file_size: int | None = None


class _RequestParamSpec(NamedTuple):
    """Registration-time plan for one query, header or cookie parameter;
    *name* is its name on the wire and *type* the item type of a list."""
    name: str
    type: type
    coercer: Callable[[str], Any]
    required: bool
    default: Any
    many: bool = False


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
    MULTIPART = 'multipart'


#: Recognised only on an *un*annotated parameter; ``ws: WebSocket`` works
#: under any name.
_WS_PARAM_NAMES = frozenset({'ws', 'websocket'})


def _annotations(fn, params) -> dict:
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
            out[n] = get_type_hints(one, include_extras=True)[n]
        except Exception:
            pass  # unresolvable: keep it as written for the caller to judge
    return out


_BODY_KINDS = (_ParamKind.BODY, _ParamKind.DATACLASS, _ParamKind.FORM, _ParamKind.MULTIPART)
_REQUEST_PARAM_KINDS = (_ParamKind.QUERY, _ParamKind.HEADER, _ParamKind.COOKIE)
_CONSTRAINED_KINDS = _REQUEST_PARAM_KINDS + (_ParamKind.PATH,)
_MARKER_KINDS = {Header: _ParamKind.HEADER, Cookie: _ParamKind.COOKIE,
                 Query: _ParamKind.QUERY, Form: _ParamKind.FORM}


def _param_source(fn, name: str, ann):
    """Find the source on either side of an optional type."""
    marker = None
    optional = False
    while get_origin(inner := _unwrap_optional(ann)) is Annotated:
        optional |= inner is not ann
        ann, *metadata = get_args(inner)
        for item in metadata:
            if type(item) in _MARKER_KINDS:
                if marker is not None:
                    raise TypeError(f"handler {fn.__name__!r}: parameter {name!r} declares "
                                    f"more than one source: {marker!r}, {item!r}")
                marker = item
    return (ann | None if optional else ann), marker


def _list_item(fn, name: str, target) -> tuple[bool, Any]:
    if get_origin(target) is not list:
        return False, target
    if any(get_origin(a) is Annotated for a in get_args(target)):
        raise TypeError(f"handler {fn.__name__!r}: parameter {name!r} annotates a list "
                        f"item; constrain the list itself (MinLen/MaxLen)")
    args = get_args(target)
    return True, args[0] if len(args) == 1 else None


def _request_param_spec(key: str, target, coercer, default, many: bool) -> _RequestParamSpec:
    required = default is inspect.Parameter.empty
    return _RequestParamSpec(name=key, type=target, coercer=coercer, required=required,
                             default=None if required else default, many=many)


def _plan_marked_param(fn, name: str, ann, default, marker, websocket: bool) -> tuple:
    """The plan entry of a parameter whose ``Annotated`` names its source."""
    kind = _MARKER_KINDS[type(marker)]
    where = f"handler {fn.__name__!r}: parameter {name!r}"
    if kind is _ParamKind.FORM:
        if websocket or not (isinstance(ann, type) and is_dataclass(ann)):
            raise TypeError(f"{where}: Form() binds an HTTP form body to a dataclass")
        if default is not inspect.Parameter.empty:
            raise TypeError(f"{where}: a Form() parameter has no default")
        files = _upload_fields(ann)
        if not files:
            if marker != Form():
                raise TypeError(f"{where}: Form() limits apply to a form with UploadFile fields")
            return (name, kind, ann)
        limits = (marker.max_parts, marker.max_field_size, marker.max_file_size)
        if any(n is not None and (not isinstance(n, int) or n < 1) for n in limits):
            raise TypeError(f"{where}: Form() limits are positive integers")
        texts = frozenset(f.name for f in _input_fields(ann) if f.name not in files)
        return (name, _ParamKind.MULTIPART, _MultipartForm(ann, files, texts, *limits))
    many, target = _list_item(fn, name, _unwrap_optional(ann))
    coercer = _QUERY_COERCERS.get(target) if isinstance(target, type) else None
    if coercer is None or (many and kind is _ParamKind.COOKIE):
        raise TypeError(f"{where}: {marker!r} reads str, int, float or bool"
                        + ('' if kind is _ParamKind.COOKIE else ', or a list of one'))
    key = marker.name or (name.replace('_', '-') if kind is _ParamKind.HEADER else name)
    if kind is _ParamKind.HEADER and not (key.isascii() and method_token_is_valid(key.encode('ascii'))):
        raise TypeError(f"{where}: {key!r} is not a header field name")
    return (name, kind, _request_param_spec(key, target, coercer, default, many))


def _upload_fields(model: type) -> dict[str, bool]:
    """``{field name: holds a list}`` for each UploadFile input field of *model*."""
    hints = get_type_hints(model, include_extras=True)
    out = {}
    for f in _input_fields(model):
        ann = hints.get(f.name, f.type)
        while get_origin(ann := _unwrap_optional(ann)) is Annotated:
            ann = get_args(ann)[0]
        if ann is UploadFile:
            out[f.name] = False
        elif get_origin(ann) is list and get_args(ann) == (UploadFile,):
            out[f.name] = True
    return out


@dataclass(frozen=True, slots=True)
class _ParamPlan:
    entries: tuple
    constraints: Mapping[str, tuple]

    def __iter__(self):
        return iter(self.entries)


def _param_plan(fn, path_param_names: set = frozenset(), *,
                websocket: bool = False, path: str = '') -> _ParamPlan:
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
    extras = _annotations(fn, params)

    plan: list[tuple] = []
    for name, p in params.items():
        ann, marker = _param_source(fn, name, extras[name])
        default = p.default
        is_dep = isinstance(default, Depends)
        bare = ann is inspect.Parameter.empty
        if marker is not None:
            if is_dep or name in path_param_names:
                raise TypeError(f"{what} {fn.__name__!r}: parameter {name!r} declares "
                                f"{marker!r}, so it can be neither a path param "
                                f"nor a Depends(...).")
            plan.append(_plan_marked_param(fn, name, ann, default, marker, websocket))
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
            if kind is _ParamKind.PATH and not websocket and default is not inspect.Parameter.empty:
                warnings.warn(
                    f"Simplified handler {fn.__name__!r}: parameter {name!r} matches "
                    f"a path placeholder in {path!r}; its default is never used and "
                    f"the path value shadows any '?{name}=' query key. Rename the "
                    f"parameter (or the placeholder) if you meant a query param.",
                    UserWarning, stacklevel=4)
            plan.append((name, kind, None if bare else
                         _unwrap_optional(ann) if kind is _ParamKind.PATH else ann))
        elif is_dep:
            plan.append((name, _ParamKind.DEPENDS, default))
        elif not websocket and (ann is _Conn or (name == 'request' and bare)):
            # ``Request`` is an alias of ``Connection``.
            plan.append((name, _ParamKind.CONN, None))
        elif not websocket and is_dataclass(ann):
            plan.append((name, _ParamKind.DATACLASS, ann))
        else:
            target = (None if websocket else str) if bare else _unwrap_optional(ann)
            many, target = _list_item(fn, name, target)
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
            plan.append((name, _ParamKind.QUERY, _request_param_spec(name, target, coercer, default, many)))

    read: dict = {}
    for name, kind, payload in plan:
        if kind in _REQUEST_PARAM_KINDS:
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
        if kind is _ParamKind.MULTIPART:
            _plan(ann.model, True)
        elif kind in _BODY_KINDS and is_dataclass(ann):
            _plan(ann, kind is _ParamKind.FORM)
    names = (name for name, kind, _ in plan if kind in _CONSTRAINED_KINDS)
    constraints = _parameter_constraints(fn, names, params, extras)
    return _ParamPlan(tuple(plan), types.MappingProxyType(constraints))


def _parameter_constraints(fn, names, params, hints) -> dict[str, tuple]:
    """Constraints of *fn*'s parameters among *names*.

    A default must satisfy its own constraints, so a binder may check every
    bound value without knowing which were sent.
    """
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
