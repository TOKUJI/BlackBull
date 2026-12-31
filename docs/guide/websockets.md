# WebSockets

BlackBull serves WebSocket connections over HTTP/1.1 `Upgrade`
(RFC 6455) by default, and over HTTP/2 Extended CONNECT (RFC 8441)
as an opt-in.  `permessage-deflate` (RFC 7692) compression is
negotiated automatically.

## Registering a route

WebSocket routes use `scheme=Scheme.websocket`.  Declare a `WebSocket`
parameter and the framework hands you the connection as an object:

```python
from blackbull import BlackBull, WebSocket
from blackbull.utils import Scheme

app = BlackBull()

@app.route(path='/ws', scheme=Scheme.websocket)
async def ws_handler(ws: WebSocket):
    await ws.accept()
    async for message in ws:
        await ws.send(message)
```

That is the whole echo server.  The loop ends when the client goes away —
no sentinel event to test for, and no `try`/`except` around it.

`Sec-WebSocket-Version: 13` is validated automatically.

### The API

| Call | Does |
|---|---|
| `await ws.accept(subprotocol=None, headers=None)` | Completes the handshake. *headers* are extra response fields, in order and with duplicates kept. |
| `await ws.close(code=1000, reason=None)` | Closes. Before `accept()`, it rejects the handshake with HTTP 403. Idempotent. `ValueError` for a code that must not be sent (such as 1005 or 1006) and for a reason over 123 octets of UTF-8. |
| `await ws.reject(response)` | Rejects a pending handshake with a complete `Response` and a 3xx–5xx status. |
| `await ws.send_text(str)` / `send_bytes(bytes)` | Sends one complete message.  Raises `WebSocketDisconnect` once the client has left. |
| `await ws.send_json(obj, binary=False)` | Serialises and sends. |
| `await ws.send(str \| bytes)` | Picks text or binary from the Python type. |
| `await ws.receive()` | One message: `str` for text, `bytes` for binary.  Raises `WebSocketDisconnect` when the peer closes. |
| `await ws.receive_text()` / `receive_bytes()` / `receive_json()` | Same, requiring a particular kind. |
| `async for message in ws` | Iterates messages; **ends** at disconnect rather than raising. |

Connection facts are on the object too — `ws.path`, `ws.headers`,
`ws.path_params`, `ws.query_string`, `ws.client`, `ws.subprotocols` — and
the full [`Connection`](requests-and-responses.md) is `ws.connection`.  State
is readable via `ws.accepted`, `ws.client_disconnected`, and `ws.close_code`.

Accept headers land on the handshake response as given (the 101 over
HTTP/1.1, the 200 over HTTP/2).  `Upgrade`, `Connection`,
`Sec-WebSocket-Accept`, `Sec-WebSocket-Extensions` and
`Sec-WebSocket-Protocol` belong to the handshake; passing one of those
names, or a field that is not a valid one, raises rather than silently
losing it.

The parameter is matched by annotation first, so `ws: WebSocket` works under
any name.  Un-annotated, the names `ws` and `websocket` are recognised.  You
can take the `Connection` alongside it:

```python
@app.route(path='/room/{name}', scheme=Scheme.websocket)
async def room(ws: WebSocket, conn: Connection):
    await ws.accept()
    await ws.send_text(f'welcome to {conn.path_params["name"]}')
```

A parameter that is none of the recognised kinds is a `TypeError` **at
registration**, not on the first connection.

### Injected parameters

A WebSocket handler declares what it needs the same way an HTTP handler does
— path params, query params, and `Depends` all resolve from the signature:

```python
@app.route(path='/rooms/{room}', scheme=Scheme.websocket)
async def chat(ws: WebSocket, room: str, since: int = 0,
               db=Depends(get_db)):
    await ws.accept()
    await ws.send_text(f'{room} from {since}')
```

| Declared | Resolves to |
|---|---|
| Name matches a `{param}` in the path | `ws.path_params[name]`, coerced to the annotation if given |
| Any other annotated `str`/`int`/`float`/`bool` (optionally `\| None`) | The query param of that name |
| `Depends(provider)` default | The provider's value, once per connection |

Two differences from the HTTP form are worth knowing:

**A query param must carry its annotation.** On an HTTP route a bare name is
taken as a `str` query param; on a WebSocket it is a `TypeError`. The reserved
names make bare parameters ambiguous — `async def chat(socket)` almost
certainly means the socket, not a query param called `socket` — so the
annotation is required and a typo fails at registration instead of rejecting
every connection at runtime.

**There is no body parameter.** A WebSocket has no request body, so the HTTP
`body` and dataclass-body forms have no WebSocket equivalent.

When a declared parameter cannot be bound — a required query param missing, a
value that will not coerce — the handshake is **refused with `400 Bad Request`**,
as on the HTTP path, and the handler never runs. The response body names the
parameter; the client's connect fails with that status.

#### Dependency lifetime — read this before injecting a database handle

A `Depends` on a WebSocket is resolved **once per connection** and released
when the handler exits. That is the correct scope for values — an
authenticated user, a parsed token, per-connection config — and the **wrong**
scope for scarce resources:

!!! warning "A socket holds its dependency for hours, not milliseconds"

    An HTTP request holds a pooled connection for the duration of the
    response.  A WebSocket holds it for the life of the socket.  A pool of 20
    therefore serves 20 *concurrent sockets*, and the 21st client blocks
    until someone disconnects.  Worse, a pinned connection sitting idle gets
    reaped underneath you — MySQL `wait_timeout`, PgBouncer, and AWS NAT
    idle timeouts all drop long-idle connections, so the handler wakes up
    holding a dead one.

Give the *pool* application scope and borrow from it per use instead:

```python
@app.on_startup
async def open_pool():
    app.state.pool = await asyncpg.create_pool(DSN)

@app.route(path='/rooms/{room}', scheme=Scheme.websocket)
async def chat(ws: WebSocket, room: str, user=Depends(current_user)):
    await ws.accept()
    async for message in ws:                       # user: per connection ✓
        async with app.state.pool.acquire() as db:  # db: per use ✓
            await db.execute('insert into messages …', room, message)
```

**Write cleanup in a `finally`.** Teardown runs whenever the handler exits —
clean close, `WebSocketDisconnect`, or an exception — but cleanup written
*after* a bare `yield` is skipped on the exception paths, because the
exception is thrown into the generator at the `yield`. This is ordinary
`@asynccontextmanager` behaviour and it bites harder here, since a socket ends
by exception far more often than a request does:

```python
async def get_conn():
    conn = await pool.acquire()
    try:
        yield conn
    finally:                    # runs on disconnect and on error alike
        await pool.release(conn)
```

### Rejecting a connection

Call `close()` before accepting to return HTTP 403, or use `reject()` for a
custom HTTP response. With an external ASGI server, `reject()` requires
the host's `websocket.http.response` extension.

```python
@app.route(path='/private', scheme=Scheme.websocket)
async def private(ws: WebSocket):
    if not authorized(ws.headers):
        await ws.reject(Response(b'Unauthorized', status=HTTPStatus.UNAUTHORIZED))
        return
    await ws.accept()
    ...
```

### Catching the close code

`async for` swallows the disconnect because most loops do not care why the
peer left.  When you do, call `receive()` directly:

```python
from blackbull import WebSocketDisconnect

@app.route(path='/audited', scheme=Scheme.websocket)
async def audited(ws: WebSocket):
    await ws.accept()
    try:
        while True:
            await ws.send_text(await ws.receive_text())
    except WebSocketDisconnect as exc:
        logger.info('closed: %s %s', exc.code, exc.reason)
```

The code is the one the client sent, 1005 for a CLOSE without one.  If it sent
no CLOSE, it is the code the server sent, else 1006.  The
`websocket_disconnected` event and the access log report the same code.

### When the handler ends

A handler need not call `close()`: the server sends CLOSE 1000 when it returns,
and 1011 when it raises.  The server then reads until the client has answered,
for up to `BB_WS_CLOSE_TIMEOUT` (default 10 s), before it closes the
connection, so that a client that is still reading loses no message.

### When the client leaves

`accept()`, `receive()` and the sends raise `WebSocketDisconnect`, with code 1006
if the client went without a CLOSE.  Only `receive()` reads: `accept()` succeeds
for a client whose CLOSE has come and whose connection is still open.  Leaving the handler by that exception is an
ordinary end, not an error, so a handler that only sends needs no check:

```python
@app.route(path='/ticker', scheme=Scheme.websocket)
async def ticker(ws: WebSocket):
    await ws.accept()
    while True:
        await ws.send_json(latest())
        await asyncio.sleep(1)
```

Messages that came before the end can still be received.  A handler that
does neither can look at `ws.client_disconnected`; 10 seconds after the
client left, or after the last message taken since, it is cancelled with a
warning in the log.  `BB_REQUEST_TIMEOUT`, when set, replaces the 10 seconds.
A handler that called `close()` itself may go on.

`BB_REQUEST_TIMEOUT` also bounds the time to accept or refuse a handshake,
which is then answered 408.  It does not end an open WebSocket.

## The raw event form (deprecated)

A `(conn, receive, send)` handler reads and sends the ASGI event dicts
itself.  Since v0.83.0 that warns: sending a dict is
[BBD010](../reference/deprecations.md) and reading `receive()` is
[BBD011](../reference/deprecations.md).  Both keep working until no earlier
than 2027-12-01.  Each step has an object equivalent:

| Raw form | `WebSocket` object |
|---|---|
| `await receive()` for `websocket.connect`, then send `websocket.accept` | `await ws.accept()` |
| send `websocket.close` | `await ws.close(code, reason)` |
| `await receive()` for `websocket.receive` | `await ws.receive()`, or `async for message in ws` |
| a `websocket.disconnect` event | `WebSocketDisconnect`, with its `code` and `reason` |
| send `websocket.send` | `ws.send_text()`, `ws.send_bytes()`, `ws.send_json()` |

A handler that keeps the triplet signature can build the object on the
same channel, `WebSocket(conn, receive, send)`, or send `NativeWSMessage`s
from `blackbull.native`; neither warns.

## The `websocket` middleware

The built-in `blackbull.middleware.websocket` accepts the connection before
the handler runs and closes it afterwards.  It records the completed
handshake on the connection, and the `WebSocket` object adopts that state:

```python
from blackbull.middleware import websocket

@app.route(path='/chat', scheme=Scheme.websocket, middlewares=[websocket])
async def chat(ws: WebSocket):
    async for message in ws:        # already accepted
        await ws.send(message)
```

A bare `await ws.accept()` in that handler is tolerated as a no-op, so the
same body works whether or not the middleware is on the route.  Asking for
something the middleware cannot retroactively provide —
`await ws.accept('chat')`, or extra headers — raises instead, since the 101
has already gone out.  Likewise, if the handler closes the connection
itself, the middleware does not append a second close.

With the object form the middleware is largely redundant: `await
ws.accept()` is the one line it was removing.

!!! note "Writing middleware that touches the handshake"

    Build a `WebSocket` on the middleware's own channel: `await ws.accept()`
    or `await ws.close(4401, 'unauthorized')` records what it did on the
    connection, and a downstream `WebSocket` object adopts it.  Middleware
    that only checks something and lets the handler accept needs no object
    at all.

## Typed WebSocket events

The raw form's events are declared as `TypedDict`s in `blackbull.asgi`, so a
type checker can narrow them on the `type` key; the declarations change
nothing at runtime.

## permessage-deflate (RFC 7692)

`permessage-deflate` compression is negotiated automatically when
the client offers it on the handshake.  The response echoes only the
constraints the offer carried; an offer the server cannot serve is
declined and the next offer (or a plain uncompressed connection) wins
(RFC 7692 §7.1.1).  Declined: unknown or repeated parameters, values
outside bare `8`–`15`, and windows this runtime's zlib cannot
instantiate — `8`, on CPython.  A constraint is never widened past
what the client offered.

| Aspect | Behaviour |
|---|---|
| Default | On — matches modern browsers, Node `ws`, Python `websockets`, aiohttp. |
| Disable | `BB_WS_PERMESSAGE_DEFLATE=0`.  The handshake still succeeds; just no extension is negotiated. |
| Per-message-deflate strategy | Context takeover is accepted by default; `*_no_context_takeover` is honoured when the client offers it. |
| RSV1 bit | Set on compressed data frames per §7 of the RFC; clients without the negotiated extension that send RSV1 are rejected as protocol violations. |

### Non-conforming handshakes are refused

An HTTP/1.1 handshake switches protocols only as RFC 6455 §4.2.1 requires: a
`GET`, `Connection` including `Upgrade`, exactly one base64
`Sec-WebSocket-Key` of 16 bytes, and exactly one `Sec-WebSocket-Version: 13`.
Anything else is answered `400 Bad Request` and the connection closes; the
handler is not called.  An HTTP/1.0 request's `Upgrade` is ignored and the
request is served as ordinary HTTP (RFC 9110 §7.8).

An HTTP/2 Extended CONNECT is held to the same version rule (RFC 8441 §5):
without exactly one `Sec-WebSocket-Version: 13` it is answered `400` and its
stream ends, before the handler.  On both transports a refused version is
answered with `Sec-WebSocket-Version: 13` (RFC 6455 §4.4).

### Handshakes that carry a body are refused

A handshake request that declares content — `Content-Length` above
zero, or any `Transfer-Encoding` — is answered `400 Bad Request` and
the connection closes.  Nothing switches protocols.

The reason is framing, not policy.  After the `101` the connection
belongs to WebSocket, so those octets would be request content by the
handshake's own headers and the first frames by the switch — and a
reverse proxy in front may pick the other reading.  Left unresolved,
the bytes arrive in your handler as an ordinary message that no client
ever sent.

RFC 9110 §9.3.1 gives content on a `GET` no defined semantics, so no
real client is affected: `websockets`, browsers, and the usual proxies
send no body here.  `Content-Length: 0` declares no content and still
upgrades normally, which is what matters for the clients and proxies
that attach it to `GET` requests by habit.

## Transport: HTTP/1.1 Upgrade vs HTTP/2 Extended CONNECT

WebSocket is always available over the HTTP/1.1 `Upgrade`
handshake (RFC 6455 §4).  Over HTTP/2 it is **opt-in** via
Extended CONNECT (RFC 8441):

```bash
BB_H2_ENABLE_WEBSOCKET=1 python app.py --port 8443 --cert cert.pem --key key.pem
```

When enabled the server advertises
`SETTINGS_ENABLE_CONNECT_PROTOCOL=1` in its initial SETTINGS
frame.  An HTTP/2 peer may then open a WebSocket by sending
`:method = CONNECT`, `:protocol = websocket`, and the usual
`Sec-WebSocket-*` pseudo-headers on a single stream.  The
bidirectional DATA frames on that stream then carry WebSocket
frames.

This path is off by default because it has fewer conformance
tests than the HTTP/1.1 Upgrade path and few clients use it in
practice — Cloudflare's edge stack is the main consumer.
Browsers that negotiate HTTP/2 via ALPN normally still use
HTTP/1.1 for WebSocket, so most apps do not need to enable
RFC 8441.

## Subprotocol negotiation

`ws.subprotocols` contains the client's offers from all
`Sec-WebSocket-Protocol` field lines, in order.

Register the protocols the server supports before starting:

```python
app.available_ws_protocols = ['chat', 'superchat']
```

When the handler accepts without naming a subprotocol, BlackBull
picks the first protocol from the client's `Sec-WebSocket-Protocol`
offer that appears in this list and returns it in the handshake
response: the 101 on HTTP/1.1, the 200 on HTTP/2.  If there is no
match, or if the client did not offer any protocol, no
`Sec-WebSocket-Protocol` header is sent and the connection
proceeds without a subprotocol.

The list accepts `str` or `bytes` values.  Common protocol names:

| Protocol | Use case |
|---|---|
| `graphql-ws` | Legacy GraphQL subscriptions (Apollo) |
| `graphql-transport-ws` | Modern GraphQL subscriptions |
| `stomp` / `v12.stomp` | STOMP messaging (RabbitMQ, ActiveMQ) |
| `mqtt` | MQTT over WebSocket (IoT) |
| `wamp` | Web Application Messaging Protocol |
| `ocpp1.6` / `ocpp2.0` | EV charging stations |

## Fragmented messages

WebSocket clients may split a single logical message across
multiple frames (RFC 6455 §5.4).  BlackBull reassembles fragments
transparently — the handler always receives one complete message,
regardless of how many frames the client used.

A fragmented sequence on the wire:

```
FIN=0, opcode=TEXT,  payload=b'hel'   ← opener
FIN=0, opcode=0x0,   payload=b'lo'    ← continuation
FIN=1, opcode=0x0,   payload=b''      ← final continuation
```

The handler sees one iteration of `async for` yielding the `str` `'hello'`.

Control frames (ping, pong, close) may legally appear between
data fragments; BlackBull handles them immediately (responding
to pings with pong) and then continues reassembling the
fragmented message.

The following are protocol violations and raise
`ProtocolError`:

| Violation | RFC reference |
|---|---|
| Unmasked client frame or masked server frame | §5.1 |
| CONTINUATION frame with no fragmentation in progress | §5.4 |
| New TEXT or BINARY frame while a fragment sequence is open | §5.4 |
| Control frame (ping/pong/close) with FIN=0 | §5.5 |
| Control frame longer than 125 bytes | §5.5 |
| Payload length not minimal, or a 64-bit length with the top bit set | §5.2 |

Mask violations are rejected from the two-byte frame header, before reading
the mask key or payload, on both HTTP/1.1 and HTTP/2.

## Message size limits

Two limits bound an inbound message, and they are deliberately not the
same limit:

| Variable | Default | Bounds |
|---|---|---|
| `BB_WS_MAX_FRAME_PAYLOAD` | 64 MiB | one frame, as it arrives on the wire |
| `BB_WS_MAX_MESSAGE_SIZE` | 16 MiB | the message your handler receives |

The second exists because the first cannot see what a frame *becomes*.
Two paths grow a message after the frame check has already passed:

- **Decompression.** A compressed frame can inflate beyond the frame cap;
  the message cap applies to the inflated payload.
- **Fragmentation.** Each continuation frame is individually legal; the
  sum is what costs memory.

`BB_WS_MAX_MESSAGE_SIZE` is therefore expressed in terms of what your
handler is handed: post-reassembly, post-inflation.  The running total is
checked *before* each fragment is appended, and decompression is bounded
by zlib itself, so an over-sized message is refused without ever being
built.

A message over the limit closes the connection with **1009 (Message Too
Big)** — RFC 6455 §7.4.1 defines the code for exactly this — and records
a `ws_max_message_size` cap hit on `blackbull.caps` (see
[Logging](logging.md#cap-hit-log-blackbullcaps)).

```bash
# An application whose largest legitimate message is 256 KiB
BB_WS_MAX_MESSAGE_SIZE=262144 python app.py
```

The default is the largest message the Autobahn test suite sends, chosen
so conformance passes with nothing configured.  **If your application
does not serve huge messages, lower it.** Budget per-connection buffering
across concurrent peers; this cap is not a process-memory limit.

## Read-ahead and back-pressure

`BB_WS_QUEUE_DEPTH` selects how far ahead of your handler the
connection reads.  It defaults to `0`.

**`0` — inline (default).**  Frames are read in your handler's own
task, when it calls `receive()`.  There is no background reader task
and no per-message queue, which is what makes a WebSocket message cost
the same event-loop work as an HTTP/1.1 request.  While the handler does
something else, the frames that arrive are read every
`BB_DEADLINE_TICK_MS` (300 ms): a `ping` is answered, a `close` ends the
session, and messages wait for `receive()`.  Once 256 messages or 64 KiB
wait, nothing more is read until the handler takes one.

**`N > 0` — read-ahead.**  A background task reads *ahead* of your
handler into a queue of depth `N`.  This costs an extra event-loop
round-trip per message; in return a `ping` is answered at once even
while your handler is busy, unless the queue is full.  When it is, the
read loop blocks rather than buffering without bound.

Choose read-ahead when 300 ms is too long to wait for a `pong`.
The native server periodically yields to the event loop during continuous
sends so that control frames can be processed even while the socket is writable.

### The server asks whether a silent peer is still there

A WebSocket that says nothing is not the same as one that is gone, and
nothing at the transport layer tells the two apart — a peer whose network
vanished leaves a socket that looks exactly like a quiet subscription
channel.  So the server asks: after `BB_WS_IDLE_TIMEOUT` (default 300 s) of
complete silence it sends a `ping` (RFC 6455 §5.5.2), and if nothing arrives
within `BB_WS_PONG_TIMEOUT` (default 30 s) it closes with **1001 (Going
Away)**.

Three things worth knowing:

- **Any inbound frame counts as the answer**, not only a `pong`.  A peer that
  is talking to you is demonstrably alive, and requiring the specific reply
  would close a connection that is merely busy.
- **Your handler never sees it.**  The probe and its answer are control
  frames, handled the same way `ping`/`close` already are — the application
  receives complete messages, nothing else.
- **It is the server's, not the client's.**  The bundled clients under
  `blackbull.client` share the same read code but do not probe: the bound
  exists to stop an untrusted peer holding a server connection, which is not
  a question a client has about a server it chose.

`BB_WS_IDLE_TIMEOUT=0` disables it, which leaves a silent connection bounded
only by `BB_MAX_CONNECTIONS`.  Deployments behind a proxy often never reach
the default — ALB, Cloudflare and nginx `proxy_read_timeout` all reap idle
WebSocket connections well inside five minutes — so this matters most when
BlackBull terminates the connection itself.  Both numbers match HTTP/2's
`BB_H2_IDLE_TIMEOUT` / `BB_H2_PING_TIMEOUT` because the question is the
same one.

The [`websocket_message`](events.md) event fires when the *server* reads a
message, so a handler that never calls `receive()` still produces events.

## Next

- [Routing](routing.md) — `@app.route` for HTTP routes and the
  rest of the routing surface.
- [Middleware](middleware.md) — the `websocket` middleware and
  other built-ins.
