"""OpenAPI generation from registered routes.

Handler docstrings become summary/description. Dataclass annotations provide body schemas; security requires explicit
configuration. Supply overrides for contracts not expressed by annotations.
"""
from __future__ import annotations

import dataclasses
import inspect
import json
import logging
import types
import typing
from http import HTTPMethod
from typing import Any

from .extension import Extension
from .router import _AnyScheme, _parameter_constraints
from .validation import _constraints, _input_fields

logger = logging.getLogger(__name__)
from .utils import Scheme


# Map of path-converter spec → OpenAPI parameter schema.  Mirrors the
# converter table in router.py but expresses each as JSON-schema rather than
# a regex.
_CONVERTER_SCHEMAS: dict[str, dict] = {
    'str':  {'type': 'string'},
    'int':  {'type': 'integer'},
    'uuid': {'type': 'string', 'format': 'uuid'},
    'path': {'type': 'string'},
}

# HTTP methods that conventionally carry a request body.  These get a
# placeholder ``requestBody`` block.  GET / HEAD / DELETE / OPTIONS do not.
_BODY_METHODS = frozenset({HTTPMethod.POST, HTTPMethod.PUT, HTTPMethod.PATCH})

# What a ValidationError answers.
_VALIDATION_RESPONSE = {
    'description': 'Invalid fields, keyed by dotted path',
    'content': {'application/json': {'schema': {
        'type': 'object',
        'properties': {'errors': {'type': 'object', 'additionalProperties': {'type': 'string'}}},
        'required': ['errors'],
    }}},
}

# Methods that OpenAPI considers operations on a path item.  We emit
# only these; CONNECT and TRACE are valid HTTP but not OpenAPI operations.
_OPENAPI_METHODS = frozenset({
    HTTPMethod.GET, HTTPMethod.PUT, HTTPMethod.POST, HTTPMethod.DELETE,
    HTTPMethod.OPTIONS, HTTPMethod.HEAD, HTTPMethod.PATCH,
})


def _route_serves_http(scheme: Any) -> bool:
    """``True`` when the route is callable over HTTP (not WebSocket-only)."""
    if scheme is None or isinstance(scheme, _AnyScheme):
        return True
    if isinstance(scheme, Scheme):
        return scheme is Scheme.http
    # tuple of schemes
    return any(s is Scheme.http for s in scheme)


def _path_to_oas(template: str) -> str:
    """Convert ``/items/{id:int}`` → ``/items/{id}`` (OpenAPI drops converter spec)."""
    # The router uses `{name}` and `{name:converter}` syntax — replace the
    # latter with the bare name form OpenAPI expects.
    import re  # noqa: PLC0415
    return re.sub(r'\{([a-zA-Z_][a-zA-Z0-9_]*):[^}]+\}', r'{\1}', template)


def _parameters(handler, param_specs: dict[str, str]) -> list[dict]:
    """``in: path`` then ``in: query`` entries for a route.

    Reuses the router's registration-time classifier so the spec cannot
    disagree with what the binder resolves.  A placeholder captured as text
    takes the scalar type the binder coerces it to.  ``Depends`` params, and
    every param of a full-ASGI handler or one the classifier rejects, carry
    no entry.
    """
    from .router import _is_simplified_handler, _param_plan, _ParamKind

    plan: tuple = ()
    if _is_simplified_handler(handler):
        try:
            plan = _param_plan(handler, set(param_specs))
        except (TypeError, ValueError):
            pass  # registration refuses such a handler
    coerced = {name: _PRIMITIVE_SCHEMAS[payload] for name, kind, payload in plan
               if kind is _ParamKind.PATH and isinstance(payload, type)
               and payload in _PRIMITIVE_SCHEMAS}
    out = []
    for name, spec in param_specs.items():
        schema = _CONVERTER_SCHEMAS.get(spec, {'type': 'string'})
        if schema == {'type': 'string'} and name in coerced:
            schema = coerced[name]
        out.append({'name': name, 'in': 'path', 'required': True, 'schema': dict(schema)})
    for name, kind, payload in plan:
        if kind is _ParamKind.QUERY:
            out.append({'name': name, 'in': 'query', 'required': payload.required,
                        'schema': _type_to_schema(payload.type)})
    return out


# ---------------------------------------------------------------------------
# Type → JSON-schema synthesis
#
# Supported:
#   - primitives           — str / int / float / bool / bytes
#   - container generics   — list[X], dict[str, X], tuple[X, ...]
#   - union types          — X | None, Optional[X], X | Y, Union[X, Y]
#   - Python dataclasses   — including nested dataclasses and forward refs
# Unsupported (emits {}):
#   - TypedDict / NamedTuple
#   - Pydantic models      — out of scope; users may post-process the spec
#   - Generic dataclasses with TypeVars
# ---------------------------------------------------------------------------

_PRIMITIVE_SCHEMAS: dict[type, dict] = {
    str:   {'type': 'string'},
    int:   {'type': 'integer'},
    float: {'type': 'number'},
    bool:  {'type': 'boolean'},
    bytes: {'type': 'string', 'format': 'binary'},
}


def _constrained(schema: dict, checks: tuple) -> dict:
    """*schema* with each ``(rule, bound)`` from ``validation._constraints`` applied."""
    for sub in schema.get('anyOf', [schema]):
        if sub.get('type') == 'null':
            continue
        for (_attr, _holds, _message, keyword), bound in checks:
            if keyword in ('min', 'max'):
                keyword += {'array': 'Items', 'object': 'Properties'}.get(sub.get('type'), 'Length')
            if keyword in sub:  # every bound holds, so intersect rather than overwrite
                sub.setdefault('allOf', []).append({keyword: bound})
            else:
                sub[keyword] = bound
    return schema


def _type_to_schema(tp: Any, _seen: frozenset | None = None, *, request: bool = False) -> dict:
    """Convert a Python annotation to an OpenAPI 3.1 / JSON-schema dict.

    Unknown types fall through to an empty ``{}`` — OpenAPI 3.1 treats this
    as "no constraint", which is the right default rather than guessing.
    """
    if tp is None or tp is type(None):
        return {'type': 'null'}

    origin = typing.get_origin(tp)
    if origin is typing.Annotated:
        args = typing.get_args(tp)
        schema = _type_to_schema(args[0], _seen, request=request)
        return _constrained(schema, tuple(_constraints(args[1:], args[0])))

    primitive = _PRIMITIVE_SCHEMAS.get(tp) if isinstance(tp, type) else None  # generics may be unhashable
    if primitive is not None:
        return dict(primitive)

    args = typing.get_args(tp)

    # X | Y, Union[X, Y], Optional[X]
    if origin is typing.Union or origin is types.UnionType:
        non_none = [a for a in args if a is not type(None)]
        has_none = len(non_none) != len(args)
        if len(non_none) == 1:
            schema = _type_to_schema(non_none[0], _seen, request=request)
            if has_none:
                # Cleanest OpenAPI 3.1 expression of "T or null".
                return {'anyOf': [schema, {'type': 'null'}]}
            return schema
        sub = [_type_to_schema(a, _seen, request=request) for a in non_none]
        if has_none:
            sub.append({'type': 'null'})
        return {'anyOf': sub}

    if origin is tuple and args and args[-1] is not Ellipsis:
        return {'type': 'array', 'prefixItems': [_type_to_schema(a, _seen, request=request) for a in args],
                'minItems': len(args), 'maxItems': len(args)}

    # list[X], tuple[X, ...]
    if origin is list or origin is tuple:
        item = args[0] if args else None
        items_schema = _type_to_schema(item, _seen, request=request) if item is not None else {}
        return {'type': 'array', 'items': items_schema}

    # dict[K, V] — JSON keys are always strings; we describe the value type.
    if origin is dict:
        v = args[1] if len(args) == 2 else None
        return {
            'type': 'object',
            'additionalProperties': _type_to_schema(v, _seen, request=request) if v is not None else True,
        }

    if dataclasses.is_dataclass(tp):
        seen = _seen or frozenset()
        if tp in seen:
            # Already being walked further up this branch, so descending
            # again cannot terminate.  ``{}`` is OpenAPI's "any schema",
            # which is the honest answer for a type whose full expansion is
            # infinite; a ``$ref`` would be better but needs a components
            # section this generator does not emit.
            return {}
        return _dataclass_to_schema(tp, seen | {tp}, request=request)

    return {}


def _dataclass_to_schema(cls: Any, _seen: frozenset | None = None, *, request: bool = False) -> dict:
    """Synthesize an OpenAPI schema object for *cls*, a Python dataclass."""
    # Resolve forward references and string-form annotations once, here, so
    # field.type may be either a real class or a `from __future__ import
    # annotations`-style string.
    try:
        hints = typing.get_type_hints(cls, include_extras=True)
    except Exception:
        hints = {}

    props: dict[str, dict] = {}
    required: list[str] = []
    fields = _input_fields(cls) if request else dataclasses.fields(cls)
    for f in fields:
        annotation = hints.get(f.name, f.type)
        field_schema = _type_to_schema(annotation, _seen, request=request)
        if f.default_factory is not dataclasses.MISSING:
            if f.default_factory is list or f.default_factory is tuple:
                field_schema['default'] = []
            elif f.default_factory is dict:
                field_schema['default'] = {}
        elif f.default is dataclasses.MISSING:
            required.append(f.name)
        else:
            # Only attach the default if it round-trips through JSON.
            try:
                field_schema['default'] = json.loads(json.dumps(f.default))
            except (TypeError, ValueError):
                pass  # default isn't JSON-serialisable → omit it from the schema.
        props[f.name] = field_schema

    schema: dict[str, Any] = {
        'type': 'object',
        'title': cls.__name__,
        'properties': props,
    }
    if required:
        schema['required'] = required
    if request:  # the binder refuses an unknown key
        schema['additionalProperties'] = False
    return schema


# ---------------------------------------------------------------------------
# Handler introspection — find dataclass-annotated request body / response
# ---------------------------------------------------------------------------

def _resolved_hints(handler) -> dict[str, Any]:
    """Resolve a handler's annotations, including forward refs.  Returns ``{}`` on failure."""
    try:
        return typing.get_type_hints(handler)
    except Exception:
        return {}


def _find_body_type(sig, hints, param_specs: dict[str, str]) -> Any:
    """Return the annotation of the first dataclass-typed handler parameter
    that is *not* one of the route's path parameters, or ``None``.
    """
    from .di import Depends

    for name, param in sig.parameters.items():
        if name in param_specs:
            continue
        if name in ('scope', 'receive', 'send', 'call_next', 'inner', 'self'):
            continue
        if isinstance(param.default, Depends):
            # DI-provided value, not a request body — never a schema source.
            continue
        ann = hints.get(name, param.annotation)
        if ann is inspect.Parameter.empty:
            continue
        if dataclasses.is_dataclass(ann):
            return ann
    return None


def _docstring_split(handler) -> tuple[str, str]:
    """Return (summary, description) extracted from the handler's docstring."""
    doc = inspect.getdoc(handler)
    if not doc:
        return '', ''
    lines = doc.splitlines()
    summary = lines[0].strip()
    description = '\n'.join(lines[1:]).strip()
    return summary, description


def _operation(handler, param_specs: dict[str, str],
               method: HTTPMethod) -> dict:
    """Build one OpenAPI ``Operation Object`` for the given handler + method."""
    summary, description = _docstring_split(handler)
    op: dict[str, Any] = {}

    if summary:
        op['summary'] = summary
    if description:
        op['description'] = description

    params = _parameters(handler, param_specs)
    if params:
        try:
            constraints = _parameter_constraints(handler, [p['name'] for p in params])
        except TypeError:
            constraints = {}  # Registration rejects invalid constraints.
        for p in params:
            if p['name'] in constraints:
                p['schema'] = _constrained(p['schema'], constraints[p['name']])
        op['parameters'] = params

    try:
        sig = inspect.signature(handler)
    except (TypeError, ValueError):
        sig = inspect.Signature()
    hints = _resolved_hints(handler)
    if method in _BODY_METHODS:
        # Use dataclass body annotations when available; otherwise use an opaque object schema.
        body_type = _find_body_type(sig, hints, param_specs)
        body_schema = _type_to_schema(body_type, request=True) if body_type is not None else {'type': 'object'}
        op['requestBody'] = {
            'content': {'application/json': {'schema': body_schema}},
        }

    # Response schema from the return annotation, when one is given.
    return_type = hints.get('return', sig.return_annotation)
    response_schema = None
    if return_type is not inspect.Signature.empty and return_type is not None and return_type is not type(None):
        response_schema = _type_to_schema(return_type)
    if response_schema:
        op['responses'] = {
            '200': {
                'description': 'OK',
                'content': {'application/json': {'schema': response_schema}},
            },
        }
    else:
        op['responses'] = {'200': {'description': 'OK'}}
    if method in _BODY_METHODS and body_type is not None:
        op['responses']['400'] = {'description': 'Malformed JSON'}
        op['responses']['422'] = _VALIDATION_RESPONSE
    if params and constraints:
        op['responses']['422'] = _VALIDATION_RESPONSE

    return op


def generate_spec(app, *, title: str = 'BlackBull API',
                  version: str = '0.1.0',
                  description: str | None = None) -> dict:
    """Walk *app*'s router and return a dict matching OpenAPI 3.1.

    The dict is JSON-serialisable.  Pass it through ``json.dumps`` (or
    ``JSONResponse``) on the spec route.
    """
    info: dict[str, Any] = {'title': title, 'version': version}
    if description:
        info['description'] = description

    paths: dict[str, dict] = {}
    seen_paths_at_method: set[tuple[str, str]] = set()
    for ri in app._router._route_info:
        if not _route_serves_http(ri.scheme):
            continue
        if getattr(ri.handler, '__blackbull_openapi_internal__', False):
            # Routes the framework itself published (the spec endpoint and
            # the Swagger UI host) — keep them out of their own documentation.
            continue
        oas_path = _path_to_oas(ri.template)
        path_item = paths.setdefault(oas_path, {})
        for method in ri.methods:
            if not isinstance(method, HTTPMethod):
                # methods may already be tuples of HTTPMethod, but be lenient.
                try:
                    method = HTTPMethod(method)
                except ValueError:
                    # Methods outside the stdlib enum (QUERY per RFC 10008,
                    # extension tokens) have no OpenAPI 3.1 operation — 3.2
                    # adds `query`/`additionalOperations`; revisit when the
                    # emitter moves.  Never fake them as another operation.
                    logger.debug(
                        'OpenAPI: skipping method %r on %r — not an OpenAPI '
                        '3.1 operation', method, ri.template)
                    continue
            if method not in _OPENAPI_METHODS:
                continue
            key = (oas_path, method.value)
            if key in seen_paths_at_method:
                # Duplicate registration (or an app.use chain that re-wrapped
                # an existing route) — skip rather than emit a clashing op.
                continue
            seen_paths_at_method.add(key)
            path_item[method.value.lower()] = _operation(
                ri.handler, ri.param_specs, method)

    return {
        'openapi': '3.1.0',
        'info': info,
        'paths': paths,
    }


# ---------------------------------------------------------------------------
# Swagger UI
# ---------------------------------------------------------------------------

# The pinned Swagger UI assets require CDN access.
_SWAGGER_UI_VERSION = '5.17.14'

# Minimal HTML host page for Swagger UI.  The {{spec_url}} placeholder is
# substituted at serve time so users may override the spec route.
_SWAGGER_UI_HTML = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@{version}/swagger-ui.css">
</head>
<body>
<div id="swagger-ui"></div>
<script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@{version}/swagger-ui-bundle.js"></script>
<script>
window.onload = () => {{
  window.ui = SwaggerUIBundle({{
    url: "{spec_url}",
    dom_id: "#swagger-ui",
    deepLinking: true,
  }});
}};
</script>
</body>
</html>
"""


def swagger_ui_html(spec_url: str, title: str = 'BlackBull API — Swagger UI') -> str:
    """Return Swagger UI HTML for spec_url, loading assets from a CDN.
    """
    return _SWAGGER_UI_HTML.format(
        title=title, version=_SWAGGER_UI_VERSION, spec_url=spec_url)




class OpenAPIExtension(Extension):
    """Mount an OpenAPI 3.1 spec endpoint and Swagger UI on a BlackBull app.

    Accepts the same arguments as ``BlackBull.enable_openapi``.  Two
    construction styles are supported, following the framework's
    ``init_app(app)`` extension convention:

    >>> # Eager — wire on construction.
    >>> OpenAPIExtension(app, title='My API', version='1.0.0')

    >>> # Deferred — useful when the app is configured elsewhere.
    >>> ext = OpenAPIExtension(title='My API', version='1.0.0')
    >>> ext.init_app(app)

    After ``init_app``:

    * ``app.extensions['openapi']`` is *self* — collaborators can read the
      configured ``title``/``version``/``spec_path`` from it.
    * Two GET routes are registered: ``spec_path`` (JSON) and ``docs_path``
      (HTML host for Swagger UI), the latter skipped when ``docs_path`` is
      ``None``.
    * Both routes are flagged ``__blackbull_openapi_internal__`` so the spec
      doesn't include itself.
    """

    #: Key under which the extension registers itself in ``app.extensions``.
    #: Follows the ``blackbull-<name>`` → ``<name>`` convention from the
    #: extensions guide; not configurable to avoid a collision-bypass loophole.
    extension_key: str = 'openapi'

    def __init__(self, app: object | None = None, *,
                 title: str = 'BlackBull API',
                 version: str = '0.1.0',
                 description: str | None = None,
                 spec_path: str = '/openapi.json',
                 docs_path: str | None = '/docs') -> None:
        self.title = title
        self.version = version
        self.description = description
        self.spec_path = spec_path
        self.docs_path = docs_path
        self._spec_handler = None
        self._docs_handler = None
        if app is not None:
            self.init_app(app)

    def init_app(self, app) -> None:
        """Wire the spec + docs routes onto *app* through the public API."""
        # Late imports keep this module importable without the rest of the
        # framework being initialised (e.g. in spec-only tools).
        from .response import Response, JSONResponse  # noqa: PLC0415

        existing = app.extensions.get(self.extension_key)
        if existing is not None and existing is not self:
            existing_origin = type(existing).__module__
            raise RuntimeError(
                f"app.extensions[{self.extension_key!r}] is already registered "
                f"by {existing_origin}. Cannot initialise "
                f"{type(self).__module__}.{type(self).__name__}.")

        title, version, description = self.title, self.version, self.description
        spec_path, docs_path = self.spec_path, self.docs_path

        async def _openapi_spec(conn, receive, send):  # noqa: ARG001
            spec = generate_spec(app, title=title, version=version,
                                 description=description)
            await send(JSONResponse(spec))
        # Mark the original handler before registration; changing a wrapper later does not update it.
        _openapi_spec.__blackbull_openapi_internal__ = True
        app.route(methods=HTTPMethod.GET, path=spec_path)(_openapi_spec)
        self._spec_handler = _openapi_spec

        if docs_path is not None:
            ui_title = f'{title} — Swagger UI'

            async def _swagger_ui(conn, receive, send):  # noqa: ARG001
                html = swagger_ui_html(spec_path, title=ui_title)
                await send(Response(html))
            _swagger_ui.__blackbull_openapi_internal__ = True
            app.route(methods=HTTPMethod.GET, path=docs_path)(_swagger_ui)
            self._docs_handler = _swagger_ui

        app.extensions[self.extension_key] = self
