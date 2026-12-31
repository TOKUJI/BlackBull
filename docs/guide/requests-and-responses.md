# Requests and responses

How to read what the client sent, build the response, stream a body
back, and detect when the client has gone away.

## The `Connection` object

The easiest way to read the request is the opt-in `Connection` context
object — BlackBull's single internal request representation (the ASGI
`scope` is a *derived* view of it).  Declare a parameter annotated
`Connection` (any name) — or a parameter named `request`/`conn` with no
annotation — and the router injects one, the same way it injects path
params and `body`:

```python
from blackbull import BlackBull, Connection

app = BlackBull()

@app.route(path='/users/{uid}', methods=[HTTPMethod.POST])
async def show(uid: int, conn: Connection):
    token = conn.headers.get(b'authorization')   # Headers view
    who   = conn.client                          # (host, port) or None
    lang  = conn.cookies.get('lang', 'en')       # dict[str, str]
    data  = await conn.json()                    # parsed once, cached
    return {'uid': uid, 'lang': lang, 'data': data}
```

Read-side surface:

| member | value |
|---|---|
| `conn.method` / `conn.path` / `conn.scheme` | `str` (`path` is **percent-decoded** — see below; a request BlackBull parsed carries `scheme` lowercase) |
| `conn.client` | `(host, port)` tuple, or `None` |
| `conn.path_params` | `dict[str, str]` of matched `{placeholder}` values |
| `conn.headers` | case-insensitive [`Headers`](#reading-request-headers) view |
| `conn.cookies` | `dict[str, str]`, parsed once (all protocols) |
| `await conn.body()` | complete body as `bytes`, buffered once and cached |
| `await conn.json()` | parsed JSON, or `None` on an empty, invalid or too deeply nested body |
| `await conn.text(encoding='utf-8')` | body decoded as text (`errors='replace'`) |
| `conn.as_scope()` | a freshly-derived ASGI scope dict (escape hatch) |

On an external ASGI host, `conn.root_path` is the mount prefix. Routing and
`conn.path` omit it once when it matches whole path segments. An already
stripped path stays unchanged. `conn.raw_path` and `conn.as_scope()['path']`
retain the host's encoded and decoded paths, respectively.

`body()` drains the receive channel at most once; `json()` and
`text()` share the same cache, and a handler that also declares
`body: bytes` (or a dataclass body parameter) receives the same
cached bytes — the body is never read twice.  Several tasks may call them
at once, and a call after one that was cancelled (for example by
`asyncio.wait_for`) returns the whole body.  A body that failed fails the same
way on every read.  Handlers that don't
declare a `Connection` pay nothing: injection is decided when the route
is registered, and the full `(conn, receive, send)` form is
unaffected.

!!! warning "`Request` is deprecated — use `Connection` (since v0.60.0)"
    `Connection` replaces the old `Request` context object.
    `blackbull.Request` is now a **deprecated alias** of `Connection`
    that warns on first use and will be removed
    ([BBD004](../reference/deprecations.md)).  Migrate by renaming the import and
    the annotation — the members are identical:

    ```python
    # before                          # after
    from blackbull import Request      from blackbull import Connection

    async def h(request: Request):     async def h(conn: Connection):
        ...                                ...
    ```

    One member changed name: the raw-scope escape hatch was
    `request.scope` (a stored dict) and is now `conn.as_scope()` (a
    freshly-derived dict) — the scope is no longer the primary
    representation, so it is generated on demand rather than held.

!!! note "`path` is percent-decoded once"
    `conn.path` (and the underlying `scope['path']`) is the
    **percent-decoded** path component with the query string removed —
    `/files/a%2Fb` arrives as `/files/a/b`, matching the ASGI spec and
    uvicorn.  The **un**decoded bytes are available as
    `conn.raw_path` (`bytes`, query excluded) for the rare consumer
    — reverse proxies, WAFs, cache-key / signature verification — that
    must reproduce the exact received byte sequence.  RFC 3986 `;`
    parameters are preserved in both (`/cart;sid=abc` stays intact).
    Leading slashes are preserved: `//group/review` is a path, not an
    authority. An HTTP/1 absolute target with an empty path, such as
    `http://example.com?q=ok`, supplies `/` and query `b'q=ok'`.
    Do not decode `conn.path` again: `/a%252Fb` arrives as `/a%2Fb`.

The sections below cover the same reads on the raw ASGI surface —
useful inside middleware (which always uses the full form) and for
streaming bodies chunk by chunk.

## Reading the request body

```python
from blackbull import read_body

@app.route(path='/echo', methods=[HTTPMethod.POST])
async def echo(conn, receive, send):
    raw: bytes = await read_body(receive)
    await send(Response(raw))
```

`read_body` reads all body chunks until `more_body=False` and
returns a single `bytes` object.  The stream is consumed — call
at most once per request (typically inside a middleware, not the
handler itself).  A call that is cancelled loses what it had read, which
`conn.body()` keeps.

For streaming uploads, iterate `conn.stream()`: it yields one chunk at a
time, where `read_body` buffers them all.  Reading `receive()` directly is
deprecated ([BBD011](../reference/deprecations.md)); after the body it waits,
and returns `http.disconnect` once the client has left or the response is
complete.

### The body has a ceiling, and it is not the handler's job

Two limits apply before your handler sees a byte, on HTTP/1.1 and
HTTP/2 alike:

* **`BB_MAX_BODY_SIZE`** (30 MiB) — the total the request may deliver.
  A declared `Content-Length` over the cap is answered **413 Content
  Too Large** without reading the body at all, so the handler is never
  entered; an undeclared or chunked body over it is refused mid-stream.
* **`BB_MIN_BODY_RATE`** (240 B/s, after a 5 s grace) — the slowest a
  peer may deliver.  Below it the request is abandoned, the same way
  `BB_BODY_TIMEOUT` abandons a silent one.

An upload endpoint that legitimately accepts more raises the cap
(`BB_MAX_BODY_SIZE=104857600`); `0` disables it and hands the 413
decision back to the application.  Both are documented in full under
[environment variables](../reference/env-vars.md).

A handler *can* still see a 413: when a chunked HTTP/1.1 body crosses
the cap mid-stream, reading the body raises `HTTPException(413)`, which the
dispatcher answers like any other status-carrying error — so an
`@app.on_error(413)` handler is honoured.  Do not read the body in that
handler: it raises again, and the default response goes out instead.

### Noticing that the client left

`conn.disconnected` is `True` once the client dropped mid-request.  It is
worth checking in a loop whose result nobody is waiting for any more:

```python
@app.route('/report')
async def report(conn):
    rows = []
    async for row in slow_query():
        if conn.disconnected:
            return            # nobody is listening; stop paying for this
        rows.append(row)
    return {'rows': rows}
```

The flag goes true when the *server* notices: a body read or a response
write that finds the client gone, or an HTTP/2 reset.  That is not the
instant the peer's FIN arrives, so on HTTP/1.1 a handler that neither reads
the body, writes nor returns a stream will not see it change.  To be told instead of polling,
use the [`request_disconnected` event](events.md).

### Tasks that outlive the request

In a task that is still running when the request ends, such as a detached
[observer](events.md), `body()` raises `ClientDisconnected` unless the request
had read the body, and so does `send`.  Read the body in the handler if the
task needs it.

### `read_json` and `read_text`

For the two most common body shapes, `read_json` and `read_text`
wrap `read_body` so the handler skips the parse/decode boilerplate:

```python
from http import HTTPStatus
from blackbull import read_json, read_text, JSONResponse

@app.route(path='/api/things', methods=[HTTPMethod.POST])
async def create_thing(conn, receive, send):
    data = await read_json(receive)        # dict | list | … | None
    if data is None:
        await send(JSONResponse({'error': 'invalid JSON'},
                                status=HTTPStatus.BAD_REQUEST))
        return
    await send(JSONResponse({'created': data}))

@app.route(path='/api/note', methods=[HTTPMethod.POST])
async def note(conn, receive, send):
    text = await read_text(receive)        # str (errors='replace')
    await send(Response(text))
```

`read_json` returns `None` when the body is empty, not valid JSON, or
not decodable — treat `None` as a client error.  `read_text` never
raises on malformed bytes (undecodable bytes become U+FFFD); pass
`encoding=` for non-UTF-8 payloads.  Both consume the stream, so call
at most once per request, exactly like `read_body`.

### Recommended JSON-body middleware

```python
import json
from http import HTTPStatus
from blackbull import read_body, JSONResponse

async def json_body_mw(conn, receive, send, call_next):
    raw = await read_body(receive)
    try:
        conn.state['json'] = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        await send(JSONResponse({'error': 'Invalid JSON'},
                                status=HTTPStatus.BAD_REQUEST))
        return
    await call_next(conn, receive, send)
```

The handler then reads `conn.state['json']` without touching `receive`.

## Reading request headers

`conn.headers` is a `Headers` object — case-insensitive, ordered,
multi-valued.

```python
# First value for a header; returns b'' when absent
ct   = conn.headers.get(b'content-type')
auth = conn.headers.get(b'authorization', b'')

# All (name, value) pairs for a header (multi-value support)
pairs = conn.headers.getlist(b'accept')      # list[tuple[bytes, bytes]]

# ASGI-compliant iteration
for name, value in conn.headers:
    ...

# Membership test
if b'content-length' in conn.headers:
    ...
```

Header names are stored lowercase.

### `get` vs `getlist`

Use `.get(name)` for headers that appear at most once
(`content-type`, `authorization`, `host`).  Use `.getlist(name)`
for headers that may repeat:

| Header | Why it can repeat |
|---|---|
| `accept`, `accept-encoding` | Clients may send multiple preference lines |
| `set-cookie` | Servers send one `Set-Cookie` field per cookie |
| `cookie` (HTTP/2) | RFC 9113 §8.2.3 (RFC 7540 §8.1.2.5) requires one field per cookie pair |

`.getlist` returns `list[tuple[bytes, bytes]]` — the full
`(name, value)` pairs in insertion order, or `[]` if the header
is absent.

For comma-list fields such as `accept-encoding`, `.get_combined(name)` returns
all values joined with `b', '`, or `None` when absent. Use `.getlist` for
`set-cookie` and `cookie`, which cannot be combined this way.

!!! note "Why `cookie` needs `getlist` on HTTP/2"
    HTTP/1.1 combines all cookies into a single
    `Cookie: a=1; b=2` field.  HTTP/2 sends each cookie as a
    separate header field to enable HPACK compression of
    individual values.  Calling `.get(b'cookie')` on an HTTP/2
    scope silently discards all but the first cookie.
    `parse_cookies` (below) handles this correctly for all
    protocols.

## Reading cookies

```python
from blackbull import parse_cookies

cookies: dict[str, str] = parse_cookies(scope)
session = cookies.get('session', '')
```

`parse_cookies(scope)` returns a `dict[str, str]` of cookie name
→ value from the current request.  The result is identical
across HTTP/1.1, HTTP/2, and WebSocket scopes — you don't need
to know how the client delivered the cookies.

## Query parameters

Declare them as handler parameters (since v0.56.0).  Any simplified-handler
parameter that is not a path param, `body`, `conn`, `Connection`, a dataclass
body, or [`Depends`](dependency-injection.md) resolves from the query
string, coerced to its annotation:

```python
@app.route(path='/search')
async def search(q: str, page: int = 1, exact: bool = False):
    ...   # /search?q=bull&page=2 → q='bull', page=2, exact=False
```

- **Types**: `str` (default for unannotated params), `int` (ASCII digits
  with an optional `-`, as the `{id:int}` path converter matches), `float`
  (a finite JSON number), and `bool` (`1/true/yes/on` and `0/false/no/off`,
  case-insensitive).  Path parameters and form fields read them the same way.
  `T | None` of a supported scalar also works, and `list[T]` reads a repeated
  key.  Anything else — other containers, models — is a registration-time
  `TypeError`; drop to `Connection` or the raw scope for those.
- **Required vs optional**: a parameter with a default is optional; without
  one, a request missing the key is answered with **400**.  A value that
  fails coercion (`?page=abc` for `page: int`) is also a 400 — client
  errors never surface as 500s.
- **Constraints**: `page: Annotated[int, Gt(0)] = 1` takes the same
  [annotated-types markers](openapi.md#body-deserialization) as a dataclass
  field; a violation is answered `422 {"errors": {"page": "must be greater than 0"}}`.
  Invalid marker/type pairs and nonpositive `MultipleOf` steps raise `TypeError` at registration.
- **Repeated keys** (`?tag=a&tag=b`): a scalar takes the last occurrence;
  `tag: list[str]` takes every one, in order.  A list default is copied per
  request.  Constraints go on the list (`MinLen`), not on its items.
- **Wire name**: `ids: Annotated[list[int], Query('id')]` reads `?id=1&id=2`.
- **Precedence**: a parameter that matches a `{placeholder}` in the path is
  always a path param — the path value shadows any same-named query key
  (declaring a default on a path param draws a registration-time warning,
  since that usually means a query param was intended).
- **OpenAPI**: query params appear in the generated spec (`in: query`,
  schema from the annotation, `required` from default-presence) — see
  [OpenAPI](openapi.md).

Coercion and required-ness are resolved when the route is registered, not
per request — handlers that declare no query params keep the exact adapted
form they had before.

### Parsed query params: `conn.query` / `conn.query_list`

When the declared form cannot express the request — repeated keys, keys not
known at registration time — `Connection` parses the query string for you,
lazily and once:

```python
q = conn.query          # dict[str, str]; last value wins on ?tag=a&tag=b
ql = conn.query_list    # dict[str, list[str]]; keeps every value
```

- **`conn.query`** folds repeated keys to the **last** value:
  `/search?q=bull&tag=a&tag=b` → `{'q': 'bull', 'tag': 'b'}`.  Values are
  decoded, blank values are kept, and the result is cached on first access.
- **`conn.query_list`** keeps **every** value:
  `/search?tag=a&tag=b` → `{'tag': ['a', 'b']}`.  It is the escape hatch for
  list-valued keys.
- Both are lazy — a handler that never reads a query param allocates nothing —
  and both are parsed **once** and cached, so re-reading them never re-parses
  the raw `conn.query_string`.

Neither coerces types.  That is the declared form's job (`q: int = 1`),
which also answers a malformed value with **400** rather than a silent
fallback — so the division is: **declared parameters are for typed scalars;
`conn.query` is the honest exit for what the declared form cannot express**.
If you want a typed scalar, declare it; don't plumb `conn.query` for one.

For full control — unusual (non-UTF-8) encodings, or order-preserving pairs —
`conn.query_string` (raw bytes) is still there; parse it with
`urllib.parse.parse_qsl`.

## Form data

HTML forms with `enctype="application/x-www-form-urlencoded"` (the
default) send key=value pairs in the body.  `conn.form()` parses and caches
them:

```python
form = await conn.form()   # dict[str, str]; last value wins on repeats
name = form.get('name', '')
```

- Reads the body through `conn.body()`, so a later `conn.json()` /
  `conn.text()` call reuses the cached bytes.
- On a non-form `Content-Type` (or no body) it returns `{}` rather than
  raising, and does not consume the body.
- Like `conn.query`, it is parsed **once** and cached.

Pass a dataclass to get typed fields under the same rules as a
[JSON body](openapi.md#body-deserialization):

```python
try:
    order = await conn.form(Restock)
except ValidationError as exc:
    return render("restock.html", values=exc.values, errors=exc.errors)
```

Values are parsed like [query parameters](#query-parameters), an absent
`bool` field (an unchecked checkbox) is `False` whatever its default, an empty optional field is `None`,
and unknown fields such as a CSRF token are ignored.  Fields must be `str`, `int`, `float`,
`bool` or optional forms of them.  An uncaught `ValidationError` is answered
`422` with `{"errors": {...}}`.

`conn.form()` reads urlencoded bodies only, of at most `BB_FORM_MAX_FIELDS`
fields (1000); more are answered `413`. See [file uploads](#file-uploads) for multipart.

## Headers, cookies and forms as parameters

Name the source in `Annotated` and the router binds it like a query
parameter:

```python
from typing import Annotated
from blackbull import Cookie, Form, Header

@app.route(methods=['POST'], path='/login')
async def login(form: Annotated[Login, Form()],
                tenant: Annotated[str, Header('X-Tenant')],
                session: Annotated[str | None, Cookie()] = None):
    ...
```

- **`Header(name)`** matches case-insensitively; without a name it is the
  parameter name with `_` read as `-` (`trace_id` → `trace-id`).  A scalar
  takes the first field, like `headers.get()`. Lists preserve field order
  and split on commas outside quoted strings; a quoted string left open runs to
  the end of the field.
- **`Cookie(name)`** reads one cookie; the last of a repeated name wins.
- Types, required-ness, `400` for a missing or uncoercible value and `422`
  for a constraint are as for [query parameters](#query-parameters).
  When wire names collide, constraint errors include the source
  (e.g. `header.key` and `query.key`). WebSocket handlers also accept these sources.
- **`Form()`** binds the body as `await conn.form(Model)` does, or as a
  [multipart upload](#file-uploads) when the model has `UploadFile` fields.
  Another `Content-Type` is answered `415` before the body is read.  It is
  HTTP only, and a handler has at most one of `body`, a dataclass body or a form.
- OpenAPI lists each as `in: header` / `in: cookie`, and the form as an
  `application/x-www-form-urlencoded` or `multipart/form-data` request body.

### File uploads

Install `pip install 'blackbull[multipart]'` before registering upload routes.
Use the multipart field name as the parameter name. For repeated files use
`list[UploadFile]`. Use a `Form()` dataclass to mix files and text.

```python
from dataclasses import dataclass, field
from typing import Annotated
from blackbull import Form, UploadFile

@app.route(methods=['POST'], path='/upload')
async def upload(file: UploadFile):
    return {'size': file.size}

@dataclass
class Report:
    note: str
    attachment: UploadFile
    extras: list[UploadFile] = field(default_factory=list)
    cover: UploadFile | None = None

@app.route(methods=['POST'], path='/reports')
async def create(form: Annotated[Report, Form(max_file_size=10 << 20)]):
    async for chunk in form.attachment.chunks():
        await storage.write(chunk)
```

- `UploadFile` has `filename` (`None` when the part names none),
  `content_type` (`text/plain` when the part sends none), `size` and `file`,
  a binary file object at its start.  Past 1 MiB a file is kept on disk.
  `filename` is whatever the client sent: never use it as a path.
- Use `await file.read(size)`, `await file.seek(0)` or `async for chunk in file.chunks()`
  for nonblocking disk access. `file.file` is synchronous. To release a file
  early, use `await file.close()`.
- **Every file is closed once the handler's response is sent, or as soon as
  binding or the handler fails**, so an error handler such as
  `on_error(422)` sees it closed (`filename`, `content_type` and `size` stay
  readable).  Copy what must outlive the request before then.
- Text fields bind as in an urlencoded form, the last of a repeated name
  winning. A filename on a text field gives `422`. File fields accept parts
  without a filename. A list collects every part of its name, and a file input
  left empty counts as absent.  Parts the model does not declare are skipped
  unstored.
- `Form(max_parts=1000, max_field_size=1 MiB, max_file_size=None)` bounds the
  parts, each text field and each file; past one the request is answered `413`.
  For a single upload use `file: Annotated[UploadFile, Form(max_file_size=10 << 20)]`.
  `BB_MAX_BODY_SIZE` caps the whole body.  A malformed body, or
  one cut off before its closing boundary, is answered `400`.

## Responses

!!! note "Native send path"
    On BlackBull's own HTTP server (HTTP/1.1 and HTTP/2), `send` accepts
    **`Response` / `JSONResponse` objects, `(bytes, status, headers)`,
    `NativeResponse`, and ASGI `http.response.*` dicts** — the full-form
    ASGI dict forms are a compatibility contract held until **2027-07-29**,
    converted to the native message at the handler boundary.  A complete
    `Response` becomes one `NativeResponse` object (one `send`); streaming
    is a header object then body-chunk objects.  Under an external ASGI host
    (`BlackBull(asgi=True)` + `to_asgi()`) the same handler code runs with
    plain ASGI dicts on the wire.  The `http.response.start` `trailers`
    flag is preserved losslessly via `NativeResponse.expects_trailers`, and
    `http.response.trailers` `more_trailers` is preserved via
    `NativeResponse.more_trailers`.

    Framing is owned by the server.  An application-supplied
    `Transfer-Encoding` is ignored, and a single-body HTTP/1.1 response gets
    one `Content-Length`.  A supplied length must hold on HTTP/1.1 and HTTP/2
    alike.  A mismatch found before the head is sent raises from that `send`
    with nothing written, so the application can still answer (for example
    with 500); found later, HTTP/1.1 closes the connection and HTTP/2 resets
    the stream.  Repeated or comma-joined lengths are accepted only when every
    numeric value is equal, then emitted as one canonical field.

    Response header names are sent lowercase on both transports, whatever
    case the application wrote: names are case-insensitive (RFC 9110 §5.1),
    and HTTP/2 requires lowercase (RFC 9113 §8.2.2).  HTTP/2 drops
    `Connection`, `Keep-Alive`, `Proxy-Connection`, `TE`,
    `Transfer-Encoding` and `Upgrade` from responses and trailers, which
    that section forbids; HTTP/1.1 sends them except `Transfer-Encoding`.

    Sending a Response through the normalizers uses to_native(), bypassing
    a subclass's __call__ override. Override to_native() to customize that
    serialization. Calling the response directly invokes __call__; test the
    entry point your application actually uses.

### `Response`

```python
from blackbull import Response
from http import HTTPStatus

await send(Response(b'<h1>Hello</h1>'))
await send(Response('Hello', status=HTTPStatus.OK))           # str also accepted
await send(Response(b'Not found', status=HTTPStatus.NOT_FOUND))

# Redirect
await send(Response(b'', status=HTTPStatus.FOUND,
                    headers=[(b'location', b'/')]))
```

Default `content_type` is `'text/html; charset=utf-8'`.  Override
via the `content_type` parameter:

```python
Response(b'plain text', content_type='text/plain; charset=utf-8')
```

### `JSONResponse`

```python
from blackbull import JSONResponse

await send(JSONResponse({'ok': True}))
await send(JSONResponse({'error': 'Bad request'}, status=HTTPStatus.BAD_REQUEST))
await send(JSONResponse({'id': 1, 'title': 'Buy milk'}, status=HTTPStatus.CREATED))
```

`Content-Type` is set to `application/json` automatically.

### `RedirectResponse`

```python
from blackbull import RedirectResponse

await send(RedirectResponse('/new-url'))                                    # 302 Found
await send(RedirectResponse('/permanent', status=HTTPStatus.MOVED_PERMANENTLY))  # 301
return RedirectResponse('/login', status=HTTPStatus.SEE_OTHER)             # 303
```

Sets the `Location` header from the URL and an empty body. The default
status is `302 Found` — the safer general-purpose default, since it does
not ask the client to preserve the original request method. The URL must be
ASCII (RFC 9110 §10.2.2 — `Location` is a URI-reference); percent-encode
non-ASCII URLs before passing them in. Extra `headers=` are merged in.

### Custom response headers

Both `Response` and `JSONResponse` accept `headers=[(bytes, bytes), ...]`:

```python
await send(JSONResponse({'ok': True}, headers=[
    (b'x-request-id', b'abc123'),
    (b'cache-control', b'no-store'),
]))
```

Use a two-item tuple or list for each header or trailer, including in ASGI
events. Other pair shapes raise `TypeError`. The server snapshots mutable
pairs and checks fields again when they return from ASGI middleware.

Each field name must be a non-empty RFC 9110 `token`; it is sent lowercase.
Values may contain HTAB, spaces, visible ASCII, and `obs-text` bytes, but not
NUL, CR, LF, other C0 controls, or DEL. Each field is checked once, when it
enters a `NativeResponse`: a `Response` helper builds one when sent (its
own content-type is checked once per value and reused), a
`NativeResponse` checks when constructed, when its `header` or `trailers` is
assigned and when a field is appended to either, and an ASGI
`http.response.start` / `http.response.trailers` dict is checked when
converted. Leading and trailing SP/HTAB are not part of a value (RFC 9110
§5.5), so they are removed there and both transports send the same value.
Any other invalid octet raises `ValueError`; it is never stripped or
rewritten, and never reaches the wire or the HTTP/2 HPACK table. If the response has already begun,
HTTP/1.1 closes rather than reusing a connection with an incomplete field
section.

String names and values are encoded as ASCII. Pass bytes explicitly when an
RFC-defined field needs `obs-text`. Empty values and repeated fields such as
`Set-Cookie` remain valid.

`Content-Type` in `headers` overrides the response helper's default or
`content_type`/`media_type` argument. Multiple explicit `Content-Type` fields
raise `ValueError`.

### `Set-Cookie` helper

```python
from blackbull import cookie_header

hdr = cookie_header('session', token, http_only=True)
# → (b'set-cookie', b'session=TOKEN; Path=/; HttpOnly; SameSite=Lax')

await send(JSONResponse({'ok': True}, headers=[hdr]))
```

Signature: `cookie_header(name, value, path='/', http_only=True)`.  It raises
`ValueError` for a name that is not a token, a value outside RFC 6265
cookie-octets (so no `;`, `,`, `"`, `\`, whitespace or non-ASCII), or a
path containing `;` or a control character.  Encode untrusted data, for
example with `urllib.parse.quote`, before passing it as a value.



## HTTP trailers

HTTP/1.1 chunked responses can carry trailing headers after the
body.  Send them as a `NativeResponse` with `trailers` after the last body:

```python
from blackbull.native import NativeResponse

@app.route(path='/chunked')
async def chunked(conn, receive, send):
    await send(NativeResponse(status=200, header=[
        (b'content-type', b'text/plain'),
        (b'trailer', b'x-checksum'),
    ], expects_trailers=True))
    await send(NativeResponse(body=b'chunk data here'))
    await send(NativeResponse(trailers=[(b'x-checksum', b'abc123')]))
```

`expects_trailers=True` transfers response-completion ownership from the last
body to the last trailer section.  BlackBull selects HTTP/1.1 chunked framing,
ignores a supplied `Content-Length`, and writes the zero chunk only when the
trailer section begins; HTTP/2 keeps the length, and the content must match
it.  A trailer section with no body event before it ends an empty body behind
the head.  To split a trailer section across sends, set
`more_trailers=True` on every one except the last.  HTTP/2 collects those
parts into one trailing HEADERS block carrying `END_STREAM`.

HEAD responses never carry content or a trailer section.  The response is
complete after its header section even if the application declared trailers;
later trailer events are ignored so they cannot become bytes in the next
keep-alive response.  A valid `Content-Length` is kept as metadata, as for
`304`, whatever the body events carry.

Informational responses and status `204` carry neither content nor a length
field.  A `205` carries no content; HTTP/1.1 emits it with
`Content-Length: 0` so its boundary remains explicit on a persistent
connection, and HTTP/2 states no length.  A `304` also
carries no content; an explicit, valid `Content-Length` is retained as
selected-representation metadata, but one is not generated from an attempted
response body.  Application body events for these statuses are discarded.

For HEAD, 204, 205 and 304, `StreamingResponse` and `EventSourceResponse`
close the source generator without requesting a chunk. An unstarted generator
never enters its `try` or `finally` block.

A request's trailer section is read and discarded; it never reaches the
application.  Its field lines follow the header section's grammar, and it may
not carry a field RFC 9110 §6.5.1 prohibits (framing, routing,
authentication, content handling).  A violation answers 400 on HTTP/1.1 and
resets the stream (`PROTOCOL_ERROR`) on HTTP/2.

## WebSocket frames

For WebSocket routes (`scheme=Scheme.websocket`), the `WebSocket` object
picks the frame type:

```python
await ws.send_text('hello')            # text frame
await ws.send_bytes(b'\x00\x01')       # binary frame
await ws.send_json({'type': 'msg'})    # JSON-serialised text frame
```

`WebSocketResponse`, which built the equivalent event dict, is deprecated
([BBD013](../reference/deprecations.md)).  See [WebSockets](websockets.md)
for the full WebSocket surface.

## Streaming responses

Use `StreamingResponse` to push an async generator to the client
without buffering the whole body in memory.  The class calls
`send` directly, so it works as a nested ASGI app:

```python
import asyncio
from blackbull import BlackBull, StreamingResponse

app = BlackBull()

async def countdown():
    for i in range(5, 0, -1):
        yield f'{i}\n'.encode()
        await asyncio.sleep(1)
    yield b'done\n'

@app.route(path='/stream')
async def handler(conn, receive, send):
    await StreamingResponse(countdown())(conn, receive, send)
```

`StreamingResponse.__init__` accepts:

| parameter | default | description |
|---|---|---|
| `content` | — | `AsyncIterator` of `bytes` or `str` chunks |
| `status` | `200` | HTTP status code |
| `headers` | `[]` | extra header tuples `(bytes, bytes)` |
| `media_type` | `'text/plain'` | `Content-Type` value (injected if absent from `headers`) |

`str` chunks are encoded to UTF-8 automatically.

### How HTTP/1.1 delivers streaming responses

When `more_body=True` appears on the first `http.response.body` event without
a declared length, the HTTP/1.1 sender adds `Transfer-Encoding: chunked` and
formats each body event as a hex-length chunk:

```
5\r\n
hello\r\n
5\r\n
world\r\n
0\r\n
\r\n
```

The terminal `0\r\n\r\n` is written automatically when
`more_body=False` arrives.  When the head set `expects_trailers=True`, the
final body remains unterminated and the last trailer section writes `0\r\n`,
the trailer fields, and the final blank line.

A stream with a valid `Content-Length` keeps that single field and sends raw
body bytes rather than chunk syntax.  BlackBull checks the accumulated body
size: crossing the declared boundary or ending short raises an error and the
connection is not reused.  Returning from an application after a non-terminal
body event likewise leaves the response incomplete and closes that
keep-alive connection.

HTTP/2 uses explicitly sized DATA frames instead of chunk syntax.  Without
trailers, `END_STREAM` maps to `more_body=False`; with declared trailers it
belongs to the trailing HEADERS block.  A stated `Content-Length` is held the
same way as on HTTP/1.1, and a break after HEADERS resets only that stream.

### Writing streaming-safe middleware

Forward streaming heads and chunks as they arrive. A terminal chunk can be
the end of an earlier stream, so more_body=False alone does not prove the
body is a complete response. If changing payload length, update or remove
Content-Length before sending the head. See [Middleware](middleware.md) for
native and ASGI send shapes.

## Detecting client disconnection

Once a write finds the client gone, the next `send` raises
`ClientDisconnected`.  A `StreamingResponse` or `EventSourceResponse` also
ends [while it waits](streaming.md#caveats), so its generator's `finally` runs:

```python
from blackbull import EventSourceResponse

@app.route(path='/events')
async def sse(conn):
    async def pings():
        try:
            while True:
                yield 'ping'
                await asyncio.sleep(1)
        finally:
            release_subscription()
    return EventSourceResponse(pings())
```

Work that does not send can poll `conn.disconnected`, which turns true once
the server notices the peer has left.

Passing `Response(b'')` to `send` ends the connection immediately
with `Content-Length: 0` and cannot be followed by additional
chunks.

## Next

- [Routing](routing.md) — `@app.route`, path parameters, route groups.
- [Middleware](middleware.md) — wrapping handlers with cross-cutting concerns.
- [Static files](static-files.md) — serving file-system content
  under a URL prefix.
