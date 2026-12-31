# OpenAPI and Swagger UI

One call publishes a machine-readable spec of your API and an
interactive UI for exploring it.

```python
from blackbull import BlackBull

app = BlackBull()

@app.route(path='/items/{item_id:int}')
async def get_item(item_id: int):
    """Get one item.

    Returns the item with the given numeric id.
    """
    return {'id': item_id}

app.enable_openapi(title='Items API', version='1.0.0')
```

Browse to:

- `http://localhost:8000/openapi.json` — OpenAPI 3.1 JSON
- `http://localhost:8000/docs` — Swagger UI (loads from CDN)

Both routes are GET-only and self-documenting: the spec
describes every HTTP route the app exposes but *excludes itself*
and the docs page.

## What ends up in the spec

| Source | Mapped to |
|---|---|
| Route template (`/items/{item_id:int}`) | OpenAPI path (`/items/{item_id}`) with a `parameters` entry. A compiled-regex route is left out. |
| Path-param converter (`int` / `str` / `uuid` / `path`) | Path-parameter `schema` (see [Typed routes](routing.md#typed-routes)); a text placeholder takes the handler's scalar annotation, e.g. `item_id: int` → `integer` |
| HTTP methods on the route | Operation objects under the path |
| Handler docstring — first line | Operation `summary` |
| Handler docstring — rest | Operation `description` |
| HTTP-only (no `scheme=Scheme.websocket`) | Included.  WebSocket routes are skipped. |
| Simplified-handler [query params](requests-and-responses.md#query-parameters) (`q: str, page: int = 1`) and [header, cookie](requests-and-responses.md#headers-cookies-and-forms-as-parameters) params | `in: query` / `in: header` / `in: cookie` entries under their wire names — schema from the annotation (an array for `list[T]`), `required` from default-presence.  `Depends` params are not request inputs and are excluded. |
| `POST` / `PUT` / `PATCH` route | A placeholder `requestBody: {type: object}` when the handler may read the body — it takes `body`, a dataclass (real schema, below), `conn` or a `Depends` provider, or is a full `(conn, receive, send)` handler. Forms require a body. Direct uploads and forms with `UploadFile` fields use `multipart/form-data`; text-only forms use `application/x-www-form-urlencoded`. |
| `route(status=...)` | The success response's status code; `204`/`205` carry no `content` (see [Return value mapping](../getting-started/first-app.md#return-value-mapping)) |

OpenAPI ignores `Accept`, `Content-Type` and `Authorization` as header
parameters. BlackBull binds them at runtime but omits them from the parameter list.

## `app.enable_openapi(...)` parameters

| Parameter | Default | Notes |
|---|---|---|
| `title` | `'BlackBull API'` | Spec `info.title` and the Swagger UI page title. |
| `version` | `'0.1.0'` | Spec `info.version`. |
| `description` | `None` | Spec `info.description` (Markdown — Swagger UI renders it). |
| `spec_path` | `'/openapi.json'` | Route that returns the JSON.  Regenerated on every request. |
| `docs_path` | `'/docs'` | Route that returns the Swagger UI host page.  Pass `None` to skip the UI and serve only the JSON. |

Call `enable_openapi()` once, **after** the rest of your routes
are registered.

## The `OpenAPIExtension` class

`enable_openapi()` is a thin wrapper around the extension class
`blackbull.openapi.OpenAPIExtension`, which is BlackBull's
in-tree reference implementation of the `init_app(app)` convention
from [Extensions](extensions.md).  Use the class directly when
you want to keep a handle on the running extension or when you
prefer the explicit two-step style:

```python
from blackbull import BlackBull
from blackbull.openapi import OpenAPIExtension

app = BlackBull()

# Deferred — useful when the app is configured elsewhere.
docs = OpenAPIExtension(title='Items API', version='1.0.0')
docs.init_app(app)

# The extension is reachable as a registry entry:
assert app.extensions['openapi'] is docs
```

Alternatively, initialize a fresh app eagerly with
`docs = OpenAPIExtension(app, title='Items API', version='1.0.0')`.
Choose one style; do not register two instances on the same app.

Why use the class form?

- Mounting more than once on the same app raises `RuntimeError`
  instead of silently shadowing — the same collision-check
  pattern the extensions guide recommends for third-party
  extensions.
- The instance survives in `app.extensions['openapi']`, so an
  admin route or a status middleware can introspect the
  configured `title` / `version` / `spec_path` rather than
  hard-coding them.
- It documents — by being public, audited, and tested — the
  exact convention third-party `blackbull-<name>` packages
  should follow.

## Real schemas via dataclasses

Annotate a handler parameter with a Python `dataclass` and the
spec gains a real request-body schema; annotate the return type
and the spec gains a real response schema.  No extra dependency
— `dataclasses` is in the standard library.

```python
from dataclasses import dataclass, field
from http import HTTPMethod

@dataclass
class CreateTask:
    title: str
    completed: bool = False
    tags: list[str] = field(default_factory=list)

@dataclass
class Task:
    id: int
    title: str
    completed: bool

@app.route(methods=HTTPMethod.POST, path='/tasks')
async def create_task(body: CreateTask) -> Task:
    ...
```

Produces, in the spec:

```json
"/tasks": {
  "post": {
    "requestBody": {
      "content": {"application/json": {"schema": {
        "type": "object",
        "title": "CreateTask",
        "properties": {
          "title":     {"type": "string"},
          "completed": {"type": "boolean", "default": false},
          "tags":      {"type": "array", "items": {"type": "string"}, "default": []}
        },
        "required": ["title"]
      }}}
    },
    "responses": {
      "200": {
        "description": "OK",
        "content": {"application/json": {"schema": {
          "type": "object", "title": "Task",
          "properties": {
            "id":        {"type": "integer"},
            "title":     {"type": "string"},
            "completed": {"type": "boolean"}
          },
          "required": ["id", "title", "completed"]
        }}}
      }
    }
  }
}
```

Supported in field annotations and return types:

| Python annotation | OpenAPI schema |
|---|---|
| `str` / `int` / `float` / `bool` / `bytes` | `{"type": "string"}` etc. |
| `T \| None`, `Optional[T]` | `{"anyOf": [<T>, {"type": "null"}]}` |
| `T \| U` (PEP 604 union) | `{"anyOf": [<T>, <U>]}` |
| `list[T]`, `tuple[T, ...]` | `{"type": "array", "items": <T>}` |
| `dict[str, V]` | `{"type": "object", "additionalProperties": <V>}` |
| Nested `@dataclass` | recursive object schema |
| Field default | JSON-serializable defaults and empty `list`, `dict` or `tuple` factories are shown. Other factories make the field optional without running them. |
| `init=False` | Omitted from request bodies, included in response schemas. |
| Field without default | added to `required:` |
| Request body dataclass | `"additionalProperties": false`, as an unknown key is refused |

Anything not in this list (`TypedDict`, `NamedTuple`, generic
dataclasses with `TypeVar`s, Pydantic models, etc.) falls
through to `{}` — OpenAPI 3.1 treats that as "no constraint",
which is the right default rather than a wrong guess.

## Limiting a response: `response_model`

A return annotation only describes the response; the handler's value is
sent as returned.  Pass `response_model` to send only the model's fields:

```python
@dataclass
class Public:
    id: int

@app.route(path='/profile', response_model=Public)
async def profile():
    return {'id': 1, 'internal': 'x'}   # sends {"id": 1}
```

- The model is a dataclass or `list[...]` of one, and it replaces the
  return annotation in the spec.  Dicts and dataclass instances, nested
  and in lists, are reduced to the declared fields, defaults filled, and
  checked as a request body would be.  What is sent is that checked
  value: `__post_init__` can refuse it but does not change it.
- A result that does not fit — a missing required field, a wrong type, a
  broken constraint, or a `Response`, `str`, `bytes`, stream or `None` — is
  never sent: the route answers `500`.
- Registration raises `TypeError` for a full `(conn, receive, send)`
  handler, a WebSocket route, or a field type the check cannot cover
  (`datetime`, a bare `list`, a union of containers, an `init=False`
  field, …).

## Body deserialization

When a simplified handler's parameter is annotated with a
dataclass, the router reads the request body, parses it as JSON,
and constructs an instance for you.  No `read_body` /
`json.loads` boilerplate in the handler:

```python
@dataclass
class CreateTask:
    title: str
    completed: bool = False
    tags: list[str] = field(default_factory=list)

@app.route(methods=HTTPMethod.POST, path='/tasks')
async def create_task(body: CreateTask) -> Task:
    new = Task(id=next_id(), title=body.title, completed=body.completed)
    ...
    return new
```

The annotation drives detection — the parameter name does not
have to be `body`.  `async def create_task(item: CreateTask)`
works the same way.  A handler may have at most one body
parameter; the router rejects two-body signatures at
registration.

JSON values must already have the field's type: `"3"` and `true` are not
an `int`, and an `int` is accepted for a `float`.  The binder accepts what the
request schema describes, with two differences the schema cannot express:
`1.0` is an integer to JSON Schema but not an `int` here, and a dataclass that
can contain itself is described as `{}` at the point it recurs.  Nested dataclasses,
`list[T]`, `tuple[T, ...]`, `tuple[T, U]`, `dict[str, T]` and `T | None` are walked;
other annotations are passed through unchecked.

Constraints come from [annotated-types](https://github.com/annotated-types/annotated-types)
markers and are enforced on input and emitted in the schema:

```python
from typing import Annotated
from annotated_types import Gt, Interval, MaxLen, MinLen

@dataclass
class Restock:
    quantity: Annotated[int, Gt(0)]               # exclusiveMinimum: 0
    percent: Annotated[int, Interval(ge=0, le=100)]
    sku: Annotated[str, MinLen(1), MaxLen(16)]    # minLength / maxLength
```

`Gt`, `Ge`, `Lt`, `Le`, `MultipleOf`, `MinLen`, `MaxLen` and their grouped
forms (`Interval`, `Len`) are supported; any other annotated-types marker
raises `TypeError` (at registration for the body dataclass's own fields,
otherwise on first use) rather than going unenforced.

The request must say that it carries JSON: `application/json`, or a type that
ends in `+json`. Any other `Content-Type`, or none, is answered `415`, since a
page of another site can send those with the user's cookies without asking
first. `await conn.json()` reads a body whatever its type.

Malformed JSON, including JSON nested too deeply to decode, is answered
`400`.  JSON that does not fit the dataclass raises
[`ValidationError`][blackbull.ValidationError], answered `422` with each
failing field keyed by its dotted path:

```json
{"errors": {"lines.1.qty": "must be greater than 0", "titel": "unknown field"}}
```

Dataclass binding stops after 100 errors or when another error would
exceed the 64 KiB response budget (including space for the notice).
The default `422` response signals omitted errors with
`"errors": {"": "additional errors omitted"}`.

A dataclass that can contain itself, or contains one that can, accepts at most
`BB_JSON_MAX_NESTING` (default 128) levels of objects and arrays in the whole
body, free-form fields included; deeper input is answered `422` with
`{"errors": {"": "nested more than 128 levels"}}`.

Raise `ValidationError({"field": "message"})` from `__post_init__` for a
rule that a marker cannot express; any other exception there is a server
error.  `__post_init__` must not modify the nested dataclasses it receives:
while a union is tried, a nested dataclass may be built once and handed to
more than one branch.  The same dataclass can bind an HTML form
with [`await conn.form(Restock)`](requests-and-responses.md#form-data).

Handlers may also **return** a dataclass (or a list of
dataclasses).  The adapter serializes it via
`dataclasses.asdict` recursively, so the same model works on
both ends of the wire.

!!! note "No external model library required"
    This works with the standard library's `dataclasses`.
    Pydantic, attrs, msgspec, etc. are not directly supported —
    if you want one of those, parse the body yourself from a
    `body: bytes` parameter.

## What's not yet automated

- **Security schemes.**  Auth is application-defined, so no
  global `securitySchemes` are emitted.  Add them post-hoc by
  editing the spec returned by `generate_spec()` and serving
  the result yourself.
- **Tags / grouping.**  Operations are flat under their path;
  tag-based grouping in Swagger UI requires manual annotation
  today.
- **Status-code variants.**  Every operation emits one success status
  (`200` unless declared with `status=`), plus `400` and `422` when it
  takes a dataclass body and `422` when a query or path parameter carries
  a constraint.  A status chosen per request by returning a `Response` is
  not documented.

## Next

- [Routing — Typed routes](routing.md#typed-routes) — how path
  converters drive the OpenAPI path-parameter schemas.
- [Error handling](error-handling.md) — replacing the default
  error responses.
