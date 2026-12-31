# Events

BlackBull exposes an event-driven hook API alongside the ASGI
request lifecycle.  Application code registers handlers with one
of two decorators and the framework dispatches events at well-
defined points in the application's lifetime.

A foreign ASGI app served through `ASGIApp` gets the same request
events; register on the adapter (`adapter = ASGIApp(app)`, then
`@adapter.on(...)`) and serve `adapter`.  An interceptor that raises
answers `500` without calling the app.

## Three hook kinds

| Property | `@app.intercept(name)` | `@app.on(name, blocking=True)` | `@app.on(name)` |
| --- | --- | --- | --- |
| Execution | Awaited inline | Awaited inline | Fire-and-forget task |
| Order | Registration order, serial | Registration order, serial | Independent, no order |
| Exceptions | Propagate to the emitter | Isolated, logged | Isolated, logged |
| Can short-circuit / modify flow | Yes | No | No |
| Blocks the emitter? | Yes | Yes | No |
| Typical use | Auth, validation, rewriting | Resource cleanup (`scope_completed`) | Logging, metrics, tracing |

Use interceptors for authorization or validation: an observer cannot reject
a request. Use detached observers for telemetry; use blocking observers for
cleanup that must be awaited. Cancellation can interrupt awaited hooks.

## `@app.intercept` — synchronous interception

Register an interceptor for a named event:

```python
from blackbull import BlackBull, Event

app = BlackBull()

@app.intercept('app_startup')
async def warm_cache(event: Event):
    await cache.preload()
```

Interceptors are awaited in registration order.  An exception
raised by an interceptor:

- aborts the remaining interceptors for that event, and
- propagates to the code that called `emit`.

A request that `request_received` or `before_handler` refuses this way is
answered by the [error handlers](error-handling.md), as if the handler had
raised.  An exception of an `error` interceptor is only logged.

For lifespan events, an interceptor exception surfaces to whatever
runs the lifespan — BlackBull's server or an external ASGI host —
typically aborting startup.

## `@app.on` — fire-and-forget observation

Register an observer for a named event:

```python
@app.on('app_shutdown')
async def flush_metrics(event: Event):
    await metrics_client.flush()
```

Observers are scheduled with `asyncio.create_task` when the event
is emitted and run independently of the emitter.  They cannot
block the emitter, and their exceptions are caught, logged on the
`blackbull` logger at `ERROR`, and discarded — they cannot surface
to the emitter or to other observers.

Use observers for telemetry, audit logging, cache warming, and
other side-effects that the request path should not depend on.
One that needs the request body must not be the first to read it: the
[request may be over](requests-and-responses.md#tasks-that-outlive-the-request)
by then.

### `blocking=True` — awaited observation

Pass `blocking=True` to await the observer in registration order
*before* the emit returns, while keeping the isolation of `on`
(exceptions logged, never propagated):

```python
@app.on('scope_completed', blocking=True)
async def close_session(event: Event):
    session = event.detail['conn'].state.get('db_session')
    if session is not None:
        await session.close()
```

Use this mode for cleanup before the event returns. Cancellation can still
interrupt cleanup; an ordinary handler exception is logged and does not
abort later observers or the emitter.
Blocking observers run after any interceptors and before any detached
observers for the same event.

## Testing your hooks

Two of the three kinds need no tool.  `@app.intercept` and
`@app.on(..., blocking=True)` are awaited before the request returns, so by
the time a test has a response their effects are already visible — assert
the side-effect directly, and assert a short-circuit by the handler not
having run.

`@app.on(name)` is detached on purpose, so asserting its side-effect right
after a request is a **race**: the observer task may not have run yet.
`await app.drain_events()` waits for every outstanding detached observer
instead:

```python
seen = []

@app.on('request_completed')
async def record(event):
    seen.append(event.detail['path'])

async def test_the_observer_ran():
    await native.get(app, '/')
    assert await app.drain_events(timeout=5.0)     # not a sleep
    assert seen == ['/']
```

It returns `False` if the timeout expired with work still outstanding, and
**cancels nothing** — call it again with a longer budget.  Cancelling would
destroy the very side-effect the test is trying to observe.

It drains to *quiescence*, not to a snapshot: an observer may emit, and
whatever that spawns is waited for too.

Use it in tests.  In production the dispatcher drains detached observers at
shutdown on its own.

## The `Event` object

Both decorators register handlers with the signature
`async def handler(event: Event)`.  `Event` is a frozen dataclass:

```python
from dataclasses import dataclass, field

@dataclass(frozen=True)
class Event:
    name: str
    detail: dict = field(default_factory=dict)
```

`name` identifies which event fired; `detail` carries event-specific
data.  The catalogue of events and their `detail` shape is below.

## Lifespan sugar

For lifespan events where the handler doesn't need the `Event`
object, two zero-argument sugar decorators are provided:

```python
@app.on_startup
async def init_db():
    await db.connect()

@app.on_shutdown
async def close_db():
    await db.disconnect()
```

These are equivalent to:

```python
@app.intercept('app_startup')
async def _wrapped_init_db(event: Event):
    await init_db()
```

Use the sugar form when your handler does not need the event
itself; reach for `@app.intercept('app_startup')` directly when
you want the consistency of writing every hook as
`(event: Event) -> None`.

## Event reference

Every request- and connection-scoped event carries `detail['conn']`:
the same native
[`Connection`](requests-and-responses.md) the handler receives, not a
copy and not an ASGI scope dict.  Read it with attributes —
`conn.method`, `conn.path`, `conn.headers.get(b'accept')`,
`conn.state` — and use `conn.state` when a listener needs to pass
something to the handler.  The other `detail` keys are conveniences
lifted off that same object (plus wire fields the `Connection` does
not carry, such as `status` and `duration_ms`).

| Event | Fires when | `detail` keys | Notes |
| --- | --- | --- | --- |
| `app_startup` | Server has bound its socket and is about to accept connections | *(empty)* | Sugar: `@app.on_startup` |
| `app_shutdown` | Server has received a stop signal and is about to exit | *(empty)* | Sugar: `@app.on_shutdown` |
| `request_received` | HTTP request entered the app, before routing | `conn`, `client_ip`, `method`, `path`, `http_version`, `headers` | `@app.on` and `@app.intercept`; raise to abort |
| `before_handler` | Route matched, before handler dispatch (not for 404/405) | `conn`, `client_ip`, `method`, `path`, `handler` | `@app.on` and `@app.intercept`; raise to abort |
| `after_handler` | Handler returned or raised | `conn`, `client_ip`, `method`, `path`, `handler`, `exception` | Observation only; `exception` is `None` on success, else what the handler raised, cancellation included |
| `request_completed` | HTTP request finished — response fully sent (or failed before that) | `conn`, `client_ip`, `method`, `path`, `http_version`, `status`, `response_bytes`, `duration_ms` | Observation only; not fired if client disconnected or for WebSocket |
| `scope_completed` | Any ASGI scope finished — HTTP request, WebSocket connection, or gRPC call | `conn`, `type`, `client_ip`, `path`, `exception` | Guaranteed once per scope, every protocol, on success or error; the cleanup hook. Pair with `@app.on(..., blocking=True)` |
| `request_disconnected` | HTTP client closed connection before response complete | `conn`, `client_ip`, `method`, `path`, `http_version` | Observation only; mutually exclusive with `request_completed` |
| `error` | The application failed; see [below](#error-the-application-failed) | `conn`, `exception` | Observation only |
| `websocket_message` | WebSocket message fully received and reassembled, before the handler reads it | `conn`, `text`, `bytes` | Observation only |
| `websocket_connected` | `websocket.accept` sent | `conn`, `connection_id`, `path`, `client_ip`, `subprotocol` | Observation only |
| `websocket_disconnected` | WebSocket connection closed | `conn`, `connection_id`, `client_ip`, `path`, `code`, `reason` | Observation only |

Request flow:

```
request_received → routing → before_handler → handler → after_handler → request_completed → scope_completed
                                                            ↑                                      ↑
                                                         (or) request_disconnected ───────────────┘
```

`scope_completed` is the terminal event on *every* path — it always
fires last, exactly once.  A gRPC call is an HTTP request and fires the
events above too, with `handler` `serve_grpc`; a WebSocket connection
fires only its own events and `scope_completed`.

### `request_received` — earliest gate

Fires when the request enters the application, before routing or
handler dispatch.  Fires for both HTTP/1.1 and HTTP/2 (once per
stream), and — like every request-lifecycle event — fires exactly
once per request whether BlackBull serves the request itself or
runs as an ASGI app under an external server (uvicorn, hypercorn,
`TestClient`).  WebSocket connections never fire this event.

```python
@app.intercept('request_received')
async def require_api_key(event):
    headers = event.detail['conn'].headers
    if headers.get(b'x-api-key') != b'secret':
        raise HTTPException(401, 'missing or invalid API key')

@app.on('request_received')
async def record_hit(event):
    metrics.increment('http.requests', tags={'path': event.detail['path']})
```

Use `@app.intercept('request_received')` for early gates (auth,
rate limiting); use `@app.on('request_received')` for passive
observation.

### `request_completed` — access-log-shaped

Fires once per HTTP request after the response has been sent (or
after the request has otherwise concluded — for example, after a
404 or after an unhandled exception in the handler).  The wire
fields (`status`, `response_bytes`, `duration_ms`) are taken from
the same record that feeds the `blackbull.access` log; under an
external ASGI server (uvicorn, `TestClient`) that record does not
exist and those keys carry placeholders (`'-'` / `0` / `0.0`).

| Key | Type | Description |
| --- | --- | --- |
| `conn` | `Connection` | The request itself — `conn.method`, `conn.path`, `conn.headers`, `conn.state` |
| `client_ip` | `str` | Remote address (`'-'` when unavailable) |
| `method` | `str` | HTTP method |
| `path` | `str` | Request path |
| `http_version` | `str` | Protocol version (e.g. `'1.1'`, `'2'`) |
| `status` | `int` \| `str` | Response status code, or `'-'` if not sent |
| `response_bytes` | `int` | Total body bytes written to the wire |
| `duration_ms` | `float` | Wall-clock duration from first byte received to response complete |

```python
@app.on('request_completed')
async def log_request(event: Event):
    d = event.detail
    print(f"{d['method']} {d['path']} → {d['status']} ({d['duration_ms']:.1f}ms)")
```

**Observation only.**  The response has already been sent by the
time this fires; nothing an interceptor does can change what the
client received.

### `scope_completed` — the guaranteed terminal event

Fires **exactly once for every ASGI scope** — every HTTP request,
every WebSocket connection, and every gRPC call — when the
application has finished handling it, whether it completed normally,
returned an error, or was a 404. It is emitted from `BlackBull`'s
entry point (the one place every scope passes through), so it fires
under BlackBull's own server *and* under external ASGI servers
(uvicorn, `httpx.ASGITransport`).

This is the distinction from `request_completed`: that event is
HTTP-only telemetry whose wire data (status and byte counts) is
meaningful under BlackBull's own server.  `scope_completed` is
*application-level* — cross-protocol, fires for WebSocket scopes
too, and is meant for **resource cleanup**.

| Key | Type | Description |
| --- | --- | --- |
| `conn` | `Connection` | The request / connection itself |
| `type` | `str` | Scope type: `'http'` (also gRPC) or `'websocket'` |
| `client_ip` | `str` | Remote address (`'-'` when unavailable) |
| `path` | `str` | Request / connection path |
| `exception` | `BaseException` \| `None` | The error that occurred while handling the scope (whether it propagated or was turned into a 500), or `None` |

Pair it with `blocking=True` — blocking observers delay dispatch,
but cancellation can interrupt cleanup:

```python
@app.on('scope_completed', blocking=True)
async def cleanup(event: Event):
    conn = event.detail['conn']
    tmp = conn.state.get('tempfile')
    if tmp is not None:
        os.unlink(tmp)
    if event.detail['exception'] is not None:
        metrics.increment('requests.failed')
```

Use plain `@app.on('scope_completed')` (detached) only for
observation that need not finish before the scope ends; use
`blocking=True` for anything that releases a resource the scope
owns.

### `request_disconnected` — client gave up

Fires when an HTTP client leaves before the response has been fully
sent, on HTTP/1.1 and HTTP/2.  It fires at the end of the request in
place of `request_completed`: the two are **mutually exclusive**.

The client has left when a body read finds the connection closed,
however the handler reads it; when a response write or an open stream finds
it gone; or, on HTTP/2, when it resets the stream or drops the connection.  A request
the server abandons itself (a body or write timeout, the minimum body rate,
its own GOAWAY) is not a disconnect, and neither is a stream still answered
after the client's GOAWAY.  Under an external ASGI host, the host's
`http.disconnect` before the body ends is the client leaving.

`conn.disconnected` reads the same state while the handler runs.  An
HTTP/2 reset cancels the handler, and the flag is already set when its
cleanup runs.

WebSocket connections never fire `request_disconnected` — use
`websocket_disconnected` instead.

### `websocket_message` — observation only

Fires once per fully reassembled WebSocket message, inside the
server read loop, *before* the message is delivered to the
application's `receive()` call.  Observers see every message the
server accepted — including ones the handler never reads.

```python
@app.on('websocket_message')
async def log_message(event: Event):
    if event.detail['text'] is not None:
        print(f"[ws] text on {event.detail['conn'].path}: "
              f"{event.detail['text']!r}")
    else:
        print(f"[ws] binary on {event.detail['conn'].path}: "
              f"{len(event.detail['bytes'])} bytes")
```

The message has already been read off the wire by the time the
event fires, so interceptors cannot suppress delivery — use
`@app.on` only.

### `websocket_connected` / `websocket_disconnected`

`websocket_connected` fires once per connection, immediately after
the server sends the `websocket.accept` event.
`websocket_disconnected` fires when the server detects the close,
whether the client or the handler closed it. `code` is the client's
close code, else the one the server sent, else 1006; `reason` is the
client's, or `None`.

Both carry a `connection_id` (an opaque hex string) that is stable for
the lifetime of the connection — the same id the server assigned at
accept time, so `connected` / `disconnected` records also correlate
with cap-hit log records and raw-protocol `ProtocolContext` for that
connection.

```python
@app.on('websocket_connected')
async def on_connected(event):
    logger.info('WS connected id=%s path=%s',
                event.detail['connection_id'], event.detail['path'])

@app.on('websocket_disconnected')
async def on_disconnected(event):
    logger.info('WS disconnected id=%s code=%s',
                event.detail['connection_id'], event.detail['code'])
```

Both are **observation only** — the connection lifecycle is
driven by the ASGI handler, not by interceptors.

The server waits up to 5 seconds for each `websocket_disconnected`
listener before continuing connection cleanup.  On timeout, it requests
cancellation and logs a warning naming the listener, and the next
listener is still served.  Detached observers are not awaited before
the transport closes.

### `error` — the application failed

Fires once for each failure of your code while it serves a client, together
with the ERROR record in the log: an exception of a handler, a middleware, an
interceptor, an error handler, a WebSocket handler, a gRPC method, an
[`ASGIApp`](foreign-asgi.md) or a [raw protocol handler](raw-protocols.md), and
a handler that returned without completing its response.

```python
@app.on('error')
async def alert(event):
    conn = event.detail['conn']         # {} for a raw protocol handler
    await pager.notify(conn and conn.path, event.detail['exception'])
```

It does not fire for a client that left or stopped reading, for a request the
server cancelled (`BB_REQUEST_TIMEOUT`, shutdown), or for an `HTTPException`
below 500.  A failing observer is logged only.

## Observer task lifecycle at shutdown

Observers run as detached `asyncio.Task`s, so in-flight observers
can outlive the request that triggered them. Even if an `app_shutdown` hook fails,
BlackBull waits up to `observer_shutdown_timeout` seconds (default
5, configurable via `BlackBull(observer_shutdown_timeout=...)`)
for observers and any observers they spawn. At expiry the dispatcher
logs a warning, requests cancellation and returns without waiting for
cleanup to finish. The event loop may still wait for those tasks at exit.

Observers therefore have a *conditional* fire-and-forget
guarantee: during normal request processing they do not block the
emitter, but during shutdown they are expected to finish promptly.
If you have observation work that legitimately takes longer than
a few seconds (sending events to a remote analytics endpoint, for
example), enqueue the work from the observer into your own queue
rather than performing it inline.

## Next

- [Middleware](middleware.md) — for hooks that need to wrap the
  full request/response (rather than fire at lifecycle points).
- [Logging](logging.md) — access log, framework loggers,
  `request_completed` integration.
