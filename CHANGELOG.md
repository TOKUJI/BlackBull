# Changelog

All notable changes to BlackBull are recorded here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## Versioning

BlackBull uses [ZeroVer](https://0ver.org/): `0.MINOR.PATCH`.

- MINOR advances when a sprint close changes the effective public surface:
  capabilities, APIs, environment settings, or behavior adopters must react to.
  State the strongest user-facing reason in the release notes. Sprint numbers
  do not determine version numbers; combined work may ship in one release.
- PATCH covers fixes and harness work. Removing a public API is MINOR, even
  after its deprecation.
- No 1.0 commitment until the framework's identity and public API stabilize.

The public API is the `__all__` of the packages `pyproject.toml` lists under
`[tool.blackbull] public-packages`, published as the API reference's *Public
API* page; nothing else is covered by these rules. The *Public API* check lists
every break and fails unless that exact change is approved for the PR and its
target MINOR release. Publishing refuses a
tag that breaks it since the previous tag without raising MINOR.

`pyproject.toml` owns the version. `blackbull.__version__` reads installed
metadata; reinstall an editable checkout after changing that version.

## [Unreleased]

### Changed

- A configuration mistake gives a warning: a `BB_*` value replaced by its
  default, an unrecognised boolean, an unknown section or key in `--config`,
  and `BLACKBULL_PORT`, `BLACKBULL_UNIX_PATH` or `BLACKBULL_RELOAD` set for the
  CLI, which does not read them. The values used do not change (BLA-814).
- `run()` takes `workers`, `max_connections`, `stream_queue_depth` and
  `ws_queue_depth` from their `BB_*` variable, then `.env`, before
  `AppConfig`, as it does for the port and the certificate. `AppConfig` won
  before and `.env` was not read for them. If both are set, unset the variable
  or pass the value to `run()` to keep the old result. The startup log names
  the source of these four too (BLA-815).

### Fixed

- HTTP/2 and WebSocket frame limits now give the first counted frame a full
  `BB_FRAME_RATE_WINDOW`, even just after system startup.
- A `StreamingResponse`, `EventSourceResponse` or gRPC server stream that is
  waiting ends when its client leaves; before, only a write or an HTTP/2
  reset noticed. Under `ASGIApp`, `receive()`
  reports it on HTTP/1.1 too. On HTTP/1.1 without TLS this can take about a
  minute and needs Linux, so that a client that only closed its sending side
  still gets the whole response (BLA-810).
- A connection without TLS that the server closes with data still unsent is
  dropped `BB_WRITE_TIMEOUT` later, even if the client is still reading. An
  HTTP/2 client that stopped reading held its slot in `BB_MAX_CONNECTIONS` for
  as long as it stayed, and an HTTP/1.1 keep-alive client had
  `BB_KEEP_ALIVE_TIMEOUT` longer (BLA-836).
- An HTTP/2 client that stops partway through the 24-byte preface string is
  closed after `BB_HEADER_TIMEOUT`. Once it had sent the first line, nothing
  ended the connection (BLA-834).
- A list `Header()` parameter reads a value with an unclosed quoted string in
  linear time. The string runs to the end of the value; before, commas inside it
  split it (BLA-822).
- A handler that fails after starting a response, before any of it is sent, is
  answered with the error response alone. On HTTP/1.1 the client got both and
  took the second for the answer to its next request; on HTTP/2 the stream was
  reset (BLA-821).
  reset noticed. Under `ASGIApp`, `receive()` reports it on HTTP/1.1 too.
  Without TLS this can take about a minute and needs Linux, so that a client
  that only closed its sending side still gets the whole stream (BLA-810).

## [0.86.1] — 2026-12-22

### Added

- `blackbull.__version__`, the installed distribution's version, is public
  API (BLA-806).

### Fixed

- `Cache` answers a matching `If-None-Match` with `304` for GET and HEAD
  on both storage and replay of 2xx responses. Other methods with this
  header go to the handler. ETags may contain commas (BLA-807).
- A simplified handler on a compiled-regex route binds the pattern's named
  groups like `{name}` placeholders. Unmatched groups require nullable or
  unannotated parameters. OpenAPI omits regex routes and `url_path_for`
  raises `ValueError` for them (BLA-804).

### Deprecated

- `blackbull.CORS` and `blackbull.TrustedProxy`: import them from
  `blackbull.middleware`, where every built-in middleware lives. They keep
  working and do not warn yet; removed no earlier than 2027-12-21 (BBD019,
  BLA-805).

## [0.86.0] — 2026-12-20

### Added

- `route(response_model=...)` sends only a dataclass model's fields from a
  simplified handler's dict or dataclass result, refuses a result that does
  not fit with `500`, and documents the model in OpenAPI (BLA-797).
- `blackbull.middleware.BearerAuth` admits only requests whose bearer JWT
  verifies against an OpenID Connect issuer's keys (RS256/ES256, issuer,
  expiry, audience), with the new `jwt` extra (BLA-758).
- `app.dependency_overrides` replaces a `Depends` provider on every route, and
  `blackbull.testing.override_dependencies` applies replacements for one block
  (BLA-759).
- `route(status=...)` declares a simplified HTTP handler's 2xx success status
  once: its results are sent with it (`None` as an empty response) and OpenAPI
  documents it; a returned `Response` keeps its own status (BLA-798).
- `Header`, `Cookie`, `Query` and `Form` declare in `Annotated` where a
  simplified handler parameter comes from, and `list[T]` reads a repeated
  query key; OpenAPI describes each source (BLA-799).
- `UploadFile`, `list[UploadFile]` and `Form()` models with file fields
  read a `multipart/form-data` upload, with limits on parts, text fields
  and files (`413`), and closes every file once the response is sent; the
  new `multipart` extra provides python-multipart (BLA-801).

### Changed

- OpenAPI describes a `requestBody` on a simplified `POST`/`PUT`/`PATCH`
  handler only when it takes `body`, a dataclass body, `conn` or a `Depends`
  provider (BLA-798).

## [0.85.0] — 2026-12-18

### Deprecated

- The fault-injection `scenario_*_to_json` / `scenario_*_from_json` functions
  warn on access and are removed no earlier than 2027-12-17; every scenario
  class now has `to_json()` and the classmethod `from_json()` (BBD017, BLA-403).
- `blackbull.client.WebSocketH2Session` is an alias of `WebSocketSession`; it
  warns on access and is removed no earlier than 2027-12-17 (BBD018, BLA-556).

### Changed

- MQTT taps share one read-only `Message.properties` mapping per PUBLISH
  (BLA-782). Repeated values are tuples. Use `dict(msg.properties)` before
  editing or encoding as JSON.
- Integer and float text in query and path parameters, path converters and
  form fields must be what OpenAPI's `integer` and `number` mean: ASCII digits
  with an optional `-`, plus a fraction and exponent for a float, finite.
  Python-only forms such as `+5`, ` 5`, `1_000` and non-ASCII digits, and
  `nan` or `inf` for a query or path float, are refused (400, 404 or 422)
  instead of accepted. A request body schema now declares
  `additionalProperties: false`, as the binder already refused unknown keys
  (BLA-800).
- A bare path parameter whose value fails its annotation is answered 404,
  like a typed converter, instead of 500, and `int`, `float` and `bool`
  parse as query parameters do, so `flag: bool` reads `/x/false` as `False`
  (BLA-757).
- A request method that is neither a standard HTTP method nor registered on
  any route is answered 501 Not Implemented instead of 405 or 404, on every
  transport (RFC 9110 §9.1, BLA-527). Register a handler with
  `@app.on_error(501)` to customise it.
- `WebSocketClient` and `WebSocketH2Client` now both return one
  `WebSocketSession` with the server `WebSocket`'s message API (BLA-556).
  `receive()` returns `str` or `bytes` and raises
  `blackbull.websocket.WebSocketDisconnect` when the peer closes, instead of an
  ASGI event dict (HTTP/1.1) or an `(opcode, payload)` tuple (HTTP/2). Migrate:
  `event['text']` / `event['bytes']` and `payload` become the returned value;
  a `websocket.disconnect` event or a `CLOSE` tuple becomes
  `except WebSocketDisconnect as closed: closed.code`;
  `receive(timeout=t)` becomes `async with asyncio.timeout(t): await receive()`;
  `send_text(text=...)` becomes `send_text(data=...)`. A send on a lost
  connection raises `blackbull.client.ConnectionError` on both transports,
  instead of `ConnectionResetError` (HTTP/1.1) or `ClientDisconnected`, or
  nothing for the first lost send (HTTP/2). Sessions are built by the two
  clients; the constructor changed.
  The session also gains `receive_text()`, `receive_bytes()`, `receive_json()`,
  `send_json()`, `send()` and `async for`, and `ping()` on HTTP/2.
- The HTTP/2 client resets a stream its caller abandons after its HEADERS
  left — a `wait_for` timeout or cancellation around `request()`, or a
  WebSocket-over-HTTP/2 session released before the server ended its side —
  with `RST_STREAM(CANCEL)`, so the server stops producing it (RFC 9113 §8.7,
  BLA-571). At most `BB_FRAME_RATE_LIMIT` per `BB_FRAME_RATE_WINDOW`; past
  that the stream is only ignored locally, as before. A request whose header
  fails to encode no longer consumes a stream id or leaves its pending entry.
- At `BB_MAX_CONNECTIONS` a worker now pauses accept on every listener until
  a slot frees, instead of answering HTTP/1.1 and h2c with `503`. New
  connections wait unanswered in the OS backlog and may time out. TLS
  preparation counts against the cap (BLA-693).

## [0.84.1] — 2026-12-16

### Changed

- A constraint marker must fit its type: `Gt`, `Ge`, `Lt`, `Le` and
  `MultipleOf` apply to `int` and `float` with an `int` or finite `float` bound
  (`MultipleOf` above 0); `MinLen` and `MaxLen` apply to `str`, `bytes`,
  `list`, `tuple` and `dict` with a non-negative `int`. Any other pair raises
  `TypeError` naming the parameter or `Class.field`: at route registration, or
  for `conn.form(Model)` when the form is read. In 0.84.0 such pairs were
  accepted, and `MultipleOf(0)` or `MinLen` on an `int` answered 500 to a
  request carrying the value (BLA-766).
- A dataclass that can contain itself, or contains one that can, accepts at
  most `BB_JSON_MAX_NESTING` (default 128) levels of objects and arrays in the
  whole body; deeper input is answered `422`. Values above 128 need a higher
  Python recursion limit (BLA-784).
- `__post_init__` must not modify the nested dataclasses it receives: while a
  union is tried, a nested dataclass may be built once and handed to more
  than one branch (BLA-789).

### Fixed

- JSON nested too deeply to decode is malformed: a dataclass body is answered
  `400` instead of `500`, `conn.json()` returns `None`, and
  `WebSocket.receive_json` raises `ValueError` (BLA-784).
- An `Origin` header that is not UTF-8 no longer closes the connection: it
  matches no listed CORS origin, and a wildcard still allows it (BLA-785).
- A union of dataclasses that contain themselves binds in time linear in the
  body; a nested object that fails one branch was bound again for every other
  branch at every level, exponential in its depth (BLA-789).
- An `init=False` dataclass field is no longer in OpenAPI request schemas
  (response schemas keep it), and building the spec no longer calls a field's
  `default_factory`; a field with one is optional (BLA-771, BLA-772).
- `WebSocketH2Client` without `ssl` uses HTTP/2 prior knowledge, and one whose
  TLS connection does not negotiate h2 closes it and raises `HandshakeError`
  on entry. Before, both got an HTTP/1.1 connection and `connect()` raised
  `AttributeError` (BLA-770).
- An MQTT tap that edits a message's `user_properties` no longer changes the
  original PUBLISH or what later taps and handlers see (BLA-773).
- `--reload` watches files before the workers accept requests, so an edit made
  just after startup is applied (BLA-603).
- Setup and shutdown that fail or are cancelled release what they acquired
  (BLA-778):
  - `scope_completed` cleanup runs when a `request_completed` handler raises
    (BLA-764), and observers are still shut down when an `app_shutdown`
    interceptor raises (BLA-780).
  - Waiting for observers past `observer_shutdown_timeout` ends, and an
    exception a handler raises after being cancelled is retrieved instead of
    logged as never retrieved (BLA-765, BLA-781).
  - A cancellation right after a successful lifespan startup still runs the
    shutdown hooks (BLA-779).
  - Two event loops in one process no longer disable each other's deadlines
    (BLA-768).
  - The HTTP/2 client releases its connection when a send fails or is
    cancelled while connecting (BLA-769).
  - `NativeTestServer` and `GrpcTestServer` stop the server and let active
    requests finish before the application's lifespan shutdown runs, and
    `GrpcTestServer` leaves no server task behind when its startup is
    cancelled (BLA-774).

### Internal

- The cloud bench keeps console output, ssh reachability and the journal of an
  instance that stops answering, waits for cloud-init before setup, and times
  its waits on a clock that does not step (BLA-762, BLA-787).
- The HttpArena job runs a pinned upstream commit and fails when a requested
  result is missing; its CPU remap fails when upstream no longer has a cpuset
  it maps (BLA-763, BLA-788).
- Test fixes: the closure-factory architecture gate, read-only
  `XDG_RUNTIME_DIR`, the no-events benchmark, the Unix admission refusal test
  and the HTTP/1.1 pipeline timeout test (BLA-655, BLA-657, BLA-687).

## [0.84.0] — 2026-12-13

### Added

- `app.static(..., production=True)` and `StaticFiles(..., production=True)`
  serve a mount under `BLACKBULL_ENV=production` without changing anything else
  that setting controls; other mounts still serve nothing there (BLA-750).
- An explicit `BB_ACCESS_LOG=1` prints access records to stderr when serving
  with no logging configured for `blackbull.access`; an unset value still
  prints nothing (BLA-751).
- An HTML task-manager example (`examples/SimpleTaskManager/html_app.py`):
  login, search and CRUD with plain forms and no JavaScript, using
  blackbull-session 0.3.0 for sessions and CSRF protection. Install its
  dependencies with the `examples` extra (BLA-719, BLA-721, BLA-737).
- `await conn.form(Model)` builds a dataclass from an HTML form under the same
  rules as a dataclass JSON body. Fields and query and path parameters can carry
  annotated-types constraints (`Annotated[int, Gt(0)]`), which are enforced and
  emitted in OpenAPI.
  `ValidationError` carries the per-field `errors` and the submitted `values`;
  `examples/restock.py` shows one rule behind a form and a JSON API (BLA-720).

### Changed

- With `cache=True`, `StaticFiles` remembers which precompressed siblings exist
  for at most 256 files and rechecks after `BB_STATIC_STAT_TTL_S`, so a sibling
  added while serving is picked up (BLA-741).
- Dataclass JSON bodies are checked strictly: `"3"` or `true` for an `int`
  field and `null` for a non-optional field are rejected. JSON that does not
  fit the dataclass is answered `422 {"errors": {...}}` with every failing
  field instead of `400`; malformed JSON is still `400`. `annotated-types` is
  a new runtime dependency (BLA-720).
- `UnprocessableQuery` is a `ValidationError`, so it is answered
  `422 {"errors": {"": detail}}` instead of plain text (BLA-720).

### Fixed

- `Response`, `JSONResponse` and `RedirectResponse` accept an `int` status as
  well as `HTTPStatus`, matching the other response types (BLA-737).
- The ChatServer example sets its session cookie again: it now uses
  blackbull-session's `SessionExtension`, so it needs `BB_SESSION_SECRET` and
  the `examples` extra (BLA-737).
- A path parameter annotated `T | None` is coerced like `T`, and OpenAPI gives
  a text placeholder such as `{item_id}` the handler's scalar type instead of
  `string` (BLA-720).

### Removed

- Scenario JSON in the v1 format (no `format` key on the `HEADER` line) is
  refused with an error that says how to convert it; convert with BlackBull
  0.83 and `to_json(from_json(text))` (BBD006). The `encode_*` helpers of
  `scenario_h1_server` and `scenario_h2_client` are removed; use each step's
  `wire()` (BBD007) (BLA-584).

### Deprecated

- `StepOp`, `StepOpH1Server`, `StepOpH2` and `StepOpH2Client`, which named the
  v1 JSON step tags, warn on access and are removed no earlier than
  2027-12-12 (BBD016, BLA-584).

## [0.83.4] — 2026-12-11

### Fixed

- h2spec passes every case over TLS again, idle or loaded. An HTTP/2
  request answered before it ended was reset at once, so its later frames
  went unjudged and a malformed one could pass (since 0.83.2). It is now
  read like an HTTP/1.1 body: up to 256 KiB within `BB_KEEP_ALIVE_TIMEOUT`,
  then `RST_STREAM(NO_ERROR)`. An HTTP/2 connection the server ends no
  longer resets frames the peer still had in flight (BLA-747, BLA-756).
- `import blackbull` and serving HTTP/1.1 and HTTP/2 work under
  `python -bb`. Before, the import raised `BytesWarning`, and an unknown
  HTTP/2 SETTINGS identifier ended the connection. The third-party `hpack`
  DEBUG log still formats bytes with `%s` (BLA-746).
- An HTTP/2 peer that sends an invalid connection preface is answered GOAWAY
  `PROTOCOL_ERROR` with one WARNING line, and one that closes before the
  preface is complete ends quietly. Before, both were logged at ERROR as a
  failed connection with a traceback (BLA-755).
- On a platform without `fork`, such as Windows, several workers or reload
  stop at startup with an error that names the limitation, before warm-up or
  binding. Before, startup failed with `cannot find context for 'fork'` after
  binding (BLA-691).
- Over TLS, frames a peer sends after the HTTP/2 GOAWAY that ends its
  connection no longer log the connection as failed with an `SSLError`
  traceback; the connection ends quietly (BLA-748).

## [0.83.3] — 2026-12-10

### Changed

- `Server.stop` closes an HTTP/1.1 keep-alive connection between requests at
  once instead of after up to `BB_KEEP_ALIVE_TIMEOUT`. Every close of a
  connection awaiting a request lingers, so a request sent at that moment is
  read off rather than answered with a reset (BLA-700).
- Simplified handlers with typed query parameters read only the declared names
  from the query string instead of parsing all of it, and a digit-only `int`
  value is converted without decoding. The contract is unchanged: the last
  occurrence wins, a field without `=` is empty, and a failed coercion is 400
  (BLA-743).
- `Server.stop` tells each connection that the server is going away. HTTP/2
  goes away in two steps (RFC 9113 §6.8): GOAWAY 2^31-1 with a PING and, once
  the PING returns, GOAWAY with the last stream served; later streams are
  refused with `REFUSED_STREAM`. A WebSocket is closed with 1001, and a
  connection that has sent nothing closes at once. Before, a stop sent no
  GOAWAY or close code and waited for each connection to end on its own, up
  to the drain timeout. A reload worker's HTTP/2 also goes away in the two
  steps, so a stream the client opened before seeing the first GOAWAY is
  served rather than refused (BLA-613). HTTP/1.1 finishes the current
  response, with `Connection: close` if its headers are still pending, and
  closes the connection; before, a keep-alive connection went on serving
  requests (BLA-744).

### Fixed

- A foreign ASGI app that leaves an HTTP/1.1 request body error unhandled
  before `http.response.start` is answered 400 for invalid framing or 413 for
  a size violation. Before, it was answered 500 (BLA-730).
- HTTP/2, server and client: a frame other than CONTINUATION while a field
  block is open is a `PROTOCOL_ERROR` before the frame is decoded (RFC 9113
  §6.10). Before, an interposed HEADERS whose block could not be decoded was
  a `COMPRESSION_ERROR` (BLA-729).
- HTTP/2: the 413 for a declared body over `BB_MAX_BODY_SIZE` carries no body,
  as the 501 for CONNECT does. Its body waited for flow-control credit on the
  frame loop, so a client with a closed window stalled the whole connection
  until `BB_WRITE_TIMEOUT` (BLA-738).
- WebSocket over HTTP/2: a handler that accepts without naming a subprotocol
  gets the first one the client offered that `available_ws_protocols` lists,
  as on HTTP/1.1, and `websocket_connected` reports it on both. Before, the
  HTTP/2 200 carried none and the event reported only a subprotocol the
  handler named (BLA-659).
- WebSocket over HTTP/2: an Extended CONNECT without exactly one
  `Sec-WebSocket-Version: 13` is answered 400 with `Sec-WebSocket-Version: 13`,
  as on HTTP/1.1 (RFC 8441 §5, RFC 6455 §4.4). Before, it reached the handler
  whatever its version (BLA-658).
- A CONNECT whose target is not `host:port` with a port from 1 to 65535
  (RFC 9112 §3.2.3, RFC 9110 §9.3.6) is refused: 400 on HTTP/1.1, and
  RST_STREAM `PROTOCOL_ERROR` on HTTP/2 (RFC 9113 §8.5). HTTP/1.1 also grades
  a CONNECT's Host and framing as it does any other request's. Before, each
  was answered 501 (BLA-616).
- HTTP/2: a request whose Host names another entity than `:authority` is
  refused with RST_STREAM `PROTOCOL_ERROR` (RFC 9113 §8.3.1), comparing after
  normalisation: host case, percent-encoded unreserved octets, a default or
  empty port, and an IPv6 literal as an address. Before, the Host was
  silently replaced (BLA-610).
- HTTP/2: `OPTIONS *` is answered 204 with the server-wide `Allow`, as on
  HTTP/1.1, instead of being routed and answered 404 (BLA-703).
- HTTP/2: a malformed CONNECT is refused with RST_STREAM `PROTOCOL_ERROR`
  instead of reaching the application: a plain CONNECT carrying `:scheme` or
  `:path` or lacking `:authority` (RFC 9113 §8.5), an Extended CONNECT lacking
  `:scheme`, `:path` or an authority, or WebSocket over a scheme other than
  http or https (RFC 8441 §4-5), any `:protocol` on another method or before
  the server advertised Extended CONNECT (RFC 8441 §3), and a CONNECT whose
  Content-Length breaks RFC 9113 §8.1.1. A well-formed CONNECT, and an
  Extended CONNECT for a protocol other than WebSocket, is answered 501 as on
  HTTP/1.1 instead of being dispatched (BLA-608).
- HTTP/2: the server ends the connection over a PRIORITY_UPDATE that RFC 9218
  §7.1 forbids: with `PROTOCOL_ERROR` for one on a stream other than 0, for
  prioritized stream 0, for an idle push stream, or for an idle hint that
  takes the client past `SETTINGS_MAX_CONCURRENT_STREAMS` once it has
  acknowledged the setting; with `FRAME_SIZE_ERROR` for one too short to hold
  its stream ID. These were ignored, and a short payload was read as a hint
  for another stream (BLA-614).
- HTTP/2: DATA past a flow-control window this endpoint advertised is answered
  with `FLOW_CONTROL_ERROR` (RFC 9113 §6.9.1). Past a stream's window the
  server sends RST_STREAM `FLOW_CONTROL_ERROR` instead of `ENHANCE_YOUR_CALM`.
  Streams that each stay within their own window but together pass the
  connection's now end the connection with GOAWAY; in the client this covers
  WebSocket-over-HTTP/2 streams, since ordinary response DATA is credited as
  it arrives. With `BB_H2_INITIAL_WINDOW_SIZE` below 65,535, DATA a client
  sent before reading the server's SETTINGS is no longer refused (§6.9.3)
  (BLA-612).
- HTTP/2: a peer whose first SETTINGS sets `SETTINGS_NO_RFC7540_PRIORITIES` to
  1 (RFC 9218 §2.1) has its RFC 7540 priority signals ignored: a PRIORITY or
  HEADERS that makes its stream depend on itself no longer resets the stream,
  while a PRIORITY whose length is not 5 is still refused. A later SETTINGS
  cannot change the value, and a value other than 0 or 1 ends the connection
  with `PROTOCOL_ERROR`. The setting used to be dropped as an unknown
  identifier (BLA-734).
- HTTP/2: a SETTINGS frame that repeats `SETTINGS_ENABLE_PUSH` or
  `SETTINGS_INITIAL_WINDOW_SIZE` is refused when any entry is invalid, not only
  the last (RFC 9113 §6.5.3). So is a `SETTINGS_INITIAL_WINDOW_SIZE` entry
  that would lift an open stream's window past 2^31-1, even when a later entry
  lowers it again (BLA-735).
- HTTP/2: a stream error on an idle stream now ends the connection with
  GOAWAY of the same code, on the server and in the client. Examples are a
  PRIORITY frame whose length is not 5, or one that makes its stream depend
  on itself from a peer that has not opted out (BLA-734). Before, the
  endpoint sent RST_STREAM for the idle stream, which RFC 9113 §6.4 forbids
  and which the h2 library treats as a connection error. On an open stream it
  is still RST_STREAM (BLA-607).
- MQTT: a Subscription Identifier given in SUBSCRIBE is now sent in every
  PUBLISH the subscription causes: all matching subscriptions' identifiers in
  the one copy a client receives, the delivering member's in a Shared
  Subscription copy, and the subscribing one's in a retained replay (MQTT
  5.0 §3.3.4). The broker granted the subscription and dropped the
  identifier. A SUBSCRIBE whose identifier is 0 or appears twice ends the
  connection with `0x82`, and a CONNECT whose Will Properties carry one is
  refused with `0x81` (BLA-596).
- MQTT: the Will Delay Interval is honoured. A Will is published once its
  connection has closed without `DISCONNECT` `0x00` and either the delay has
  elapsed or the session has ended, and never when the client resumes the
  session (Clean Start 0) within the delay [MQTT-3.1.2-8]. A taken-over
  connection's Will now follows the same rule. The Will's PUBLISH no longer
  carries `will_delay_interval`, and its Message Expiry and retention start
  when it is published. Before, the Will went out at the disconnect, and a
  taken-over connection's never (BLA-601).
- MQTT: packets are validated against MQTT 5's property rules. A property
  its packet or the Will may not carry, and Will QoS 3 or a Will QoS or Will
  Retain without a Will, are Malformed Packets (`0x81`). A repeated property
  other than User Property (or Subscription Identifier in a PUBLISH), a value
  outside its range, such as a Receive Maximum or Maximum Packet Size of 0,
  and Authentication Data without an Authentication Method are Protocol
  Errors (`0x82`). The broker accepted all of these. A CONNECT in error is now
  answered with CONNACK and its reason before the connection closes, where
  most such CONNECTs were closed without one (BLA-625).

## [0.83.2] — 2026-11-28

### Security

- CLI: `--certfile` and `--keyfile` serve HTTPS again when `--bind` names a
  host, including the default `127.0.0.1:8000`. Since 0.83.1 such a port
  served plaintext HTTP, and `blackbull serve` printed an `https://` address
  for it. A certificate without its key, or a key without its certificate, is
  now refused — by the CLI with exit status 1, by `serve()`, `app.run()` and
  `ASGIServer` with `TypeError` — instead of starting without TLS (BLA-728).
- CLI: a certificate from `BLACKBULL_CERT` / `BLACKBULL_KEY`, `.env` or the
  app's `AppConfig` now serves HTTPS; the CLI ignored them and served
  plaintext. Each of the pair comes from the flag, then the environment,
  then `.env`, then `[tls]` in `--config`, then `AppConfig`, so a
  `BLACKBULL_CERT` now outranks `[tls] cert`. An empty value counts as unset;
  `--certfile '' --keyfile ''` keeps a port plaintext in spite of the others.
  A pair that does not load is reported with exit status 1 for every
  `--bind`. `serve()` and `app.run()` with `certfile=` warn (`UserWarning`)
  about each stated HTTP listener that has no `tls=`, since it serves
  plaintext (BLA-731).
- `app.run()`: an empty `BLACKBULL_*` variable, in the environment or
  `.env`, now counts as unset instead of overriding `AppConfig`. An empty
  `BLACKBULL_CERT` / `BLACKBULL_KEY` no longer turns an `AppConfig`
  certificate into plaintext, and an empty `BLACKBULL_RELOAD` no longer turns
  off `AppConfig(reload=True)`. An empty `BLACKBULL_PORT` or
  `BLACKBULL_UNIX_PATH` falls back to `AppConfig` or the default — an
  OS-chosen port on every interface — instead of failing at startup
  (BLA-732).

### Fixed

- HTTP/1.1: a response the server will close the connection after now says
  `Connection: close`, so a client no longer sends its next request into a
  closing connection and gets an EOF. A response written while more than
  256 KiB of a Content-Length body, an unfinished chunked body, or a refused
  one is still unread says so; a smaller unread body is drained after the
  response as before. A handler that raises, or reaches `BB_REQUEST_TIMEOUT`,
  after its response is complete no longer closes the connection (BLA-716).
- A response sent before the request body has ended now reaches the client.
  HTTP/1.1 reads up to 256 KiB (was 64 KiB) of the unread body within
  `BB_KEEP_ALIVE_TIMEOUT` and keeps the connection; past that it sends FIN
  and lingers before closing. HTTP/2 ends the request with
  `RST_STREAM(NO_ERROR)` once the handler has finished (RFC 9113 §8.1),
  outside the emitted-reset budget, instead of answering each DATA in flight
  with `STREAM_CLOSED` until `GOAWAY(ENHANCE_YOUR_CALM)`. After any reset
  BlackBull sends, DATA past the stream window is a `FLOW_CONTROL_ERROR` and
  frames past the stream's end are `STREAM_CLOSED`. Go and Connect clients
  saw timeouts or resets instead of errors such as `resource_exhausted`
  (BLA-714).
- HTTP/2: the `RST_STREAM` limit (`BB_FRAME_RATE_LIMIT`) counts only resets
  received on a stream that is still open, ends the connection only while the
  peer reset at least half its recent streams, and counts the resets
  BlackBull emits in a separate budget. A client that cancels streams on
  deadline, or resets ones whose response had already ended (as Go and
  Connect clients do), was disconnected with `GOAWAY(ENHANCE_YOUR_CALM)` once
  its resets and BlackBull's own together passed 20 a second (BLA-715).
- HTTP/2: an empty DATA frame that ends its stream (or an empty CONTINUATION
  that ends its field block) no longer counts toward the empty-frame flood
  limit (`BB_FRAME_RATE_LIMIT`). A client that streams its request bodies,
  as Go and Connect clients do, was disconnected with
  `GOAWAY(ENHANCE_YOUR_CALM)` past 20 requests a second on one connection
  (BLA-713).
- A response status that is a valid code but not in `http.HTTPStatus` (such
  as 499, which the Connect protocol uses for `canceled`, or 599) is sent, on
  HTTP/1.1 with an empty reason phrase, instead of dropping the HTTP/1.1
  connection or resetting the HTTP/2 stream. Codes outside 100–599 are still
  refused (BLA-712).
- A foreign ASGI app sees `http.response.trailers` in `scope['extensions']`
  on HTTP/1.1 and HTTP/2, where trailers were already delivered but never
  advertised; connectrpc refused its gRPC protocol for that (BLA-711).
- Client: HTTP/2 Extended CONNECT for WebSocket sends
  `Sec-WebSocket-Version: 13` (RFC 8441 §5), which it omitted (BLA-667).
- WebSocket: `ws.subprotocols` holds the offers from every
  `Sec-WebSocket-Protocol` field line, in order, not only the first line's
  (BLA-660).
- A 405 response's `Allow` lists `HEAD` beside `GET`, since a GET route
  answers HEAD too (BLA-600).
- MQTT: a client PUBLISH with a Subscription Identifier is refused with
  `0x82` (Protocol Error) and one with a nonzero Topic Alias with `0x94`
  (Topic Alias Invalid), instead of being forwarded as sent. A queued or
  retained message whose Message Expiry Interval has elapsed is discarded,
  and one delivered before then carries the remaining interval (BLA-597).

## [0.83.1] — 2026-11-25

### Fixed

- `BB_WORKERS=0` resolves to `os.cpu_count()`, as documented, instead of
  being treated as invalid and falling back to one worker (BLA-561).
- A response field section holding `content-length` (as passed in
  `http.response.start` headers) round-trips through `pickle`, which raised
  `AttributeError`; it is rebuilt with the same fields and framing facts
  (BLA-646).
- A WebSocket handshake whose declared parameters cannot be bound (a required
  query param missing, a value that will not coerce) is refused with HTTP
  `400 Bad Request` naming the parameter, as on the HTTP path, instead of a
  close code 1008 sent before the handshake completed (BLA-604).
- HTTP/2: a request that ends short of its declared `content-length` on its
  head or on a trailer section is reset with `PROTOCOL_ERROR`, as a short DATA
  body already was, instead of reaching the handler as an empty or short body
  (RFC 9113 §8.1.1, BLA-669).
- `StaticFiles` honours `If-Range` (RFC 9110 §13.1.5): a `Range` applies only
  while the validator still matches the file (strong ETag or a date not older
  than `Last-Modified`); otherwise the whole file is sent with 200, instead of
  a slice of the changed file (BLA-671).
- `StaticFiles` no longer percent-decodes the request path a second time:
  `/static/%2541.txt` serves the file named `%41.txt`, not `A.txt` (BLA-662).
- HTTP/2: a handler that fails after its response head left no longer gets
  a second `500` head on the same stream; the stream ends with
  `RST_STREAM(INTERNAL_ERROR)` (RFC 9113 §8.1), as HTTP/1.1 already drops the
  second response. A stream that stalled on flow control still ends with
  `CANCEL` (BLA-591).
- A gRPC server-streaming handler ends when its client drops the connection:
  the failed send closes its generator (its `finally` runs) instead of
  leaving the handler and two tasks running for the life of the process
  (BLA-681).
- A request target that is neither origin-form nor `*` for OPTIONS is refused
  before routing: HTTP/2 resets the stream with `PROTOCOL_ERROR` (RFC 9113
  §8.3.1 admits no absolute-form `:path`), and HTTP/1.1 answers 400 for a
  target such as `x` or `?q` (absolute-form is still rewritten). A server push
  whose path is not origin-form is dropped with a warning (BLA-668).

### Docs

- gRPC server reflection serves both `grpc.reflection.v1` and `v1alpha`
  (`blackbull-protobuf` 0.2.0 or later). The stale v1alpha-only entry is gone
  from KNOWN_LIMITATIONS, and the guide's `grpcurl` listing is checked against
  the services the interop suite sees (BLA-644).

### Security

- `cookie_header` raises `ValueError` for a name that is not an RFC 9110
  token, a value outside RFC 6265 cookie-octets, or a path containing `;` or a
  control character, instead of emitting them: a `;` in the value used to add
  cookie attributes such as `Domain` (BLA-605).
- `blackbull --bind 127.0.0.1:PORT`, `localhost:PORT` and any other named
  host, in both the app runner and `blackbull serve`, listen on that interface
  only; they used to listen on every interface without a warning, and
  `blackbull serve` printed the loopback address while doing so. An empty
  host, `0.0.0.0` or `[::]` still listens on every interface (BLA-645).

## [0.83.0] — 2026-11-23

### Added

- `WebSocket.reject(response)` sends an HTTP response before an upgrade.
  Directly hosted ASGI apps can handle WebSocket connections and use
  `websocket.http.response` on HTTP/1.1 and HTTP/2 (BLA-676).
- `BlackBull.mount(prefix, ASGIApp(foreign, mounted=True))` hosts foreign apps
  under a native app with host middleware/events and one lifespan per adapter
  (BLA-674).
- Foreign ASGI hosting compatibility guide and real-socket H1/H2/TLS tests
  covering lifespan, response extensions and current limitations (BLA-678).
- TOML `[limits] compression_max_inflight` and `brotli_quality` complete
  configuration-file support for the four `Compression` controls (BLA-663).
- `ASGIApp(app)` serves a foreign ASGI 3.0 app on BlackBull's server;
  `Server(app, asgi=True)`, `BB_FORCE_ASGI_SCOPE=1` and the CLI (for a
  non-BlackBull app) wrap with it.  Listeners register with its `on()` and
  `intercept()`.  A failure before the response starts answers `500`; an
  out-of-order message raises `RuntimeError`, a send after disconnect an
  `OSError` (BLA-673).
- `ASGIApp` runs the foreign app's lifespan (`lifespan=False` skips it) and
  gives each request a shallow copy of the lifespan `state`.  An app that
  ends without answering startup, or raises before its first `receive()`, is
  served without a lifespan (BLA-675).
- `blackbull.fault_injection.oracle_h2` compares two HTTP/2 servers'
  answers to one broken-client scenario, reading frames with its own decoder
  (`run_scenario`, `categorize`, `H2Outcome`).
  `fault_injection.catalogue.h2_differential` holds the RFC 9113 broken
  clients and broken servers, each tagged with its RFC 9113 section and the
  matching h2spec check.  A new conformance job runs them against nginx,
  nghttpd, httpx and curl; the h2spec job now names itself as RFC
  7540-based (BLA-579).
- `blackbull-client` runs a saved client scenario against a target (`run`)
  or compares two targets with `oracle_h1` / `oracle_h2` (`oracle`), writing
  JSON and JUnit; exit codes separate divergence (1), usage (2) and
  transport failure (3).  It refuses a production context and a remote
  target without `--allow-remote`, as the fault servers do.  Both oracles'
  `run_scenario` take `ssl=` (BLA-580).

### Removed

- `Server` no longer accepts ignored `**kwds`; unknown keywords raise
  `TypeError` (BLA-673).
- `serve_grpc` no longer accepts its private `_validated_content_type`
  keyword; it reads the request's Content-Type itself (BLA-684).
- `blackbull.client.scenario` and `blackbull.client.scenario_oracle` (BBD003).
  Import from `blackbull.fault_injection` instead, using `H1CSendRawBytes`
  in place of `scenario.SendBytes` (BLA-578).

### Deprecated

- The native ASGI-dict API now warns with `BlackBullDeprecationWarning`:
  sending an event dict from a handler or middleware (BBD010), reading
  `receive()` directly in one (BBD011), `@as_middleware` on a middleware
  whose first parameter is `scope` (BBD012), and `WebSocketResponse`
  (BBD013).  Use `Response`/`NativeResponse`, `conn.body()`/`conn.stream()`,
  native middleware, and the `WebSocket` object; removal is no earlier than
  2027-12-01.  Foreign ASGI apps, external hosts and BlackBull's own code do
  not warn, and behaviour is unchanged (BLA-672).
- `StaticFiles` called as a standalone ASGI app warns (BBD014); it has
  answered every such call with 404 since v0.61.0, and the guide no longer
  offers it.  Calling `CORS`, `Compression`, `TrustedProxy` or `StaticFiles`
  with a scope dict warns (BBD015).  Register them with `app.use()` /
  `app.static()`; behaviour is unchanged until removal, no earlier than
  2027-12-01 (BLA-588).

### Changed

- Hot reload starts replacement workers before draining old connections and
  retains the serving generation if startup fails. Single-owner listeners
  switch after the old workers exit, and dedicated raw listeners no longer
  force `workers=1` (BLA-445).
- A connection past the service cap (`BB_MAX_CONNECTIONS`) reads a 503 with a
  plain-text body, `Service is busy. Please retry shortly.`, besides
  `Retry-After: 1`, so a person sees why instead of a blank page (BLA-692).
- `BB_SOCKET_REUSEPORT` defaults to `auto`: on Linux, several workers serving
  TCP listeners BlackBull bound itself each get their own `SO_REUSEPORT`
  socket, so a burst of connections spreads evenly instead of piling onto one
  worker. Other platforms, `--reload`, AF_UNIX and adopted fds keep the shared
  socket; `1` and `0` behave as before. `BB_SOCKET_BACKLOG` then applies per
  worker (BLA-690).
- `after_handler` reports a cancelled route handler's cancellation as
  `exception`, as it already did for gRPC, instead of `None`, which means
  success.  Route and gRPC handlers run through one place that emits the
  handler events; with gRPC enabled, an ordinary request without a
  `Content-Type` is no longer parsed for it (BLA-684).
- `request_disconnected` fires on HTTP/1.1 and HTTP/2 whenever the client
  leaves before the response is complete: a body read or response write that
  finds it gone, or an HTTP/2 reset or dropped connection, however the handler
  reads the body. It fires at the end of the request, in place of
  `request_completed`. It no longer fires for a handler that only reads past
  the body, or for a request the server abandons (body or write timeout,
  minimum body rate, its own GOAWAY). `conn.disconnected` reads the same
  state. Under an external ASGI host, the body is read from the host's
  `receive` through a native channel, and its `http.disconnect` before the
  body ends counts. The built-in `websocket` middleware, `websocket_message`
  and `warm_request` no longer build ASGI event dicts, and `warm_request`
  hands `conn.body()` its payload (BLA-685).
- `BLACKBULL_ENV` defaults to `production`, and an unrecognised value is
  `production` with a warning.  Unset, `StaticFiles` serves nothing, the
  default error handler shows no exception detail, and the fault-injection
  servers refuse to start.  **Upgrade:** set `BLACKBULL_ENV=development` for
  local development and `BLACKBULL_ENV=test` in test suites and where fault
  injection runs.
  `blackbull serve` runs as `development` unless the variable is set
  (BLA-643).
- Connection admission has one state owner for service and descriptor limits.
  `BB_MAX_CONNECTIONS` limits service work; the derived held-FD limit adds
  16 TLS/refusal slots. `max_held_connections` records accept pauses separately
  from service refusals. Closing connections are aborted after
  `BB_WRITE_TIMEOUT` (8 seconds when zero); `Server.active_connections` and
  `held_connections` expose the two gauges (BLA-453).
- `Server()` refuses `asgi=False` under `BB_FORCE_ASGI_SCOPE=1`.  Without `asgi=True` or that variable, an app is always called as a native
  `(conn, receive, send)` callable (BLA-673).
- The server runs an app's startup and shutdown through the app's own hooks,
  not the ASGI lifespan protocol; failures read `Lifespan startup failed: …`
  / `Lifespan shutdown failed: …`.  A bare native callable (no BlackBull app
  or `ASGIApp`, also through `__wrapped__`) runs no lifespan, and `Server()`
  warns.  A foreign app's `scope['state']` no longer exposes BlackBull's
  per-request state, and `ASGIApp` refuses an ASGI host (`TypeError`)
  (BLA-675).
- The `websocket` middleware sends `NativeWSMessage`s instead of event dicts
  (BLA-672).
- HTTP/2 client: `BB_CLIENT_H2_ENABLE_PUSH` defaults to `0`, so conforming
  servers do not push responses the client cannot consume. Set it to `1`
  to retain promise acceptance followed by immediate cancellation (BLA-680).

### Fixed

- Server: one readable wakeup accepts up to the listen backlog instead of 8
  connections, so a large connection burst no longer overflows the accept
  queue and leaves clients waiting seconds on SYN retransmits (BLA-688).

## [0.82.1] — 2026-11-13

### Fixed

- HTTP/1.1: on a keep-alive connection, a request refused before dispatch
  (for example `431` for oversized fields, or `400` for a missing `Host`)
  after an earlier response is answered again instead of the connection
  closing silently (BLA-686).
- HTTP/2 client: resets answering a server frame (for example a
  self-dependent `PRIORITY`) now count against `BB_FRAME_RATE_LIMIT`, and
  excess ends the connection with `GOAWAY(ENHANCE_YOUR_CALM)`; deadline and
  queue refusals are not counted. A promised stream is reset with `CANCEL` at
  once instead of staying open, so a server pushing faster than that limit
  loses the connection (BLA-272).

- `Compression()`: omitted arguments take `BB_COMPRESSION_MIN_SIZE`,
  `BB_COMPRESSION_EXECUTOR_THRESHOLD`, `BB_COMPRESSION_MAX_INFLIGHT` and
  `BB_BROTLI_QUALITY`, which were ignored; explicit arguments still win. A
  `brotli_quality` outside 0–11 raises `ValueError`, and `BB_BROTLI_QUALITY`
  outside it falls back to `4` (BLA-626).

- `Compression()`: a `206 Partial Content` response, or one carrying
  `Content-Range`, passes through unchanged; its byte range was compressed
  (BLA-633).

- `CORS`: with credentials enabled, `allow_headers='*'` answers a preflight
  with the requested header names, since browsers read a credentialed `*` as
  a literal name; configured header values are validated at construction
  (BLA-599).

- Responses: a `Content-Type` in `headers` replaces the helper's default or
  its `content_type`/`media_type` argument; both were sent. Two explicit
  `Content-Type` fields raise `ValueError` (BLA-615).

- `--reload` re-executes with the original interpreter options and
  invocation (`python -O -m blackbull.cli ...`); it dropped them (BLA-602).

- `Server.stop()`: cancelling it raises `CancelledError`; it was logged as
  a drain failure and, with a concurrent cleanup failure, raised inside a
  `BaseExceptionGroup` (BLA-587).

- Docs: the `Cache` guide warns that `Cookie` is not a cache key and
  `Set-Cookie` does not prevent storage, so personalized responses need
  `Cache-Control: private` or `no-store` (BLA-632).

- TLS: `BB_WRITE_TIMEOUT` now closes the connection of a peer that stops
  reading a large response, which stayed buffered without bound (BLA-522).

- Docs: the TLS guide and `KNOWN_LIMITATIONS.md` state that mTLS does not
  expose an accepted client's certificate to the application (BLA-628).

- Docs: the environment-variable reference no longer says a boolean `BB_*`
  value that does not parse falls back to its default; it is false only for
  `0`, `false`, `no` or `off`, and true otherwise (BLA-627).

- HTTP/2: ⚠️ **Behaviour change** — a `HEAD` request is dispatched as `GET` with its body dropped, as
  over HTTP/1.1, so a `GET` route answers it; it was answered `405`
  (BLA-606).

- `Cache`: the `304` it answers a matching `If-None-Match` with carries the
  stored response's `Cache-Control`, `Vary`, `Expires` and other fields, such
  as CORS ones from inner middleware, less its representation metadata; it
  carried only `ETag` and `Age` (BLA-631).

- Static files: a request path that decodes to a NUL (`/static/%00`) is
  answered `400 Bad Request`; it raised inside `StaticFiles` and was answered
  `500` (BLA-598).
- WebSocket over HTTP/1.1: a handshake that is not a `GET`, lacks
  `Connection: Upgrade`, repeats `Sec-WebSocket-Key` or
  `Sec-WebSocket-Version`, or carries a key outside the base64 alphabet is
  answered `400 Bad Request`, and an HTTP/1.0 `Upgrade` is ignored; both
  switched to WebSocket and reached the handler (BLA-642).
- HTTP/1.1: a request body that exceeds `BB_BODY_TIMEOUT` closes the
  connection after the answer, as documented, whether or not the handler read
  the body; it was kept open, so the rest of the body would have been read as
  the next request (BLA-558).
- HTTP/2: a response stalled on flow control past `BB_WRITE_TIMEOUT` is
  reset with `RST_STREAM(CANCEL)` after its one response head; it sent the
  head twice and then a `500` head on the same stream (BLA-557).
- `StreamingResponse` and `EventSourceResponse` close their generator when a
  send fails, so its `finally` runs; after an HTTP/2 flow-control stall reset
  the generator stayed suspended until the server stopped (BLA-641).
- HTTP/1.1 and HTTP/2: ⚠️ **Behaviour change** — after a write finds the connection gone, the
  application's next `send` raises `ClientDisconnected`, as the streaming guide
  documents, so a streamed response stops and its generator closes; writes
  were dropped silently and the stream ran to its end. gRPC calls end without
  logging a handler failure (BLA-630).
- HTTP/2: response and trailer fields `Connection`, `Keep-Alive`,
  `Proxy-Connection`, `TE`, `Transfer-Encoding` and `Upgrade` set by the
  application are dropped (RFC 9113 §8.2.2); they were sent, and conforming
  clients reject such a response as malformed (BLA-611).

### Changed

- HTTP/2: received-body credit is returned by one connection task instead of
  a wait per consumed chunk, no stream `WINDOW_UPDATE` is sent after the
  peer's `END_STREAM`, and a response whose body and trailers are ready
  together skips its flush task, which raises unary gRPC throughput
  (BLA-590).

### Security

- In `development`, the default when `BLACKBULL_ENV` is unset, the default
  error handler shows exception detail and tracebacks only to a loopback peer
  that sends no `Forwarded` or `X-Forwarded-For` header, or to an in-process
  test client; every other client, including a Unix-socket peer, gets the
  terse `production` body. An unconfigured server reachable from the
  network showed them to anyone (BLA-529).

## [0.82.0] — 2026-11-04

MINOR because `blackbull.client` changed its public API: see *Changed* and
*Removed*. Applications that only serve with BlackBull need no change; the
server-side changes are fixes.

### Added

- A *Public API* check on every pull request and at publish:
  `python -m tools.api_surface` compares the declared public API between two
  git refs and names each break (BLA-589).
- `blackbull.client.ClientConnection`, the buffered connection every client
  owns (the type of `WebSocketSession`'s `raw_writer`).
- [Deprecations](docs/reference/deprecations.md): every planned removal, with
  an ID (`BBDnnn`), its replacement and its removal condition, generated from
  `blackbull.deprecations`.  Deprecation warnings are now
  `blackbull.BlackBullDeprecationWarning`, a `DeprecationWarning` subclass,
  and name their ID.  A deprecated feature is kept for at least one year.
- Python 3.15 is supported.  [Python support](docs/reference/python-support.md)
  states the policy: BlackBull supports the CPython versions CPython still
  maintains.

### Deprecated

- The `Middleware`-suffixed aliases (`CacheMiddleware`,
  `CompressionMiddleware`, `TrustedProxyMiddleware`) and the pre-built
  `compress` instance, deprecated since v0.28.0 without a date, are removed no
  earlier than 2027-05-20.
- `blackbull.client.scenario` and `blackbull.client.scenario_oracle` are
  removed in v0.83.0; import from `blackbull.fault_injection`.
- Python 3.11 support ends in the first release from October 2027, when
  CPython 3.11 reaches end of life (`BBD009`).
- Fault-injection scenario JSON in the v1 per-vocabulary format (no
  `format` on the `HEADER` line) still reads, with a `DeprecationWarning`;
  reading it is removed no earlier than v0.84.0 (and not before
  2026-11-28).  Rewrite a file with `to_json(from_json(text))`.
- The `encode_*` helpers of `scenario_h1_server` and `scenario_h2_client`
  warn and are removed on the same schedule; call the step's `wire()`.
- The `BLACKBULL_*` environment variables (`BLACKBULL_ENV`, `BLACKBULL_PORT`,
  `BLACKBULL_CERT`, `BLACKBULL_KEY`, `BLACKBULL_UNIX_PATH`,
  `BLACKBULL_RELOAD`) will be renamed to the `BB_` prefix in a release no
  earlier than October 2027. Until then only the `BLACKBULL_` names are read.

### Fixed

- `FrameFactory.load` raises `IncompleteFrameError`, a `FrameFormatError` with
  `FRAME_SIZE_ERROR`, for octets short of a frame header or of the payload the
  header declares. It raised a bare `Exception` for the first and built a
  frame from the truncated payload for the second (BLA-517).
- Cap refusal records identify socket-level limits as `transport`; suppressed-hit
  summaries preserve and separately count each refusing subsystem (BLA-323).
- `HTTP2Client`, `NativeTestServer`, `GrpcTestServer` and the MQTT
  extension's shutdown no longer swallow a cancellation aimed at their caller
  while they tear down: it was taken for the cancellation they had sent their
  own task, and teardown returned normally.  The rest of the teardown still
  runs when it propagates (BLA-444).
- HTTP/1.1 client handoff accepts every successful CONNECT, including HTTP/1.0
  and responses with `Connection: close` (BLA-468). A 101 must select an offered
  Upgrade protocol; low-level `read_response(offered_protocols=...)` validates
  it for handoff, while omitting the offers returns the 101 and closes the
  transport. WebSocket shares validation and ownership transfer (BLA-313).
- A finished connection is freed by reference counting when it ends, on
  HTTP/1.1 and HTTP/2, instead of being left in reference cycles for the
  cyclic GC (BLA-574).
- `Server.stop` leaves no connection once `run()` returns (BLA-519): what is
  left in the drain's last half second (at most half of it) is aborted and
  cancelled. A peer that stopped reading kept its descriptor and its place in
  the accept count, and on HTTP/2 a connection cut at the deadline made
  `stop` and `run` raise `TimeoutError`.
- Responses follow one length rule on HTTP/1.1 and HTTP/2 (BLA-572):
  - HTTP/1.1 sends the head before a trailer section that has no body event
    before it; it wrote the trailer section alone (BLA-469). A 1xx, 204, 205,
    304 or HEAD response sends no trailer bytes after its head.
  - HTTP/1.1 keeps a HEAD response's valid `Content-Length` as metadata, and
    a 304's even when trailers were declared; it refused the HEAD (BLA-562).
  - HTTP/2 states one canonical `Content-Length`, none on 1xx, 204 or 205,
    and holds content to it: a mismatch found before HEADERS raises from that
    send with nothing encoded, one found after resets only that stream. It
    sent the application's field as written, unchecked.
  - A mismatch found before the head on either protocol leaves the start
    unsent, so the application can still answer.
- HTTP/2, both roles: a SETTINGS_INITIAL_WINDOW_SIZE change that would lift
  an open stream's flow-control window above 2^31-1 is a connection
  `FLOW_CONTROL_ERROR` (RFC 9113 §6.9.2); it was applied.
- MQTT: every acknowledgement honours the peer's Maximum Packet Size. One
  that fits only without its Property Length is sent that way (a PUBREL
  re-drive was dropped); a SUBACK or UNSUBACK that cannot fit ends the
  connection with `0x95`. A PUBREL with no inbound flow gets PUBCOMP `0x92`,
  not Success.
- `HTTP2Client.execute_scenario` executes `SendHeaders` (it recorded a
  `TypeError`), and `SendHeaders` and the HTTP/1.1 fault server's typed steps
  (`SendStatusLine`, `SendHeader`, `EndHeaders`, `SendChunk`,
  `EndChunkedBody`) serialise to JSON.
- Fault injection:
  - a step outside the scenario's vocabulary is refused before the first
    byte: `execute_scenario` raises `TypeError`, and a fault server refuses
    the scenario when built;
  - an exited HTTP/1.1 client's `execute_scenario` raises `ConnectionError`
    before any byte, as HTTP/2's does, instead of reporting it on the result;
  - an HTTP/2 client `WaitForServerFrame` or `ExpectServerFrame` is refused
    while the receive loop runs, as `ReadResponse` was;
  - a `match` holding bytes (an HTTP/1.1 response's `body_contains` or header
    value) or tuples survives JSON, and a malformed field is refused naming
    the step and field;
  - an HTTP/2 client `SendHeaders` block uses only the static table and never
    indexes, so it decodes the same whatever table size the peer advertised;
  - a fault server's `stop()` closes every accepted connection, including one
    accepted while it stops; `start()` clears `last_result`;
  - end of stream or a reset on a read sets the new `peer_closed` on all four
    results (it was an HTTP/1.1 `exception`, and on HTTP/2 a completed step
    or `wait_timed_out`); only a reset ends the scenario. A client scenario
    raises, instead of recording, an exception that is not a peer or
    transport failure;
  - the HTTP/1.1 differential oracle accepts only outcomes both sides
    confirmed alike over every response read; two timeouts or two runs with
    no response were `BOTH_REJECTED`. Each side is `Observed`, silence, an
    unmet premise and a harness error are `INCONCLUSIVE` or `HARNESS_ERROR`,
    and `SideOutcome` keeps the raw result and every response. The security
    catalogue run and probe count a peer close as a close.
- An HTTP/2 client scenario's `Abort` closes the connection; it did nothing,
  so the peer saw the close only when the client exited.
- HTTP/1.1 persistence follows RFC 9112 §9.3 on both roles: `close` ends the
  connection even beside `keep-alive` (an HTTP/1.0 request with both was kept
  open), a higher HTTP/1 minor version persists by default, and a `Connection`
  option that is not a token is refused (400 by the server).
- HTTP/2 reads `content-length` as HTTP/1.1 does: one canonical number,
  agreed by every field (RFC 9113 §8.1.1). The server resets any other with
  RST_STREAM PROTOCOL_ERROR; it used the first value and ignored an unparsable
  one. The client refuses a leading zero or a list.
- HTTP/2 enforces `BB_HEADER_TIMEOUT` on a field block a peer opens and never
  finishes. With the idle timeout enabled (the default) it was enforced only
  when `BB_H2_IDLE_TIMEOUT` expired.

### Changed

- Fault injection: the four scenario vocabularies share one model.
  `SendRawBytes`, `Sleep`, `Abort`, `HalfClose` and `ReadResponse` are one
  class under every vocabulary's name, and every vocabulary writes one JSON
  Lines format — `"format": 2` on the `HEADER` line, steps named by class,
  bytes as hex.
- Fault injection constructors: `SideOutcome` takes a required `observed` and
  no `timed_out` (now a property), and `ScenarioH1ServerResult` and
  `ScenarioH2Result` insert `peer_closed` before `terminated`, so build them
  by keyword.
- `H2FaultServer.stop()` cancels connections still mid-scenario, as
  `H1FaultServer` did; `H1FaultServer` records any exception a step raises on
  `last_result.exception`, not only a connection reset.
- `HTTP2Client.execute_scenario`: an `ExpectServerFrame` that meets end of
  stream sets `wait_timed_out`, as in the other three cells, and a
  `ReadResponse` that meets it records no frame.
- A simplified handler binds its path and query parameters before reading the
  request body, so a request with a bad query is answered `400` without
  waiting for its body.
- `NativeClient` reports "already entered" on a nested `with`, and a second
  `__exit__` is a no-op.

- The HTTP/1.1 client reads responses by the server's grammar, through the one
  codec `blackbull.protocol.http1`. It now raises `ProtocolError` for
  whitespace before a field's colon, obs-fold, a field name outside tchar, a
  `Content-Length` other than one canonical number (`05`, `5, 5`), two
  `Content-Type` fields, a malformed chunk extension, and a trailer line the
  head would refuse or that RFC 9110 §6.5.1 prohibits in a trailer.
- `HTTP1ResponseRecipient.fate`, a `Fate`, replaces `framing_broken`,
  `reusable`, `tunnel`, `protocol_switched`, `response_persistent` and
  `connection_exhausted`.
- `blackbull.server.http1_actor`'s `BadRequestError`, `HeaderTooLargeError`,
  `NotImplementedFramingError`, `UnsupportedVersionError` and
  `request_framing` are `MessageError`, `FieldsTooLarge`, `Unimplemented`,
  `UnsupportedVersion` and `request_framing` in `blackbull.protocol.http1`.
- A setting whose value does not parse, or is out of range, falls back to its
  default. Previously the gRPC message limits, `BB_STATIC_STAT_TTL_S` and
  `BB_DEADLINE_TICK_MS` could raise at import, the warm-up values clamped
  negatives to `0`, and `BB_PRODUCTION` accepted only `1`, `true`, `yes` or
  `on`.
- The HTTP/2 client's per-stream deadlines and the server's HTTP/2 idle, PING
  and header-block deadlines run on the shared deadline scanner, so they may
  fire up to `BB_DEADLINE_TICK_MS` late, as the HTTP/1.1 deadlines already do.
- `blackbull.server.deadline`: `ConnectionDeadline`, `WriteDeadline` and
  `WsIdleWatchdog` are replaced by `Deadline`, `Guard` and `SharedGuard`.
- The `h2_priority_update_buffer` cap record names its protocol `http2`, as
  every other HTTP/2 record does.
- The HTTP/2 client applies the server's frame rules (RFC 9113): it refuses
  SETTINGS out of range, `ENABLE_PUSH=1` from a server, a zero or overflowing
  WINDOW_UPDATE, PING, SETTINGS or GOAWAY on a stream, RST_STREAM on an idle
  stream and a server PRIORITY_UPDATE, meters control-frame floods, and ends
  the connection with ENHANCE_YOUR_CALM (was COMPRESSION_ERROR) when a field
  block exceeds `BB_CLIENT_HEAD_MAX_TOTAL`.
- HTTP/2, both roles: frames on a stream the endpoint itself reset are
  ignored rather than answered with RST_STREAM (RFC 9113 §5.1); GOAWAY on a
  stream and a HEADERS too short for its priority fields are connection
  errors.
- WebSocket over HTTP/2 returns flow-control credit as the WebSocket codec
  consumes data, in the server and the client alike, so at most one stream
  window is buffered. DATA past the window resets the stream
  (`ENHANCE_YOUR_CALM` from the server, `FLOW_CONTROL_ERROR` from the client).
- Clients read and write through the server's buffered connection instead of
  asyncio streams.
- `WebSocketH2Session(client, stream_id, reader)` takes the stream's
  `HTTP2StreamReader` (from `HTTP2Client.attach_stream_reader`) instead of a
  frame queue.

### Removed

- From `blackbull.mqtt.messages`: `extract_packet_type`, `extract_flags`,
  `PublishFlags`, `decode_publish_flags`, `PROPERTY_IDENTIFIERS`,
  `PropertyInfo`, `get_property_info` and `decode_properties`'s `offset`.
  `decode_packet` reads the fixed header; `PropertyId` names each property.
- `blackbull.client.ResponderFactory` and `blackbull.server.response`. One
  HTTP/2 core, `blackbull.server.http2_connection.HTTP2Connection`, answers
  control frames for the server and the client.
- `HTTP2Client.initial_window_size`. The window the server announces is
  applied by the shared HTTP/2 core.
- `AsyncioReader`, `PrefixReader` and `HTTP2WSReader`. `AbstractReader` no
  longer reads lines byte by byte: `readuntil` and `read_head` raise
  `NotImplementedError` except on `BufferReader`.

## [0.81.0] — 2026-10-05

### Changed

- Response header and trailer names are lowercase on HTTP/1.1, HTTP/2 and
  external-ASGI events. Applications must treat field names case-insensitively.
- HTTP/2 request methods must be tokens and schemes must be valid URI schemes.
  Empty or malformed values receive `RST_STREAM(PROTOCOL_ERROR)`; schemes
  reach the application lowercase, including the HTTPS-to-WSS mapping.
- Malformed HTTP/2 request trailers now reset their stream with
  `PROTOCOL_ERROR` instead of allowing the request to complete.
- HTTP/2 client responses require informational heads, one valid final head,
  its body, and optional trailers in that order. Invalid status, body framing
  or Content-Length raises `ProtocolError` and resets only that stream.
- **HTTP/2 client migration:** `res.headers` contains final-head fields only;
  read trailing fields from `res.trailers`, including gRPC's `grpc-status`.
  Informational heads are discarded. Content-Length on a bodyless response
  remains metadata.
- **HTTP/1.1 client migration:** caller framing must agree with the body.
  Conflicting or invalid Content-Length and unsupported Transfer-Encoding
  raise `ProtocolError` instead of `ValueError`. A stream with a declared
  length is sent raw and checked against that total. Use Content-Encoding for
  a content coding. `prepare()` is internal; its third result is now the
  declared length rather than a chunked flag.
- Transfer-Encoding parsing shares one grammar across server and client.
  Malformed lists receive 400 at the server; unsupported codings receive 501.
  Parametered `chunked` counts when detecting non-final or duplicate chunked,
  both 400, but bare `chunked` remains the only implemented server form.
- **HTTP/2 client deadline migration:** `BB_CLIENT_HEAD_TIMEOUT` now bounds
  the wait from a fully sent request to its final response head, default
  30 seconds. Interim heads do not reset it. Set `0` for intentional waits
  beyond that budget. A breach resets that stream with CANCEL; other streams
  survive. Caller cancellation removes the stream's deadline.
- Client-owned write and WebSocket size bounds were added; the configured
  minimum response-body rate also applies to HTTP/2 streams.
- HTTP/2 server push honors peer SETTINGS_ENABLE_PUSH at dispatch and send
  time. Late pushes are dropped if the peer disabled them.
- A single-worker shutdown hook failure exits 1; a master's failed worker
  cleanup exits non-zero. TestClient and NativeClient raise a shutdown failure
  unless the context block is already raising.
- SIGTERM drains single-worker requests for up to BB_WORKER_DRAIN_TIMEOUT and
  runs shutdown hooks. The application's previous signal handler is restored
  and invoked afterwards. Server.stop() and SIGTERM also end lifespan startup.
- Server.shutdown() without startup raises RuntimeError. A lifespan task dying
  after startup acknowledgement is reported immediately; serving continues.
- TLS handshakes count toward BB_MAX_CONNECTIONS from accept and are closed
  by Server.stop(). BB_HEADER_TIMEOUT bounds TLS on HTTP and port-bound
  protocols. Auto connection caps also reserve already-open descriptors.
- A listener whose event loop cannot register it now fails startup. On Linux,
  a full AF_UNIX accept queue at startup produces a socket_backlog warning.
- **Removed** BlackBull.certfile and BlackBull.keyfile, which always returned
  None. Configure TLS through run(), AppConfig, environment, CLI or TOML; read
  the configured certificate path in blackbull.config's startup log.
- HTTP2WSReader and the client-side HTTP/2 WebSocket reader reject readuntil
  and read_head with NotImplementedError; these payload readers have no lines.
- HTTP/2 frame objects compare by identity and are hashable.
- SendBytes aliases under blackbull.client and blackbull.fault_injection, and
  fault_injection.H2CSendBytes, warn and leave import-star surfaces. Use
  client.SendRawBytes or fault_injection.H1CSendRawBytes/H2CSendRawBytes;
  bare fault_injection.SendRawBytes is the HTTP/2 server step. Removal is
  no earlier than 2027-08-19.

### Security and fixes

- WebSocket-over-HTTP/2 shares its HTTP2Client's HPACK context, preventing
  cross-stream header corruption when ordinary requests use that connection.
  Direct WebSocketH2Session construction drops its factory argument;
  WebSocketH2Client.connect() is unchanged.
- Raw HTTP/2 queues admit only DATA, RST_STREAM and HEADERS. Other frames keep
  their protocol handling, including refusal of forbidden PUSH_PROMISE,
  without consuming WebSocket queue slots or breaking its handshake.
- Direct Headers/PushPromise frame construction requires the connection's
  HPACK encoder/decoder. Use FrameFactory.create rather than inventing a
  codec per frame; missing codecs now raise even under python -O.
- After HTTP2Client context exit, requests, raw-stream registration, reads,
  writes, scenarios and re-entry raise ConnectionError identifying local
  closure. unregister_raw_stream remains usable for teardown.
- Precompressed static symlinks escaping the served root receive 400.
  Compression and static variants honor repeated Accept-Encoding fields,
  wildcard acceptance and q=0; malformed parameters refuse the named coding.
- Connection-cap refusals no longer exhaust descriptors under bursts,
  including uvloop; HTTP peers receive best-effort 503.
- HTTP/1.1 request handling, HTTP/2 field validation and precompressed static
  selection avoid repeated boundary work.

### Documentation

- Generated environment and CLI defaults match shipped Settings. The API
  reference includes previously hidden entries and corrects obsolete pointers.
- Client buffered responses can need about twice their body cap in peak memory,
  plus headers, Python overhead and concurrent responses. The HTTP/1.1
  stream() alternative omits status, headers and the total-body cap; there is
  no HTTP/2 streaming response-body API. Client body-size and rate caps default
  off; configure them for the workload.
- Warm-up before fork and its budget are documented in the Workers guide.

## [0.80.0] — 2026-08-29

### Changed

- **A worker now drains on `SIGTERM` instead of dying where it stands.**  A
  request in flight when the signal arrived was dropped — the client saw the
  connection close with no response — because the worker restored `SIG_DFL`.
  That was not carelessness: the inherited handler did not stop the asyncio
  loop, so terminating the process was the only thing that worked, and the
  master's `shutdown_timeout` was a wait rather than a drain.

  The worker installs a loop signal handler instead.  It closes the listeners,
  stops accepting, and lets the connections it already accepted finish, for up
  to **8 seconds** — inside the master's 10-second budget, so the wait ends in
  the worker's own cancel rather than in a `SIGKILL`.  Nothing in flight is
  cancelled while the budget lasts, because a cancelled handler is a client
  holding a half-written response.

  `--reload` uses the same path, so a code change now recycles workers by
  draining them rather than by killing them.

  No documented behaviour changed — `docs/` never promised in-flight
  completion, and now states the contract in
  `docs/deployment/workers.md#shutdown`.

### Added

- **A deployment states the sockets it wants.**  `Server` bound one HTTP
  listener — `self.port`, singular — and held one server-wide `ssl_context`
  that applied to it.  A deployment needing cleartext and TLS at once could not
  say so, and ran one process per port to get there.

  ```python
  from blackbull import BlackBull, Listener, Tcp

  app.run(listeners=[
      Listener(Tcp(8080)),                 # cleartext: h1 / h2c / WebSocket
      Listener(Tcp(8443), tls=ctx),        # TLS: ALPN picks h2 or http/1.1
      Listener(Tcp(1883), speaks='mqtt'),  # one owner, by default
  ], workers=4)
  ```

  Every listener is served by every worker unless it says otherwise, and TLS
  belongs to the listener that terminates it — so two ports can present
  different certificates, and configuring one no longer silently converts a
  port to HTTPS.  `app.run(port=8000)` is unchanged: it builds one listener
  and nothing else moves.  See `docs/guide/listeners.md`.

- **`raw_handler(..., stateful=True)`** — whether an exchange depends on what
  an earlier one left behind, true by default.  A stateful protocol is served
  by one worker, so with `workers > 1` it is reached on its own port only; the
  shared port would answer from whichever worker accepted.  One with *no*
  dedicated port cannot be given an owner at all and is now refused before the
  workers fork, naming the three ways out.  Pass `stateful=False` for a
  protocol that keeps nothing between exchanges.

### Fixed

- **A port-bound protocol is bound however the HTTP listener was said.**
  `open_socket` had four paths that each returned as soon as they had set the
  HTTP sockets, and the protocol-socket bind was appended to the last one.  A
  Unix-socket deployment, a socket-activated one, and **every process after an
  auto-reload** therefore had no broker — the reload handoff carries the HTTP
  descriptors only.  No warning, no test.

- Workers close listener descriptors they do not own, including the single-owner broker listener.

- **A stream's coroutine is built past the two places it may never reach**,
  removing the `coroutine 'StreamActor.run' was never awaited` warning (EC2
  count 4 → 0 across sixteen profiles).

- The `AttributeError: 'NoneType' object has no attribute 'close'` that
  survived the v0.78.1 log work is **not BlackBull's** — a CPython defect in
  `selector_events.py`, reproduced deterministically on 3.12, 3.13 and 3.14 and
  reported upstream as [gh-156512](https://github.com/python/cpython/issues/156512).

## [0.79.0] — 2026-08-28

### Added

- **`app.drain_events(timeout=)`** — wait for fire-and-forget `@app.on`
  observers instead of sleeping.  Two of the three hook kinds were already
  assertable (`@app.intercept` and `@app.on(..., blocking=True)` are awaited
  before a request returns); the third is detached on purpose, so asserting
  its side-effect straight after a request raced it.

  Returns `False` if the timeout expired with work outstanding, and
  **cancels nothing** — a helper that cancelled the work it was asked to
  observe would destroy the effect the test exists to see.  It drains to
  quiescence rather than to a snapshot: an observer may itself emit, and
  what that spawns is waited for too.

### Fixed

- **A cached streaming response was sent twice.**  The cache middleware holds
  the header arm until the body completes so it can attach an ETag; a
  streaming response has no completion to wait for, so it switches to
  pass-through — and the switch flushed what it held without clearing it.  The
  terminal chunk flushed the same buffer again: two `http.response.start`
  events on HTTP/1.1, a duplicated body on HTTP/2.  Three chunks of
  `aa`/`bb`/`cc` arrived as `aaaabbcc`.  Middle chunks were withheld as well,
  and the stream was accumulated for caching, which the docstring says does
  not happen.

- **A non-ASCII `Host` header closed the connection with no reply.**  Neither
  check in front of `_parse_host_header` excluded a high byte, so decoding
  raised where nothing was ready to answer.  It is now a `400`, and the
  header parser decodes with `errors='replace'` so the value cannot take the
  connection down on the way to being rejected.

- **A self-referencing dataclass never terminated OpenAPI schema
  generation.**  `_type_to_schema` recursed into `_dataclass_to_schema` and
  back with no record of what was already being walked.  One self-reference
  produced a 53,753-byte, 1000-deep schema — stopping only because a
  `RecursionError` inside `get_type_hints` was swallowed by a bare `except
  Exception`.  Two self-references branch `2^depth` and had no such accident.
  A `frozenset` of types under expansion is now threaded through every
  recursive call.  Node: 53,753 → 164 bytes; tree: hung → 225 bytes.

- **Object-form WebSockets broke under an external ASGI host.**  The
  native→ASGI boundary expanded `NativeResponse` but passed `NativeWSMessage`
  straight through, so what `WebSocket.accept()` / `.send()` emitted reached
  uvicorn as an object where it subscripts `event['type']`.  Both edges (the
  external host and a `scope`-declared middleware) now share one expansion, so
  a native message cannot be handled at one and forgotten at the other.

- **The bare-`yield` provider warning fired on providers that were correct.**
  The check counted every statement *later in the file* rather than every
  statement *reachable* after the yield, so a provider that degrades
  gracefully — `yield None` then `return`, with the real acquisition and its
  `finally` further down — was reported as leaking.  It is judged per
  execution path now; a genuine cleanup-after-bare-`yield` is still caught.

- **Shutdown abandoned observers that observers spawned.**  The dispatcher's
  shutdown drain waited on one snapshot of the pending set, so an observer
  that itself emits — close the session, then emit an audit record, the shape
  `docs/guide/events.md` documents — had its second generation left running
  while the drain reported success.  Silently: the overrun `WARNING` only
  covers tasks that were in the snapshot.  It drains to quiescence now, as
  `drain_events()` already did.  `observer_shutdown_timeout` remains the
  ceiling.

### Changed

- **MQTT QoS 3 is rejected instead of delivered.**  QoS is a two-bit field,
  so it can hold 3, and the codec returned whatever the mask produced.  MQTT 5
  §3.3.1-4 makes both bits set a Malformed Packet.  Nothing downstream caught
  it: the broker acknowledges QoS 1 and 2 only, so a QoS-3 PUBLISH was routed
  to subscribers and retained **with no acknowledgement at all** — delivered,
  and invisible to the publisher.  It is now rejected in the codec and again
  in the broker, with DISCONNECT `0x81` (Malformed Packet) then close, per
  §4.13.

  **This is a behaviour change.**  A client that sent QoS 3 and had it
  delivered will now be disconnected.

- **HTTP/2 pseudo-header and frame-type lookups no longer go through the
  enum metaclass.**  `EnumClass(value)` is not a constructor — members are
  singletons, and the call is a value lookup routed through
  `EnumType.__call__` → `Enum.__new__`, two Python frames to perform one
  dict lookup.  Module-level maps do the same lookup directly.

  Two structural improvements came with it, and they matter more than the
  instructions: `_KNOWN_PSEUDO` held the same six names as `PseudoHeaders`
  in a second representation, so membership was checked twice with a `str`
  allocated to feed the second check — retired.  And an unknown frame type
  is a *specified normal outcome* (RFC 9113 §5.5 requires ignoring it), not
  an exception; `.get()` returning `None` says so.

## [0.78.1] — 2026-08-27

### Fixed

- **A dead connection was rediscovered once per HTTP/2 stream.**  The sender
  records "the peer is gone" in per-sender state, but it is a property of the
  *connection*: HTTP/2 builds one sender per stream over one shared writer, so
  every open stream learned it the only way a sender could — by writing into
  the dead socket.  asyncio drops those writes silently and logs a warning for
  each one past its threshold of five, so the cost showed up as log volume
  rather than as an error.

- **A client that reset mid-upload printed a full traceback.**  The read path
  surfaces the OS `ConnectionResetError` when the reset lands while a handler
  is inside `conn.stream()`.  It reached the generic handler and was logged at
  ERROR with a stack — 307 times in one sixteen-profile run — for something
  that is a client's ordinary prerogative.  It is now treated as the client
  disconnect it is, alongside `ClientDisconnected`: recorded for
  `after_handler`, logged at DEBUG, nothing sent.  The exception is still
  raised into the handler, so a truncated body is never mistaken for a
  complete one.

- **A TLS half-close claimed something asyncio would ignore.**
  `eof_received()` returned `True` unconditionally, which keeps the write half
  open after a peer half-closes — what a cleartext client doing
  `shutdown(SHUT_WR)` while awaiting its response needs.  TLS cannot offer it:
  asyncio's SSL protocol closes on EOF whatever the app protocol returns, and
  logs a warning for each ignored claim — **3,425** in a sixteen-profile run.
  The protocol now answers what the transport can honour.  Cleartext behaviour
  is unchanged.

- **A stream that lost the spawn race left an orphaned coroutine.**  A HEADERS
  frame arriving in the same turn the peer went away found the connection's
  TaskGroup already winding down; `StreamActor.run()` had been built before
  `create_task` could refuse it, so Python reported "coroutine
  'StreamActor.run' was never awaited" whenever the GC reached it — naming a
  stream unrelated to wherever the line landed.  The coroutine is closed on
  that path now.

  No public API changes.

## [0.78.0] — 2026-08-20

### Added

- **The fault-injection grid is symmetric on both axes.**  Sprint 108
  filled the last cell and then drove all four at counterparts that are
  not BlackBull — nginx, `httpx`, `curl`, `h2`.  Every cell ran.  The
  *result* objects did not match: the broken-**server** cells could assert
  what the peer did (`ExpectRequest` / `ExpectClientFrame` and an
  `expectations` log), and the broken-**client** cells had a single
  `response` slot.

  So an HTTP/2 client scenario could send an illegal frame and could not
  observe the `GOAWAY` it drew — `ReadResponse` reads one frame, the first
  frame a correct server sends is its handshake SETTINGS, and the verdict
  sits further down a stream whose depth varies by peer.  That cell could
  answer *did the server survive?* and not *what did the server decide?*

  The four cells now run one scheme.  `WaitFor…` filters, reading past
  what does not match and counting the skips; `Expect…` guards, reading
  exactly one message and recording `(match, matched)` either way:

  | | HTTP/1.1 | HTTP/2 |
  |---|---|---|
  | breaking client waits | `WaitForResponse` | `WaitForServerFrame` |
  | breaking client asserts | `ExpectResponse` | `ExpectServerFrame` |
  | breaking server waits | `WaitForRequest` | `WaitForClientFrame` |
  | breaking server asserts | `ExpectRequest` | `ExpectClientFrame` |

  Both client results gained `received` (every read, in order — `response`
  still means the most recent, so existing scenarios are untouched),
  `server_bytes_received`, `expectations`, `wait_skipped` and
  `wait_timed_out`, matching the server-side names exactly.
  `frame_matches` gained `error_code`, which is what turns "a GOAWAY
  arrived" into "the peer rejected this for *that* reason".

- **`HalfClose`, in all four vocabularies** — shut down the sending
  direction only and keep reading.  Every cell shipped `Abort` (RST) and,
  on the server side, `CloseGracefully` (a full close); neither is a
  half-close.  A peer that sends FIN and keeps reading has finished its
  request and is waiting for the answer — the ordinary end of a
  non-keep-alive exchange, and a distinct path on the receiving side,
  because a reset discards buffered data and a FIN does not.  A test
  reaching for `Abort` to stand in for it tests reset handling and reports
  a pass.

  `half_closed` on all four results records whether the transport actually
  accepted it.  TLS has no half-close, so a scenario that assumed one
  would otherwise pass while exercising the keep-alive path.

- **A named catalogue for every cell.**  The HTTP/1.1 client cell had
  none — it was reachable only through the atheris and Hypothesis
  harnesses, which generate inputs rather than name them.  Fourteen cases
  ship in `blackbull.fault_injection.catalogue.h1_client`, drawn from RFC
  9112's framing rules and the request-smuggling literature.
  `catalogue.CATALOGUES` keys all four cells by protocol **and** role
  (`h1_client`, `h1_server`, `h2_client`, `h2_server`), so a suite can
  sweep the toolkit without remembering four module paths.

- **`blackbull.testing.grpc.GrpcTestServer`** — an app-facing seam for
  testing your own gRPC servicers.  All four RPC shapes shipped and
  `grpc.md` had no testing section, so the path an application developer
  found was `grpcio`.  The framework's own gRPC tests have always driven a
  real h2c socket with `HTTP2Client`, for a reason worth stating in the docs
  rather than rediscovering: every gRPC response reports its status in
  **trailing headers**, success and error alike, so an ASGI transport
  without `http.response.trailers` support never observes the call finish —
  which is why `TestClient` cannot test gRPC at all.  `GrpcTestServer` wraps
  the boilerplate those tests repeat and hands back a `GrpcReply` with the
  trailers already read out.

  **Not a client.**  BlackBull ships a gRPC server and no gRPC client, and
  this does not change that: it is a test environment, and `.port` is public
  so `grpcio` can drive the same server if you would rather assert against
  the client your users will use.

- **`HTTP2Client.execute_scenario`** — the fault-injection grid's last cell.
  `HTTP1Client` had a scenario executor and `HTTP2Client` did not, so an
  HTTP/2 client-side scenario could only be written as procedural code
  against a raw socket.  The vocabulary mirrors the HTTP/1.1 client side
  (`SendBytes`, `ReadResponse`, `Sleep`, `Abort`, and `ScenarioResult`'s
  field names) and adds the two steps HTTP/1.1 has no use for: `SendPreface`,
  because HTTP/1.1 has no connection preface and a client scenario may want
  to delay, split or withhold it; and `SendFrame`, because HTTP/2 is framed —
  its `declared_length` sets the header's length independently of the
  payload, which is the direct way to say "the peer lied about how much is
  coming".  Eleven named cases ship in
  `blackbull.fault_injection.catalogue.h2_client`, drawn from the HTTP/2 rows
  of the project's own attack-surface work so the names line up with the
  defences that answer them.

- **`H1FaultServer`** — a deliberately misbehaving HTTP/1.1 server, for
  testing your own HTTP/1.1 client.  The toolkit documented "two directions
  are supported" and that was true, but each protocol had only **one** and
  they were opposite ones: HTTP/1.1 had the broken *client*, HTTP/2 the broken
  *server*.  A reader who took it as "both directions on both protocols" was
  wrong and nothing corrected them.  Scenarios are typed steps —
  `WaitForRequest`, `SendRawBytes` (with an optional per-byte interval),
  `Sleep`, `Abort`, `CloseConnection` — and nine named cases ship in
  `blackbull.fault_injection.catalogue.h1`: a `Content-Length` that overstates
  or understates the body, two that disagree, a chunked body that stops
  mid-chunk or never terminates, a status line trickled a byte at a time,
  headers that never end, a connection reset without a response, and a server
  that simply never answers.

  It carries the same two safety locks as `H2FaultServer` — it refuses to run
  in a production context, and refuses a non-loopback bind without
  `allow_remote=True`.

  **It assembles its own bytes.**  There is no typed `SendResponse` step and
  nothing imports the production send path, because a fault server built on
  the production serialiser cannot emit a fault that serialiser has — the one
  bug class it would be least able to find is the one in the code it shares.
  The HTTP/2 half already worked this way; the rule is now tested rather than
  implied.

### Changed

- **The two fault-injection result objects report the same things by the same
  names.**  `ScenarioH1ServerResult` had invented `completed`, `bytes_sent`
  and `elapsed` where `ScenarioH2Result` already had `steps_completed`,
  `server_bytes_sent` and `elapsed_s`; nothing was wrong with either set, and
  having both was the defect.  The HTTP/1.1 result also gains `exception`,
  `terminated` and `client_bytes_received`, all protocol-neutral and all
  already on the HTTP/2 side, and `ScenarioH2` gains the `name` its HTTP/1.1
  counterpart had.  Only `request_head` is now asymmetric, because HTTP/2 has
  no single head to capture.

- **The four fault-injection scenario vocabularies are consistent, and the
  sweep that checked it is kept as a test.**  Sprints 107 and 108 ship
  together so the question could be asked once, about a finished grid: is the
  notation unified, and can each protocol's own faults be expressed?  Running
  it found six things nothing inside the code was going to surface.

  - **`SendRawBytes` is now the name on all four.**  The escape hatch was
    `SendBytes` on the client halves and `SendRawBytes` on the server halves —
    the same two fields, split by role rather than by anything a reader could
    predict.  `SendBytes` keeps working and is **deprecated**: removal no
    earlier than **2027-08-19**, and at an arbitrary time after that.
  - **`SendFrame` can lie about its length on both HTTP/2 halves.**  The
    client half had `declared_length` from the start; the server half could
    not express the same fault.  Old usage is unchanged.
  - **Every scenario carries a `name`.**  Three of four already did.

  The gap the sweep found in `WaitForRequest` is closed too — see the next
  entry.  What remains open is CONNECT tunnelling on the HTTP/2 client side,
  which is unmodelled.

- **`match` on the request-waiting steps, as two steps rather than one.**
  `WaitForRequest` had no `match` grammar where `WaitForClientFrame` does,
  and porting it literally would have changed what the word means: on
  HTTP/2 the executor skips non-matching frames and keeps waiting, which is
  harmless because streams are independent.  HTTP/1.1 responses are
  positional (RFC 9112 §9.3), so a skipped head is a request the scenario
  can never answer — everything after it is off by one.

  - **`WaitForRequest(match=...)`** filters a pipeline: read heads until one
    matches, skipping the rest, so a scenario can answer the GET normally
    and break on the POST.  Skips land on `wait_skipped`, because they
    desync the connection and that must be read from the result rather than
    deduced.
  - **`ExpectRequest(match=...)`** is a guard: one head, nothing skipped,
    and the verdict recorded on `expectations`.  A scenario staging a fault
    against `Expect: 100-continue` is testing nothing if the client never
    sent it, and without this the run looks like a pass.

  Both halves gained the same pair — `ExpectClientFrame` on HTTP/2 — and
  both results report `wait_skipped` and `expectations` under one name.  The
  grammar (`method`, `target`, `version`, `header`, `header_absent`) **fails
  closed on an unrecognised key**, as `frame_matches` already did: a typo in
  a scenario is a bug, and silently matching on a key nobody reads hides it.

- **Typed steps for the faults that previously needed hand-built bytes.**
  `SendHeaders` (HTTP/2) builds a header block with HPACK — so a
  pseudo-header out of order, a connection-specific header, or a block HPACK
  itself would not produce (`raw_block`) stop being hex literals.
  `SendStatusLine`, `SendHeader` (with `fold=` for obs-fold), `SendChunk`
  (with `declared_size=`, the HTTP/1.1 twin of `declared_length`),
  `EndHeaders` and `EndChunkedBody` do the same for HTTP/1.1 framing.

- **An HTTP/2 scenario containing a PING can be read back.**  `Ping` is the
  one frame class whose constructor requires `data`, and the JSON
  deserialiser did not pass it — so a scenario that serialised cleanly raised
  `TypeError` on the way back.  Present since the serialiser was written;
  found by the sweep rather than by use.

- **The three fault-injection scenario vocabularies are exported
  role-qualified.**  HTTP/1.1 client-side, HTTP/1.1 server-side and HTTP/2
  server-side share step names because they describe the same shapes of
  misbehaviour, and a bare `SendRawBytes` from the package resolved to
  HTTP/2's — so handing one to an `H1FaultServer` raised *unknown scenario
  step*.  The package now exports `H1S…` for the HTTP/1.1 server half and
  keeps `H2…` for HTTP/2; the submodules still offer the unprefixed names.
  Four further asymmetries went with it: the close step is `CloseGracefully`
  on both halves (it was `CloseConnection` on one), `ScenarioH1Server` gains
  the JSON round-trip `ScenarioH2` already had, `H2FaultServer` exposes the
  public `host` / `port` that `H1FaultServer` does, and both catalogues are
  reachable the same way (`CATALOGUE_H1` / `CATALOGUE_H2`, with `CATALOGUE`
  unchanged).  `ScenarioH1Server.steps` is a tuple, as `ScenarioH2.steps`
  always was.

- **The two fault-injection examples are one.**
  `examples/scenario_h1_fault_injection.py` and
  `examples/scenario_h2_fault_injection.py` are replaced by
  `examples/fault_injection.py`, organised by grid cell: a broken client
  against a real server (A), a broken server against real clients (B — all
  nine HTTP/1.1 cases driven **twice**, once with BlackBull's client and once
  with `httpx`), a broken HTTP/2 server against `httpx` (C), what is not
  implemented and why (D), and the same scenarios as replayable JSON (E).
  Both old files' content is carried over.  One file per cell would have meant
  four, and the next cell five.

- **The fault-injection documentation states its reach as a grid**, not a
  count.  Which cell you need depends on which side you are testing, and the
  page now says where the toolkit stops: gRPC has no fault injection of its
  own (it gets transport-layer misbehaviour because it rides HTTP/2, but
  gRPC-specific faults cannot be expressed), MQTT has none and is not planned
  to, WebSocket has none in either direction.

  Three claims elsewhere were corrected to match.  `translation-hub.md` — a
  page about MQTT ⇄ gRPC ⇄ REST — said every protocol conversation is
  observable with the same event API *and fault-injection tooling*; the first
  half is true on every protocol and the second is not.  `why-blackbull.md`
  offered "differential oracles against a reference implementation" inside an
  HTTP/2 paragraph while the oracle is HTTP/1.1-only.  `README.md` described
  the catalogue as HTTP/2's alone.

### Fixed

- **The HTTP/1.1 client's JSON codec dropped the scenario name.**  It had
  no `HEADER` line, the convention the other three vocabularies share, so
  a named catalogue case came back anonymous from a round trip.  Files
  written without one still parse.

- **An HTTP/2 client scenario now owns the wire**, via a required
  `HTTP2Client(..., scenario_mode=True)`.  `HTTP2Client` sends the connection
  preface and a SETTINGS frame as soon as it connects, so a scenario's
  `SendPreface` was the *second* preface on the wire and every byte after it
  was unparseable to a strict peer — the fault never reached the code meant
  to judge it.  `scenario_mode` makes `_start` the no-op its HTTP/1.1 twin
  already is (HTTP/1.1 has nothing to send on connect, so that half was never
  affected), and also removes a latent race in which `ReadResponse` and the
  receive loop both read the same socket.

  `execute_scenario` validates ownership before writing a byte, so the
  collision now raises instead of going out as garbage.

  Found by pointing the cell at something that is not BlackBull: a reference
  server built on `h2`, cross-checked against nginx.  `settings_ack_with_payload`
  had been reporting success against both; delivered intact it draws
  `GOAWAY(FRAME_SIZE_ERROR)` from each.

## [0.77.2] — 2026-08-19

### Fixed

Seven defects in the bundled clients (`blackbull.client`), each verified
present before the fix.  The attack-surface map covers BlackBull as the
*listening* party; these are the connecting direction, where the peer is the
server and a misbehaving one turns into a client-side failure worse than the
disconnect itself.

- **HTTP/2 GOAWAY failed streams the server said it had processed.**
  `last_stream_id` was read from the frame's own stream identifier, which
  RFC 9113 §6.8 fixes at 0; the field is the first four payload bytes.  Every
  pending stream therefore compared as unprocessed, so a *graceful* shutdown
  failed responses the peer had just promised to complete — the opposite of
  what GOAWAY communicates.
- **DATA for an unknown HTTP/2 stream leaked the connection window.**  The
  frame was dropped without returning flow-control credit.  The connection
  window is shared by every stream (§6.9), so each such frame shrank it
  permanently, and at zero every response body stalls in the peer's writer.
  A stream that closes while its DATA is in flight is ordinary, not hostile.
- **`HTTP2Client.request()` hung forever after the peer disconnected.**  Only
  a GOAWAY marked the connection dead, so a peer that simply vanished left the
  next request awaiting a future with no remaining resolver.  `HTTP1Client`
  raises `ConnectionError` here; the two clients no longer disagree.
- **A failed send leaked its pending future.**  The entry stayed in the
  response map until GOAWAY or `__aexit__`, growing once per failure.
- **A half-delivered HTTP/2 frame parked the connection.**  Waiting for a
  frame to *begin* is still unbounded — server streaming and long-polling both
  require it — but once nine header bytes declare a payload length, the
  remainder is bounded (30 s) and a peer that stops mid-frame is treated as
  gone.  The client-side twin of the server's `BB_HEADER_TIMEOUT`.
- **An HTTP/1.1 response could declare two different lengths.**  Only the
  first `Content-Length` was read.  Repeated and comma-combined values are now
  collapsed and a conflict refused, matching the rule the server already
  applies to requests — believing the wrong one makes the surplus octets the
  next keep-alive response's status line.
- **`stream()` did not stream a `Content-Length` body.**  One `readexactly`
  returned the whole body as a single chunk, so the memory bound streaming
  exists to provide was absent on exactly the path that asked for it.  It now
  yields in slices, as the chunked path always did.

## [0.77.1] — 2026-08-18

### Added

- **`BB_WS_IDLE_TIMEOUT`** (default `300.0`) and **`BB_WS_PONG_TIMEOUT`**
  (default `30.0`) — a WebSocket connection now has a bound on how long a
  silent peer may hold it.  HTTP/1.1 closes an idle keep-alive connection and
  HTTP/2 probes a silent peer with a PING; WebSocket did neither, so a peer
  that completed the handshake and then said nothing held its connection, its
  actor task and its buffers for the life of the process.  After the idle
  bound the server sends a PING (RFC 6455 §5.5.2); if nothing arrives within
  the pong bound it closes with **1001 (Going Away)** — nothing was violated,
  so the code says so.  **Any inbound frame counts as the answer**, not only a
  PONG: a peer that is talking to us is demonstrably alive, and requiring the
  specific reply would close a connection that is merely busy.  Both defaults
  match `BB_H2_IDLE_TIMEOUT` / `BB_H2_PING_TIMEOUT` because the question is
  the same one — an idle connection is legitimate on both protocols, so
  neither can reap on idleness alone.  `0` disables the probe.

  **Server-side only.**  The bundled clients under `blackbull.client` share
  the same read implementation but do not probe: the bound exists to stop an
  untrusted peer holding a *server* connection, which is not a question a
  client has about a server it chose to connect to.

  The receive path pays one integer increment for this, not a clock read —
  the arrival counter is turned into a time once per idle connection per
  scanner tick, in the callback that was already running.

## [0.77.0] — 2026-08-18

### Added

- **`BB_BODY_CHUNK_MAX`** (default `524288`) — per-read bound for a
  `Content-Length` request body.  Reads are up-to-n and transport-paced: each
  returns whatever the peer has delivered so far, up to this cap, instead of
  waiting to fill a fixed slice.  A slow peer yields small slices (no read is
  ever a latency commitment `BB_BODY_TIMEOUT` might not deliver); a fast one
  earns fewer, larger ones.  `BB_BODY_CHUNK_SIZE` now applies only to the
  chunked-transfer path.
- **`BB_MAX_BODY_SIZE`** (default `31457280`, 30 MiB) — total request-body
  ceiling, enforced on HTTP/1.1 and HTTP/2 alike.  A declared `Content-Length`
  over the cap is refused at head time, before a body octet is read; an
  undeclared or chunked body is refused the moment the running total passes it.
  HTTP/1.1 answers **413 Content Too Large** and closes the connection (the
  refused octets are still arriving, so keep-alive would parse them as the next
  request); HTTP/2 answers 413 + `RST_STREAM(NO_ERROR)` before dispatch, or
  `RST_STREAM(ENHANCE_YOUR_CALM)` mid-stream, and keeps the connection.  The
  30 MiB default is the same class as Kestrel's `MaxRequestBodySize`
  (30,000,000 bytes = 28.6 MiB); `0` disables the cap.
  **This is a behaviour change**: a request body over 30 MiB is now rejected by
  the server unless the cap is raised.
- **`BB_MIN_BODY_RATE`** (default `240.0` B/s) and **`BB_MIN_BODY_RATE_GRACE`**
  (default `5.0` s) — minimum sustained body-delivery rate, the anti-trickle
  defence transport-paced reads made necessary: an up-to-n read returns on any
  arrival, so `BB_BODY_TIMEOUT` alone degrades to "send *something* every 30 s",
  which a one-byte drip satisfies indefinitely.  Below the rate, past the grace
  period, the request is abandoned.  Matches Kestrel's
  `MinRequestBodyDataRate`; `0` disables.  What the rate is measured against
  differs by protocol on purpose — HTTP/1.1 counts only time spent waiting on
  the transport (so a slow handler is never mistaken for a slow peer), HTTP/2
  counts wall clock but exempts a peer our own closed inbound window
  back-pressured.
- **`BB_WS_MAX_MESSAGE_SIZE`** (default `16777216`, 16 MiB) — bounds a
  WebSocket message *as the application receives it*: after fragment
  reassembly and after `permessage-deflate` inflation.  `BB_WS_MAX_FRAME_PAYLOAD`
  bounds a frame on the wire, not its inflated size or the sum of fragments.
  Over the bound closes with **1009 Message Too Big** (RFC 6455 §7.4.1) and
  logs a `ws_max_message_size` cap hit.  `0` disables.  The default admits the
  largest message the Autobahn suite sends, so conformance passes unconfigured;
  applications that do not serve huge messages should lower it.
  **This is a behaviour change**: a WebSocket message over 16 MiB now closes
  the connection unless the bound is raised.
- **MQTT resource bounds** — the broker now answers the three questions every
  other protocol here already answered, and **advertises** each answer in
  CONNACK where MQTT 5 has a property for it, so a conforming client never
  meets the enforcement path:
    - **`BB_MQTT_MAX_PACKET_SIZE`** (default `1048576`, 1 MiB), advertised as
      `Maximum Packet Size` (§3.2.2.3.6).  Judged from the declared Remaining
      Length as soon as the fixed header is readable — MQTT 5 permits a peer to
      declare 268,435,455 bytes and dribble them, so the payload is refused
      unread.  Over the cap: `DISCONNECT` **0x95 Packet Too Large**, connection
      closed.
    - **`BB_MQTT_RECEIVE_MAXIMUM`** (default `64`), advertised as
      `Receive Maximum` (§3.2.2.3.3).
    - **`BB_MQTT_MAX_QUEUED_MESSAGES`** (default `1000`) — per-session bound on
      QoS>0 messages held while the *client's* Receive Maximum window is full.
      The client's `receive_maximum` was decoded but never honoured, so a
      subscriber that never acknowledged made the broker hold every matching
      message for the life of its session.  At the bound the newest message is
      refused and the oldest kept.
    - **`BB_MQTT_MAX_RETAINED`** (default `10000`) — retained messages are
      permanent by design, so the store needed a total.  At the cap a retained
      publish to a *new* topic is refused; updating and deleting an
      already-retained topic always work.
  **This is a behaviour change** for a broker exposed to peers that send
  packets over 1 MiB, retain more than 10,000 topics, or rely on an unbounded
  offline backlog.
- **HTTP/2 now has a time axis.**  `HTTP2Actor` previously held no deadline of
  any kind: a peer could open a header block and dribble CONTINUATION forever,
  complete the preface and go silent, or request a large response and never
  open its flow-control window — each holding a connection, its actor task and
  its buffers indefinitely, at no cost to itself.  Three bounds, reusing
  HTTP/1.1's knobs rather than inventing HTTP/2 vocabulary:
    - **`BB_HEADER_TIMEOUT`** now also bounds an HTTP/2 header block opened
      without END_HEADERS.  Answered with `GOAWAY(ENHANCE_YOUR_CALM)` rather
      than a stream reset, because HPACK state is connection-wide: a block
      whose bytes never arrived leaves the decoder unable to read any later one.
    - **`BB_WRITE_TIMEOUT`** now also bounds waiting for `WINDOW_UPDATE` (the
      *data dribble* shape of CVE-2019-9511).  The stream gives up with
      `RST_STREAM(CANCEL)` instead of parking its task forever.
    - **`BB_H2_IDLE_TIMEOUT`** (default `300.0`) and **`BB_H2_PING_TIMEOUT`**
      (default `30.0`) — a silent connection is *probed* with a PING, not
      reaped.  Idle HTTP/2 connections are normal (a browser holds one across a
      page's lifetime; a gRPC channel idles between calls), so a peer that
      answers is never closed and any inbound frame counts as an answer.  A
      peer that does not answer gets `GOAWAY(NO_ERROR)`.  `0` disables probing.
  h2spec: 146 tests, 145 passed, 1 skipped, 0 failed — no bound fires during a
  conformance case.
- **`BB_FRAME_RATE_LIMIT`** (default `20`) and **`BB_FRAME_RATE_WINDOW`**
  (default `1.0`) — a per-type, per-connection budget for control frames that
  are cheap to send and oblige the server to work.  BlackBull metered exactly
  one frame type (inbound `RST_STREAM`, from the Rapid Reset work); four more
  shapes had no meter at all:
    - HTTP/2 `PING` flood (CVE-2019-9512) — one ACK write per frame;
    - HTTP/2 `SETTINGS` flood (CVE-2019-9515) — one ACK write per frame;
    - zero-length `CONTINUATION` / `DATA` (CVE-2019-9518's shape) — a parse and
      a loop turn for **no bytes at all**, so `BB_HEADER_MAX_TOTAL`, which
      counts bytes, never saw them;
    - WebSocket control-frame flood — one PONG write per PING.
  Each type gets its own budget, so a peer may legitimately spend its PING
  allowance *and* its SETTINGS allowance.  Over the budget:
  `GOAWAY(ENHANCE_YOUR_CALM)` on HTTP/2, close `1008` on WebSocket, plus a
  `frame_rate` cap hit.  `0` disables metering.  h2spec re-run with the meters
  live: 146 tests, 145 passed, 1 skipped, 0 failed.
  The Rapid Reset budget was a class constant (`HTTP2Actor._RST_RATE_LIMIT`,
  20/s); it is now this knob, at the same default.
- **`BB_MQTT_MAX_SUBSCRIPTIONS`** (default `1000`) and
  **`BB_MQTT_MAX_SESSIONS`** (default `10000`) — the unit and total bounds on
  MQTT session state, which had neither.  A session's Topic Filter list was
  appended to without limit, so one connected client could grow broker memory
  (and, with it, the per-PUBLISH routing walk) without opening a second
  connection; and the session table itself had no cap, which matters because
  §3.1.2.11.2 defines a Session Expiry Interval of `0xFFFFFFFF` as *does not
  expire* — a peer cycling Client Identifiers could pin one entry per
  identifier while breaking no rule.  At the subscription cap a **new** filter
  is refused with `0x97 (Quota Exceeded)` in the SUBACK (§3.9.3) while
  re-subscribing to one the session already holds still works, since §3.8.4
  makes that a replacement; at the session cap a CONNECT for an **unknown**
  Client Identifier is refused with `0x97` in the CONNACK and the connection
  closed, while a client resuming a session already in the table is admitted,
  because refusing it frees nothing.  Both log to `blackbull.caps`; `0`
  disables either.

### Security

An audit of the paths a peer can make the server allocate on found nine gaps.
Re-reading that audit afterwards found two more, in rows it had already written
down — so eleven are closed here, and the count is the point: **this is a pass
over the surface, not a finished job.** They are listed plainly rather than
folded into the feature notes above: BlackBull has no known production adopters
and none of these was reported from the field, but a security page that appears
quietly after silent fixes is worth less than the fixes.

The organising defect was one shape repeated — **a cap on one unit standing in
for a cap on the total**. The frame was bounded and the message was not; the
packet was bounded and the session state was not. Ten of the eleven are that
shape. The eleventh is the one worth remembering, because it needed a different
question: the HTTP/2 priority tree had no total because nothing ever *read*
what it stored, so it was never counted as storage at all. **A write with no
reader is still a growable path.**

| What was unbounded | Reachable by | Now |
|---|---|---|
| WebSocket message after `permessage-deflate` inflation | a compressed frame that inflates beyond its wire-size cap | `BB_WS_MAX_MESSAGE_SIZE`, enforced by zlib's own `max_length` so the payload is never built |
| WebSocket message across fragments | N continuation frames, each individually legal | same knob, checked before each append |
| MQTT packet | declaring a Remaining Length up to the 256 MiB spec ceiling and dribbling it | `BB_MQTT_MAX_PACKET_SIZE`, judged from the header before buffering |
| MQTT session backlog | subscribing and never acknowledging | client's `Receive Maximum` honoured; excess bounded by `BB_MQTT_MAX_QUEUED_MESSAGES` |
| MQTT retained store | one retained PUBLISH per distinct topic, forever | `BB_MQTT_MAX_RETAINED` |
| HTTP/2 connection time — no deadline of any kind existed in the actor | opening a header block and dribbling CONTINUATION; going silent after the preface; never opening the flow-control window | `BB_HEADER_TIMEOUT`, `BB_H2_IDLE_TIMEOUT` + `BB_H2_PING_TIMEOUT`, `BB_WRITE_TIMEOUT` |
| HTTP/2 PING / SETTINGS / zero-length frame floods | one ACK write or one loop turn per frame, at no byte cost (CVE-2019-9512 / -9515 / -9518 shapes) | `BB_FRAME_RATE_LIMIT` per type |
| WebSocket control-frame flood | one PONG write per PING | same meter |
| Rapid Reset counter's blind spot | provoking *server-emitted* resets rather than sending them | emitted resets counted in the same window |
| MQTT session state — subscriptions per session, sessions per broker, and an expiry that was recorded but never enforced | one CONNECT per Client Identifier at `session_expiry_interval = 0xFFFFFFFF`, which §3.1.2.11.2 defines as *never expires*; or one client subscribing to endless filters | `BB_MQTT_MAX_SUBSCRIPTIONS`, `BB_MQTT_MAX_SESSIONS`, and a one-shot expiry sweep |
| HTTP/2 priority-tree growth | PRIORITY for arbitrary idle stream identifiers that grew unbounded state | the state was never read, so it is no longer recorded at all; PRIORITY_UPDATE hints bounded by `SETTINGS_MAX_CONCURRENT_STREAMS` |

Also in this release: the request-body total cap and minimum delivery rate
(`BB_MAX_BODY_SIZE`, `BB_MIN_BODY_RATE`), and a finite default connection cap
(`BB_MAX_CONNECTIONS`) — both described under *Added* and *Changed*.

**Two defaults are worth setting, stated because a default-open knob is only
useful if you know it is open**: `BB_REQUEST_TIMEOUT` is `0`, so a peer
delivering at exactly the minimum rate up to the body cap legally holds a
connection for ≈36.4 hours; and the derived connection cap bounds descriptor
exhaustion, not event-loop health, so set an explicit number. Both are
documented in
[the security model](https://github.com/TOKUJI/BlackBull/blob/master/docs/about/security-model.md),
which also states what this project does **not** claim — no third-party audit,
no red-team exercise, no volumetric-DoS protection.

### Changed

- **`blackbull.__all__` now states the public surface, and two names that
  leaked into it are gone.**  The package ships `py.typed`, and for an
  inline-typed package the typing spec treats `from .x import Y` in
  `__init__.py` as a *private* import unless it is re-exported — so the 37
  names this package intends you to import were not formally part of its typed
  contract.  They are now.

  Two of the names previously reachable were accidents of implementation, and
  have been bound privately:

  - `blackbull.logging` resolved to the **standard library** `logging` module —
    an artifact of `import logging` at the top of `__init__.py`, and confusing
    next to the real `blackbull.logger`.
  - `blackbull.PackageNotFoundError` was `importlib.metadata`'s exception,
    imported only to detect a source checkout.

  Neither was documented and neither is used anywhere in the tree, so this
  should be invisible; if you were importing either from `blackbull`, take them
  from `logging` and `importlib.metadata` directly.  Submodules
  (`blackbull.server`, `blackbull.middleware`, …) are deliberately *not* in
  `__all__` and are unaffected — import them by path as before.  `Request`, the
  deprecated `Connection` alias, is also excluded so `import *` no longer risks
  a `DeprecationWarning` for code that never asked for it.

- Internal request-path DEBUG traces capture the logger level at import. Configure DEBUG before importing blackbull; changing it afterwards does not activate those traces.

  **What this changes for you**: raising the log level to `DEBUG` *after*
  importing `blackbull` no longer switches on those internal traces.
  Configure it first:

  ```python
  import logging
  logging.basicConfig(level=logging.DEBUG)   # before the import below
  from blackbull import BlackBull
  ```

  This is the bargain the `@log` decorator has always made, and the caveat in
  `docs/guide/logging.md` now covers internal debug logging generally rather
  than only `@log`.  `WARNING`/`ERROR` and the access log are unaffected and
  are still checked per call.  The paths this gates emit around twenty lines
  per request, so they are a development setting rather than something to
  enable on a running server.

- **`BB_MAX_CONNECTIONS` now defaults to a finite, derived value** instead of
  `0` (uncapped).  It accepts `auto` (the new default), `0`, or a number.
  `auto` derives the cap from the process's own `RLIMIT_NOFILE`, less a
  64-descriptor reserve for listeners, the event loop's selector, log files and
  the application's own descriptors.
  The value is derived rather than picked because a cap above the fd budget is
  decorative: `accept()` fails with `EMFILE` before the cap is consulted, and
  the peer gets a dropped connection instead of the `503` + `Retry-After` the
  mechanism exists to send.  Derived, it can only refuse connections the OS was
  going to refuse anyway — which is what makes a finite default safe to ship —
  and it follows the operator's own intent, since raising the fd limit is how
  you say how large a process may become.  The resolved value is logged at
  startup, because a derived default nobody can see is a default nobody can
  size.
  An explicit number is still honoured as given and is *not* clamped to the fd
  budget.  **This bounds descriptor exhaustion, not event-loop health**: a
  ceiling reflecting what one asyncio loop serves well is a policy number that
  depends on the workload, so set it explicitly (1024 is a typical single-loop
  value).
- **Transport-paced `Content-Length` body delivery** — the body-read slice is
  no longer a fixed `readexactly(chunk_size)` per `http.request` event; each
  read returns whatever the transport has delivered, up to `BB_BODY_CHUNK_MAX`.
  The transport offer follows the reader's pending read demand (capped at the
  backpressure high-water mark), so a fast peer's body arrives in large
  chunks instead of floor-sized ones.  The exact-bytes contract is unchanged:
  EOF before the declared length is still a truncated upload, never a complete
  one.
- **Server-emitted `RST_STREAM` frames now count toward the Rapid Reset
  budget.**  The meter watched inbound resets only, so a peer could get the
  same stream-slot churn for free by *provoking* ours — protocol violations,
  window overruns, and (new in this release) the body-size and body-rate
  refusals are all reachable on demand.  A stream reset is a stream reset
  whoever sent it.  **Deliberate consequence**: a client that repeatedly trips
  a legitimate limit — an upload loop over `BB_MAX_BODY_SIZE`, say —
  eventually loses its connection.  That is the correct outcome for a client
  behaving abusively even unintentionally; the cap-hit log names which limit it
  kept tripping so an operator can tell the two apart.
- **MQTT is visible in `blackbull.caps`.**  The broker previously had no
  `log_cap_hit` call anywhere, so nothing it refused reached the operational
  channel every other protocol reports through.  Each of the new limits emits
  one, with the topic in `scope_path`.
- **MQTT framer resync is linear, not quadratic.**  A desynchronised stream
  used to drop one byte and re-decode from the start, so a junk run cost a
  decode attempt per byte — and the length of a junk run is the peer's choice.
  It now skips to the next byte that could plausibly begin a packet (a
  control-packet type of `0` is reserved, §2.1.2) before asking the decoder
  again.
- **WebSocket cap-hit records now carry the request path.**  The WebSocket
  actor passes its `Connection` to the recipient, so `ws_max_frame_payload` and
  `ws_max_message_size` report with `scope_path` set instead of `None` — the
  one field an operator needs to act on the record.
- **A refused body ends the HTTP/1.1 connection.**  `HTTP1Recipient.must_close`
  makes explicit what a desynced chunked stream already implied, and extends it
  to a body refused for size: the actor breaks the keep-alive loop instead of
  reading the next request out of octets the peer chose.
### Fixed

- **A PRIORITY flood no longer grows HTTP/2 server state.**  RFC 9113 §6.3
  permits PRIORITY for a stream in any state, including idle, so a peer could
  send it for arbitrary stream identifiers; each one created a priority-tree
  node, and `Stream.remove_child` had no caller anywhere in the tree.  Measured
  before the fix: 10,000 PRIORITY frames left 10,000 nodes, no GOAWAY, the
  connection still open — a few bytes on the wire for a node that outlived
  them.  §5.3 deprecated that
  prioritisation scheme and BlackBull does not implement it (`Stream.weight` and
  `.parent` were written by the responder and read by nothing), so the fix is to
  stop recording it rather than to cap it: the frame is validated and the signal
  dropped.  The exclusive-dependency branch went with it, which had walked every
  child of root to rewrite that same unread field — quadratic on top of
  unbounded.  §5.3.1's self-dependency check is unchanged and h2spec is
  unchanged at 146 tests, 145 passed, 1 skipped, 0 failed.  RFC 9218
  `PRIORITY_UPDATE` still pre-creates a node so a hint arriving before HEADERS
  survives to meet it, now bounded by `SETTINGS_MAX_CONCURRENT_STREAMS` as §7
  permits, with `h2_priority_update_buffer` logged over the bound.  `Priority`
  frame construction also logged one `INFO` record per frame on the grounds that
  "PRIORITY frames are rare" — true only of well-behaved peers; it is now DEBUG
  behind the module gate.
- **MQTT Session Expiry Interval is now enforced.**  `_expiry` was recorded on
  CONNECT and read in exactly one place — a `<= 0` test at detach — so every
  session that declared a non-zero interval was retained for the life of the
  process.  Sessions with a finite interval are now removed when it elapses,
  driven by a single one-shot timer armed at the earliest pending deadline, so
  a broker with nothing pending holds no timer at all.  Three consequences of
  the same defect are fixed with it: a reconnect took `max(old, new)` of the
  intervals, so one CONNECT at `0xFFFFFFFF` pinned the session permanently and
  the client could never shorten it (§3.1.2.11.2 makes the new value the
  session's value); a reconnect to an elapsed session answered
  `session_present=True` and replayed its unacknowledged messages, resurrecting
  deliveries the client had already accounted for; and `DISCONNECT` carried a
  Session Expiry Interval (§3.14.2.2.2) that never reached the broker — it is
  now honoured when it shortens the interval and refused when it would raise a
  zero one, which that section makes a Protocol Error.

## [0.76.2] — 2026-08-17

Client-side patch.  Reported as
[#241](https://github.com/TOKUJI/BlackBull/issues/241) against
`WebSocketClient`; the same defect was present in every client.

### Fixed

- **Connection establishment is bounded on all five clients** — `Client`,
  `HTTP1Client`, `HTTP2Client`, `WebSocketClient`, and `WebSocketH2Client`
  opened their transport with a bare `await asyncio.open_connection()`.  A peer
  that completes the TCP handshake and then goes silent left the coroutine
  pending with nothing to end it: TLS negotiation has no kernel-side deadline,
  so `async with SomeClient(...)` could hang for the lifetime of the process.
  All five now accept **`connect_timeout=`** (default `30.0` s, matching the
  server's `BB_BODY_TIMEOUT` default) and raise `TimeoutError` when it expires.
  **This is a behaviour change**: a connect that legitimately takes longer than
  30 s now fails.  Pass `connect_timeout=None` to restore the unbounded wait and
  impose your own deadline.
  `HTTP1Client` already carried the parameter but defaulted it to `None`, which
  left every caller who never passed it exactly as exposed as the others.
- **`WebSocketClient.connect()` bounds the handshake read** — a peer can accept
  the connection and then never send the 101, which no transport-level deadline
  covers.  New **`response_timeout=`** (default `5.0` s) matches what
  `WebSocketH2Client.connect()` already enforced for RFC 8441 Extended CONNECT.
- **`docs/guide/testing.md` WebSocket example corrected** — it awaited
  `connect()` as a context manager and called `send`/`recv`, none of which
  exist on the session.  The example now mirrors the passing test in
  `tests/conformance/http1/test_client.py`.

## [0.76.1] — 2026-08-14

Emergency correction.  v0.76.0 released the Sprint 102 upload body-read work
out of scope — its design is under re-examination, so it should not have
shipped.  This patch restores the v0.75.1 receive path.

### Removed

- **Adaptive request-body read sizing and `BB_BODY_CHUNK_MAX`** — withdrawn
  pending the design re-examination.  The `Content-Length` body read is back
  to the v0.75.1 fixed-slice behaviour.
- **HttpArena crud_create contract pin** — the test that accompanied that
  work is withdrawn with it.

### Fixed

- v0.76.0's out-of-scope upload release corrected; the receive path matches
  v0.75.1 byte-for-byte.

## [0.76.0] — 2026-08-14

### Added

- **`conn.disconnected`** — a named accessor for mid-request disconnect state,
  previously readable only as a private field or through the module-level
  `disconnected()` helper.  Useful in a long-running handler whose result
  nobody is waiting for any more.  The module-level `disconnected()` remains
  the form for the two ASGI boundaries, where the same state may live on a
  `scope` dict.

- **Adaptive request-body read sizing** (`BB_BODY_CHUNK_MAX`, default
  `524288`).  `BB_BODY_CHUNK_SIZE` is now the *starting* slice for a
  `Content-Length` body rather than a fixed one: while a peer keeps the
  transport running ahead of the server the slice doubles up to the new
  ceiling, and two consecutive reads that drain the transport halve it again,
  never below the starting size.  Fewer, larger reads for a fast uploader;
  unchanged reads for a slow one, which is what the ceiling is for — slices
  stay exact-size, so an unbounded ramp would eventually promise more than
  `BB_BODY_TIMEOUT` allows.

  The grow-on-evidence / two-quiet-reads-before-backing-off / hard-ceiling
  rule is [Netty][netty-adaptive]'s `AdaptiveRecvByteBufAllocator`, adapted to
  an exact-size reader.

  No behaviour change for applications: bodies still arrive as successive
  `http.request` events with `more_body`, a truncated body still raises, and
  only the number of events varies.  Set `BB_BODY_CHUNK_MAX` equal to
  `BB_BODY_CHUNK_SIZE` for the previous fixed-size slices.

[netty-adaptive]: https://netty.io/4.1/api/io/netty/channel/AdaptiveRecvByteBufAllocator.html

### Changed

- **Deployment docs cover three reverse proxies, not one.**
  `deployment/behind-nginx.md` becomes
  `deployment/behind-reverse-proxy.md`, adding **HAProxy** and **Envoy**
  alongside nginx, each with HTTP/1.1 *and* HTTP/2 backend configuration, plus
  a guide to choosing between them.  The distinction that matters is whether a
  proxy can speak HTTP/2 to the backend — BlackBull does natively, and a proxy
  that downgrades to HTTP/1.1 on the back leg throws that away.  HAProxy
  (2019) and Envoy (2016) have shipped it for years; nginx's
  `proxy_http_version 2` arrived in 1.29.4.  `guide/http2.md` gains a
  cross-reference.

- **The actor→sender disconnect signal is a method, not an event.**  When a
  read proved the connection dead, the HTTP/1.1 actor told its sender by
  pushing an `http.disconnect` dict down the *send* channel — a receive-side
  ASGI event sent the wrong way through the pipe.  It is now
  `BaseSender.mark_client_gone()`.  The cost was never the dict: every
  sender's event union had to widen to admit a message no application or
  middleware may legally send, so the private `_SenderEvent` alias now
  collapses back to `ASGISendEvent`.

  `http.disconnect` on `receive()` — the direction ASGI defines it in — is
  unchanged.  Senders no longer honour it on the send channel, so an
  application or middleware holding `send` can no longer close its own
  connection by sending that dict; it is logged and dropped like any other
  unknown send event.

## [0.75.1] — 2026-08-13

Read-path fixes; no new public API or environment setting.

### Fixed

- Fixed HTTP/1.1 cleartext connections crashing under uvloop with BufferError;
  TLS was unaffected.
- Small keep-alive requests no longer repeatedly grow and free a 64 KiB buffer.

## [0.75.0] — 2026-08-11

Removed the deprecated `scope['http2_priority']` key; use the priority extension documented below.

Versioned as a MINOR under the then-current rule (a public-API removal).
The versioning rule was tightened on 2026-08-11 to judge removals by
effective surface: a removal of an API deprecated long enough that adopters
have migrated is now a PATCH — under that rule this release would have been
`v0.74.1`.

### Removed

- **`scope['http2_priority']`** — deprecated in v0.31.0 with removal scheduled
  for v0.32.0, then shipped for another forty-three minor releases.  It is
  gone.  Read the RFC 9218 hint from
  `scope['extensions']['http.response.priority']` (or
  `conn.extensions[...]` natively), which is where it has lived since v0.31.0.

  The extension is not merely the newer spelling — it is the only one that was
  ever correct.  `extensions` is shared by reference with the `Connection`, so
  a `PRIORITY_UPDATE` arriving *after* dispatch reaches the application through
  it; the top-level key was a dispatch-time copy that silently went stale for
  the rest of the request.  Only the ASGI-compat lane
  (`BB_FORCE_ASGI_SCOPE=1`) ever carried it; native handlers never saw it.

## [0.74.0] — 2026-08-10

Sprint 98.  The perf-survey T1 remainder.  Two of the three items turned out
to be defect reports rather than new work: the CPU pinning this sprint was
meant to *add* has shipped since `v0.28.0`, unconditionally and undocumented,
and the `sendfile` path had quietly escaped the write timeout that guards
every other response body.

### Security

- **A large static file could be held open indefinitely.**  `BB_WRITE_TIMEOUT`
  bounds every response write except one: `AsyncioWriter.sendfile` issued a
  single unbounded `loop.sendfile` for the whole file, and flushed the response
  headers through the raw `drain()` rather than the guarded one.  A peer that
  requested a large file and then read it a byte per second held the
  connection, its file descriptor, and its transport for as long as it liked —
  the exact slow-read slowloris shape the write timeout exists to stop, on the
  one path it could not reach.  The transfer is now issued in 1 MiB chunks and
  each chunk re-arms the bound, so the policy is "make a megabyte of progress
  within the budget" rather than the unsettable "send this whole file within
  the budget".  A legitimately large transfer that keeps progressing is never
  cut off for its size, and files below the chunk still go out in exactly one
  call.

### Fixed

- **Worker CPU pinning overrode the operator's placement.**  Each worker pinned
  itself to `worker_id % os.cpu_count()`, computed against the machine's core
  count rather than the affinity mask the process actually held — and since a
  process may widen its own mask, `taskset -c 8-11 … --workers 4` put its
  workers on CPUs 0–3.  Placement is now drawn from `sched_getaffinity`, so
  `taskset`, `numactl`, and a container's cpuset are honoured.  On an
  unrestricted host the chosen cores are unchanged.
- **Worker CPU pinning confined the thread pool as well.**  Linux threads
  inherit the creating thread's affinity mask, so pinning the event loop also
  pinned every `run_in_executor` compression offload and every
  `asyncio.to_thread` static-file read to the single core the loop was already
  saturating — the opposite of what offloading is for.  Pool threads are now
  handed the full mask back.

### Added

- **`BB_CPU_PINNING`** — `auto` (default, the corrected behaviour above),
  `off` to leave placement alone entirely, or a `taskset`-style CPU list
  (`2,4,6-9`; `0` is CPU 0, not the off switch) intersected with the mask the
  process was granted.  Pinning had no off switch before this, which is the
  wrong default for a shared or externally-orchestrated host.

## [0.73.1] — 2026-08-09

Sprint 97.  A patch rather than a minor: the public surface is byte-for-byte
unchanged — no new API, no new environment variable, nothing new to call or
configure.  What shipped is a security fix, a shutdown-signal fix, one new log
line, and a test that can now explain its own failures.

### Security

- **A peer-declared `chunk-size` chose how much the server buffered.**  A
  `Transfer-Encoding: chunked` chunk was read with a single
  `readexactly(chunk_size)`, and `chunk-size` is a number the *client* writes —
  up to ~8190 hex digits within the 8 KiB chunk-line bound.  Worse than an
  oversized allocation: a read above the backpressure high-water mark must
  reopen the transport the mark just paused, since it would otherwise be
  waiting for the bytes its own pause refuses to accept.  Declaring a huge
  chunk therefore switched backpressure *off* and buffered whatever the peer
  could push until the body timeout.  `drain()` was affected the same way — its
  `max_bytes` was consulted only after a whole chunk had been buffered, so it
  bounded the report rather than the allocation.

  Chunked bodies are now sliced by `BB_BODY_CHUNK_SIZE` (64 KiB, below the
  mark) exactly as `Content-Length` bodies already were, so no single read is
  larger than the slice whatever the peer declares.  No limit is imposed on the
  chunk itself: a large upload still arrives in full, just as several
  `http.request` events.  Pre-existing — not introduced by v0.73.0, though that
  release's deadlock fix is what turned an oversized read into a
  backpressure bypass.

### Fixed

- SIGTERM/SIGINT received while the master starts workers or the reload watcher now initiates shutdown instead of being discarded.

### Added

- **`auto-reload: change detected in <paths>`** — the file watcher now logs the
  change it observed, before handing off to the master.  Previously the first
  evidence of a reload was the master's own "recycling workers" a tick later,
  which only appears if the master acted; a reload that never happened gave no
  way to tell a watcher that stayed silent from a master that ignored it.

## [0.73.0] — 2026-08-09

### Removed

- Removed the unsupported BB_H1_PROTOCOL experiment; setting the variable no longer selects another reader.

### Fixed

- **A read larger than the backpressure high-water mark (128 KiB) deadlocked
  the connection.**  The buffer paused the transport once that many unconsumed
  bytes were resident, but a reader parked in `readexactly` was waiting for the
  very bytes the pause was refusing to read — so the connection hung with no
  error, no log, and no response until the peer gave up.  Reached by a
  WebSocket frame or a single `Transfer-Encoding: chunked` chunk above the
  mark, both sized by the *peer*; a `Content-Length` body was unaffected only
  because `BB_BODY_CHUNK_SIZE` slices it below the mark first.  Parking to wait
  now releases the pause, which is what `asyncio.StreamReader` does at the same
  point.  Introduced by this release's buffered read front end and caught by
  the Autobahn CI lane timing out.

- **Every HTTP/2 server push raised `AttributeError` under
  `BB_FORCE_ASGI_SCOPE=1`.**  `_handle_push` read the push parent's headers
  through a dual-shape ternary whose compat branch returned the scope's raw
  `list[tuple]`, then called `.get(b'host')` on it.  The parent is now always
  the native `Connection`, so the read is a plain attribute and the failure is
  gone by construction rather than by patch.  Native-lane pushes were never
  affected.

### Changed

- **HTTP/2 keeps native state end-to-end.**  `stream.conn` is a `Connection`
  on every lane, and the only place an ASGI scope comes into existence is the
  app boundary — the pattern HTTP/1.1 already used.  Nine dual-shape branches
  and the second conversion site are gone.  ⚠️ One delta, compat lane only: a
  `PRIORITY_UPDATE` arriving after dispatch still reaches the application
  through `scope['extensions']['http.response.priority']` (shared by
  reference), but no longer rewrites the deprecated top-level
  `scope['http2_priority']` alias, which is now a dispatch-time snapshot.

- ⚠️ **An over-budget header block with no line terminator in it is now
  answered `400`, not `431`.**  `BB_HEADER_MAX_TOTAL` can be overrun two ways
  and they are different violations: many well-formed field lines is "your
  header fields are too large" (RFC 6585 §5, still `431`), but 64 KiB with no
  CRLF anywhere is a start-line that never ended (RFC 9112 §3).  Telling that
  peer to retry with fewer header fields names a cause it does not have.
  Requests that draw `431` today are unaffected.

- **The head budget now applies to every request on a connection.**  It
  previously bounded only the first: subsequent keep-alive heads were read with
  an unbounded `readuntil`, backstopped in practice by `asyncio.StreamReader`'s
  own 64 KiB buffer limit, which the new front end does not have.  A keep-alive
  peer can no longer send a head of any size and escape the `431` the same
  bytes draw on its first request.

## [0.72.0] — 2026-08-08

### Security

Fixed two keep-alive framing desynchronizations described below. No cross-client exploit was demonstrated.

- **A WebSocket handshake that declares content is now refused with `400`.**
  ⚠️ **Behaviour change** — an upgrade request with `Content-Length` above zero
  or any `Transfer-Encoding` draws a 400 and a close; nothing switches
  protocols.  `Content-Length: 0` declares no content and still upgrades.
  This closes the
  sibling of the `OPTIONS *` defect below, found while fixing it: the upgrade
  path leaves the keep-alive loop before the drain, so those bytes were read
  back after the 101 as WebSocket frames and **delivered to the application as
  a message** — an HTTP request body arriving in a handler as something no
  client sent.  Reaching the same drain is not the remedy here, because after
  a protocol switch the octets carry two contradictory framings and an
  intermediary may resolve them the other way; refusing removes the
  disagreement instead of picking a side.  RFC 9110 §9.3.1 gives content on a
  `GET` no defined semantics, so no real client sends one — verified against
  `websockets` 16.1.1 (handshake, text/binary/70 KB echo, ping-pong, clean
  close, all unaffected).

- OPTIONS * now drains a declared request body before parsing the next
  keep-alive request. Bodies above the 64 KiB drain budget close the connection.

## [0.71.0] — 2026-08-07

### Fixed

- Fixed responses disappearing for static files above 4 MiB when
  Accept-Encoding negotiated compression. Compression now releases a held
  response head before pathsend and other events it cannot compress.

- **`Expect: 100-continue` is answered on every request, not just the first
  on a connection.**  The interim response was written before the shared
  `HTTP1Sender`'s per-request reset, so its "response already complete" guard
  — still set from the previous response — dropped it from request two
  onward, and the peer stalled until its own Expect timeout before sending
  the body.  An interim response no longer completes the exchange or commits
  a status, so a request that later times out can still be answered with 408.
- **A 1xx response no longer carries `Content-Length` or `Transfer-Encoding`**
  (RFC 9110 §8.6, RFC 9112 §6.1).  An informational response has no body, and
  a length a proxy believes bounds one desyncs the connection the real
  response still has to use.
- **The HTTP/1.1 client reads a body-less response as empty instead of
  crashing.**  `Headers.get` returns `b''` for a missing field, so the
  presence test for `Content-Length` was always true and the documented
  "no `Content-Length` → empty body" branch was unreachable: a 101, 204, or
  304 raised `ValueError: invalid literal for int() with base 10: b''`.
  Latent until the 1xx framing fix above stopped the server from padding its
  own 101 handshake with `Content-Length: 0`.
- **The deferred WebSocket reader is actually reachable.**  The branch that
  marked the reader deferred sat behind a condition that could never be true,
  so a `websocket_message` listener started an eager reader at connect
  instead — the per-message queue handoff the deferred design exists to avoid,
  paid by every *consuming* handler.  `start_deferred_reader()`, the idle
  watchdog's deferred branch, and the `_deferred_pending` gates were all dead
  code.
- **WebSocket wire ownership is enforced.**  The flag marking the app as owner
  of the transport while it drives `receive()` inline was never set, so the
  idle watchdog could read underneath a handler parked mid-frame and
  interpret payload bytes as a frame header.  Switching read modes also no
  longer strands an event the previous mode had buffered.

### Added

- **`@as_middleware` honours a `scope` parameter.**  The middleware guide has
  always documented the ASGI form — `async def mw(scope, receive, send,
  call_next)` reading `scope['method']` — but BlackBull's own server threads a
  native `Connection`, which is not subscriptable, so that example raised
  `TypeError` on every request.  A middleware whose first parameter is
  literally named `scope` is now handed a real ASGI scope dict, and is adapted
  at both of its own edges: the events its `send` wrapper observes are ASGI
  dicts (it will inspect `event['type']`), and its emissions are native again
  on the way out.  The dict form therefore exists across exactly that one
  frame — `call_next` always passes the `Connection` down.

  Any other parameter name (`conn`, `connection`, …) is native and is not
  adapted at all, so the default path pays nothing.  The decision is made once
  from the signature, at decoration time, and recorded as
  `__blackbull_asgi_scope__`.

### Changed

- Registering a `websocket_message` listener no longer forces read-ahead on
  at `BB_WS_QUEUE_DEPTH=0`.  The event still fires when the server *reads*
  the message: a consuming handler drives the wire itself, and the idle
  watchdog starts the deferred reader if the handler goes quiet.  A positive
  `BB_WS_QUEUE_DEPTH` is unchanged — an explicit opt-in to read-ahead.

## [0.70.0] — 2026-08-04

### Changed

- HTTP/2 now accepts native response head, body and trailer messages.
  External-ASGI hosting still converts responses at its boundary.

- **WebSocket: the deferred reader (design A′) is gone; canonical
  post-terminal receive.**  A `websocket_message` listener now switches
  read-ahead back on at connect — a consuming handler still keeps the
  Sprint-89 inline win, because the event fires when the *server* reads,
  which in inline mode is exactly when `receive()` drives the read.  Once
  the terminal event (disconnect or protocol error) has been handed to the
  app, `receive()` keeps answering a disconnect with the last terminal close
  code in both modes — eager mode previously blocked forever on a dead
  queue; inline returned a hardcoded ABNORMAL.

## [0.69.0] — 2026-08-03

### Changed

- **WebSocket reads inline by default; `BB_WS_QUEUE_DEPTH` now means read-ahead
  depth and defaults to `0` (was `256`).**  Each connection used to run a
  background reader task that handed every inbound message to the handler
  through an `asyncio.Queue`.  That handoff cost one future plus one
  `call_soon` per message — the whole of WebSocket's event-loop overhead above
  HTTP/1.1.  Reading inline in the handler's own task drops the per-message
  loop touches from **4.09 to 2.06**, exactly HTTP/1.1's figure
  (`python bench/loop_touches.py`); HTTP/1.1 and HTTP/2 are unchanged.

  Control frames are still handled for you in both modes — a `ping` is
  answered and a `close` echoed per RFC 6455 §5.5 — but inline mode does so
  when the handler drives the next `receive()` rather than ahead of it
  (RFC 6455 §5.5.2 permits a delayed `pong`).  Set `BB_WS_QUEUE_DEPTH` to a
  positive value to restore the background reader and its bounded buffering;
  that is the right choice for a handler that does slow work between reads.

  Registering a `websocket_message` listener switches read-ahead back on
  automatically, so the documented contract that the event fires when the
  *server* reads a message — not when the handler consumes it — is preserved
  without configuration.  Client sessions are unaffected: they keep read-ahead
  on by default.

- **Design A′: a `websocket_message` listener no longer forces read-ahead on
  at connect; bounded control-frame servicing for non-reading handlers.**
  The Sprint 89 inline win was conditional on not registering a
  `websocket_message` listener (a listener forced the background reader and
  its 4.09 loop touches).  Now a consuming handler keeps the inline win even
  with a listener registered — the read-time emit adapter fires the event
  when the message is read, which in inline mode is exactly when the handler
  calls `receive()`.  If the handler goes quiet for more than ~one scanner
  tick, the deadline scanner starts a deferred reader that produces the
  events (and buffers messages) without ever adding a timer per connection.

  Control frames for a handler that is *not* reading are bounded by two new
  mechanisms instead of being deferred to the next `receive()`: send-time
  servicing (each `send()` answers PINGs/CLOSE already fully buffered,
  non-blocking) and an idle watchdog on the per-process deadline scanner (a
  connection idle > ~0.3 s gets its buffered control frames serviced each
  tick).  Worst-case PONG latency is bounded to ~one scanner tick with no
  per-connection timers.

  The server path also emits the documented canonical `websocket_message`
  detail shape `{'conn', 'text', 'bytes'}` (it had drifted to
  `{'conn', 'message'}` on the real server path).  Loop touches stay at the
  inline floor: **WebSocket 2.08**, HTTP/1.1 2.06, HTTP/2 5.21 — unchanged
  (`python bench/loop_touches.py`).

## [0.68.1] — 2026-08-02

Post-Sprint-88 patch — router param-kind classification (which also fixed a
`{body}`-placeholder regression), a zero-hop dispatch merge, docs, and CI/
dependency bumps.  Internal refactor + fix only: no new public API, no new
env vars, no behaviour change beyond the fix below.

### Fixed

- **A `{body}` path placeholder now binds the path value in the plain
  wrapper too.**  The zero-overhead-pin wrapper dispatched a parameter
  literally named `body` to the request-body branch regardless of the route,
  so `@app.route(path='/x/{body}')` with `async def h(body)` bound the raw
  request body where the extended wrapper — and the path-param classifier,
  which gives path placeholders top precedence — bound the path segment.  The
  two wrappers now agree: the placeholder wins, and a bare `body` parameter
  with no `{body}` placeholder still binds the request body, unchanged.
  Pinned by three new regression tests covering both wrappers and the normal
  case.

## [0.68.0] — 2026-08-01

### Added

- **A test client that drives the path a request actually takes.**  BlackBull
  threads a typed `Connection` end to end, but the only test client drove the
  app through `httpx.ASGITransport` → ASGI scope → `from_scope()` — so the
  `isinstance(conn, Connection)` branch of `BlackBull.__call__`, the branch
  every production request takes, was never exercised by a `TestClient` test.
  A defect could live on the native path with the whole suite green, and one
  did: Sprint 87's `HEAD`-answers-405.  Two tiers close it.
  **`blackbull.testing.native`** builds a `Connection` and calls
  `app(conn, receive, send)` directly — everything from `Connection` inward
  (dispatcher, middleware chain, router, dependency injection, events,
  response serialisation), no socket and no protocol actor.
  **`NativeTestServer`** binds a loopback socket and runs BlackBull's own
  server, so a request travels accept → `HTTP1Actor` parse → `Connection` →
  dispatch → wire bytes, which is the only place framing headers, keep-alive
  reuse, and the RFC 9110 §9.3.2 `HEAD` body strip are observable.
- **Both tiers are async-first with synchronous façades.**  The core is
  coroutines — the app entry point *is* a coroutine, and a handler runs on the
  caller's event loop exactly as it does in production.  `NativeClient` and
  `NativeTestServer`'s `with` form wrap them for tests written as plain `def`,
  each owning one background event loop for the whole session rather than one
  per request.
- **`NativeTestServer.connections_served`** — a TCP *accept* counter, so a
  test can assert keep-alive reuse as a fact (`== 1` after ten requests)
  instead of inferring it from the absence of a `Connection: close` header
  that a server is never obliged to send.

### Changed

- **`TestClient`'s documented role is narrowed to what it uniquely covers.**
  Its behaviour and API are unchanged; what changed is the recommendation.  It
  is the **ASGI compatibility boundary** instrument — the `as_scope()` /
  `from_scope()` round-trip driven the way an external ASGI host drives it —
  and it stays precisely because a missing `_CONNECTION_FIELDS` entry or a
  coercion bug in `from_scope()` surfaces there and nowhere else.  For
  application-logic tests, `blackbull.testing.native` is now the default.
- `blackbull/testing.py` is now the package `blackbull/testing/`.  Every
  existing import (`from blackbull.testing import TestClient`,
  `WebSocketTestSession`, `WebSocketDisconnect`) resolves unchanged.

## [0.67.0] — 2026-07-31

### Changed

- HTTP/1.1 header validation reuses exact validated lines within bounded
  per-connection caches. Framing headers remain outside those caches.
- Response status and short Content-Length encodings use precomputed tables.

### Fixed

- **`HEAD` requests were answered `405 Method Not Allowed` under
  `BB_FORCE_ASGI_SCOPE=1`.**  BlackBull synthesises a HEAD response by
  rewriting the method to `GET` and stripping the body, but the compat lane
  materialised its scope *snapshot* before that rewrite, so the router saw
  `HEAD`, found no HEAD route, and answered 405 where the native lane answered
  200 (`COMP-HEAD-NO-BODY`, RFC 9110 §9.3.2).  The app argument is now built
  after every pre-dispatch mutation of the `Connection`.  Both lanes now score
  an identical 159/159.

## [0.66.0] — 2026-07-30

### Changed

- HTTP/1.1 bulk validation preserves the existing rejection messages and
  statuses. Headers.from_lowered adopts already-lowercase pairs; callers must
  guarantee their casing and relinquish mutation of the list.
- app.static() now mounts routes. A missing file under the prefix answers 404
  rather than falling through; custom 404 handlers still apply. Explicit bare
  prefix routes are preserved.
- BB_WRITE_TIMEOUT uses the shared scanner; enforcement can lag by one
  BB_DEADLINE_TICK_MS interval. The refusal still closes a stalled transport.

### Added

## [0.65.0] — 2026-07-29

### Added

- **`BB_H1_PROTOCOL` — buffer-owning HTTP/1.1 read front end (experimental,
  default off).**  Phase 1a of the H/1.1 fast path.  The header block is
  located with a single `find(b'\r\n\r\n')` scan over an accumulated buffer
  instead of one `readuntil(b'\r\n')` per header line, and any bytes read past
  the delimiter are kept rather than discarded — so a keep-alive or pipelined
  peer's next head is usually already in hand, and an await that resolves from
  the buffer never yields to the loop.

  The buffer is not an optimisation detail, it is what makes the scan possible
  at all.  Two things block the obvious `readuntil(b'\r\n\r\n')` version: a
  stream `readuntil` cannot see the bytes protocol detection already consumed
  (a minimal `GET / HTTP/1.0\r\n\r\n` leaves only `\r\n` on the wire, and the
  search blocks until the peer closes — the deadlock the line-by-line loop was
  written to avoid), and any chunked scan over-reads into the body or the next
  pipelined request.  Owning the buffer answers both: the scan starts from the
  already-consumed prefix, and the surplus has somewhere to live.

  This was an unsupported experiment, not a production reader setting.

  `BufferedH1Reader` is registered as an `AbstractReader`.  Without that,
  `RecipientFactory.http1` re-wrapped it in an `AsyncioReader` on **every**
  request — the front end whose whole purpose is to remove per-request work was
  adding an allocation to every request of every keep-alive connection.

### Removed

- **The `scope` simplified-handler parameter alias.**  Naming a simplified
  handler's parameter `scope` used to inject the native `Connection`.  That is
  backwards: `scope` means a genuine ASGI scope dict everywhere else in the
  codebase, so the alias handed back an object that answered to the wrong name
  and made `scope['headers']` look correct — it compiled, registered, and
  failed at request time with `AttributeError`.  That is precisely how the 33
  tests below rotted.  It is now a `TypeError` **at registration**:

  ```python
  @app.route(path='/x')
  async def h(scope):          # TypeError: parameter 'scope' is not supported
      ...

  @app.route(path='/x')
  async def h(conn):           # use this — conn.headers, conn.query_string, …
      ...
  ```

  `conn` and `connection` are unchanged.  **Full-form handlers and middleware
  are unaffected** — `async def h(scope, receive, send)` takes its arguments
  positionally, so the router never inspects those names; the 196 such handlers
  in the test corpus and every documented example keep working.  Rejecting the
  name rather than merely dropping the alias is deliberate: an unannotated
  `scope` would otherwise fall through to the query-param fallback and silently
  start receiving a query-string value instead of the request.

### Fixed

- **33 rotted integration/conformance tests.**  Every one shared a root cause:
  the test's handler was written against an ASGI scope dict while BlackBull's
  native dispatch hands it a `Connection`, so the first mapping access raised
  `AttributeError: 'Connection' object has no attribute 'get'`.  Ported to the
  typed attributes (`conn.headers`, `conn.query_string`, `conn.cookies`,
  `conn.state`, `conn.extensions`) across `test_http1_request_timeout.py` (13),
  `test_middleware_composition.py` (6), `test_http2_advanced.py` (5),
  `test_request_features.py` (4), `test_trusted_proxy.py` (3), and
  `test_cookies.py` (2).  No library code changed — the framework was right and
  the tests had drifted from it.

### Changed

- **HTTP/1.1 keep-alive builds one recipient and one `RequestActor` per
  connection, not per request.**  Both were rebuilt on every request even
  though everything they hold that is expensive — the reader, the body
  timeout, the connection deadline, the app, the aggregator — belongs to the
  connection, not the request.  They are now rebound (`HTTP1Recipient.bind`,
  `RequestActor.bind`), which is the trade the sender already made with
  `reset_per_request_state`.  Safe for HTTP/1.1 specifically because a
  connection dispatches one request at a time; HTTP/2 keeps building one
  `RequestActor` per stream, since concurrent streams sharing an instance
  would interleave their fields.

- **The integration tier now gates pull requests.**  `tests/integration` and
  `tests/conformance` run under `--run-integration` on every push and PR
  (~98s locally for 3526 tests).  Previously the only job passing
  `--run-integration` was the weekly Full tier, gated on
  `schedule`/`workflow_dispatch`, so it gated nothing: the 33 tests above sat
  red for weeks with no path to a human.
- **The fast tier runs the full supported matrix** — 3.11, 3.12, 3.13, and
  3.14, matching the classifiers in `pyproject.toml`.  Testing two of the four
  versions we advertise is what let a 3.13 `TaskGroup` behaviour change ship an
  HTTP/2 connection-window leak (fixed in v0.62.0) while CI stayed green.  Both
  new interpreters were verified green before widening — no triage was needed.
- **A failing scheduled Full tier now files an issue.**  It had run 4 times
  and failed 2 of those unattended; by the time anyone looked, the logs had
  aged out.  Reuses one open `ci-full-tier` issue rather than filing weekly
  duplicates.

## [0.64.0] — 2026-07-29

### Added

- **WebSocket handlers inject from their signature.**  Path params, query
  params, and `Depends` now resolve into a WebSocket handler the way they
  already did for HTTP, alongside the `WebSocket` object:

  ```python
  @app.route(path='/rooms/{room}', scheme=Scheme.websocket)
  async def chat(ws: WebSocket, room: str, since: int = 0,
                 db=Depends(get_db)):
      ...
  ```

  This completes injection parity across handler surfaces — no first-party
  handler form now requires the raw `(conn, receive, send)` triplet, which
  stays supported and undeprecated.  A lone `ws` parameter keeps the
  allocation-free Sprint 82 fast path; injection is paid for only by
  signatures that ask for it.

  Two deliberate differences from the HTTP form: a WebSocket query param
  **must carry its annotation** (a bare name stays a registration-time
  `TypeError`, because `chat(socket)` means the socket rather than a query
  param named `socket`), and there is no body parameter, a WebSocket having
  no request body.

  A parameter that cannot be bound at connect time — required query param
  missing, value that will not coerce — **refuses the handshake with close
  code 1008** and never runs the handler; no dependency is resolved for a
  connection that is about to be rejected.

  `Depends` resolves **once per connection** and tears down when the handler
  exits, by any route — clean close, `WebSocketDisconnect`, or exception.
  Because that means a socket holds its dependency for its whole lifetime,
  the guide documents the pool-exhaustion hazard and the app-scoped-pool
  pattern that avoids it.  Note that cleanup written after a bare `yield` is
  skipped on the exception paths (ordinary `@asynccontextmanager`
  semantics) — providers should use `try`/`finally`.

- **`Depends` providers are warned when cleanup would be silently skipped.**
  Code written after a bare `yield` never runs when the handler raises — the
  exception is re-raised *at* the `yield` — so the resource leaks exactly
  when something went wrong.  BlackBull now emits a `UserWarning` at
  registration naming the provider and showing the `try`/`finally` fix.

  The check is deliberately narrow, and stays quiet for every shape that is
  already correct: a `yield` inside any `try` (`finally` covers all paths;
  `except`/`else` means the author is deliberately telling success from
  failure), a provider with nothing after the `yield`, and a `yield` inside
  an `async with`.  It never fails registration — a provider whose source is
  unavailable is left alone.

  The semantics themselves are unchanged and intentionally so: the exception
  must reach the generator, or a commit-or-rollback provider would commit on
  error.  Applies to HTTP and WebSocket alike.

## [0.63.0] — 2026-07-29

### Added

- **High-level WebSocket API.**  WebSocket handlers can now take a typed
  `WebSocket` object instead of raw event dicts:

  ```python
  @app.route(path='/ws', scheme=Scheme.websocket)
  async def ws_handler(ws: WebSocket):
      await ws.accept()
      async for message in ws:
          await ws.send(message)
  ```

  `accept()` / `close()` drive the handshake (calling `close()` *before*
  `accept()` rejects the connection outright), `send_text` / `send_bytes` /
  `send_json` / `send` write one complete message, and `receive` and its
  typed variants return bare `str`/`bytes` rather than an event.  Iterating
  with `async for` ends at disconnect instead of raising; call `receive()`
  directly and catch `WebSocketDisconnect` when the close code matters.
  Connection facts are on the object (`ws.path`, `ws.headers`,
  `ws.path_params`, `ws.subprotocols`, `ws.client`, `ws.connection`), as is
  handshake state (`ws.accepted`, `ws.client_disconnected`, `ws.close_code`).

  The parameter is resolved by annotation first, so `ws: WebSocket` works
  under any name; un-annotated, `ws` and `websocket` are recognised, and a
  `Connection` can be injected alongside.  A parameter that is neither is a
  `TypeError` **at registration**, not on the first connection.

  **The raw `(conn, receive, send)` form is not deprecated** and keeps
  working unchanged — supported for at least a year past this release, with
  no removal planned.  A route is classified once, at registration, by
  whether its signature contains both `receive` and `send`, so the raw form
  reaches the router untouched and pays nothing.  The object's methods emit
  exactly the events the raw form sends by hand: framing, fragmentation, and
  close semantics are identical, and the object is built once per
  *connection*, not per message.

- **`blackbull.middleware.websocket` composes with the WebSocket object.**
  The middleware accepts the handshake before the handler runs, which would
  otherwise leave the object waiting for a `websocket.connect` that had
  already been consumed — and reading the client's first *message* as the
  handshake, silently dropping it.

  Handshake state is now recorded on the connection by whichever layer
  completes it, and read by the others.  A `WebSocket` built downstream of
  the middleware starts already-accepted; a bare `await ws.accept()` in that
  handler is a tolerated no-op, so the same handler body works with or
  without the middleware on the route.  `await ws.accept('chat')` (or extra
  headers) raises instead of silently dropping the request, since the 101
  has already gone out.  If the handler closes the connection itself, the
  middleware no longer appends a second close frame.

  Middleware that takes the handshake off the receive channel records it
  with one of two calls, which are **not** interchangeable:
  `blackbull.websocket.mark_handshake_accepted(conn)` when it also sent
  `websocket.accept`, or `mark_connect_consumed(conn)` when it only read the
  connect event and left accepting to the handler (the shape an auth
  middleware wants — `examples/ChatServer/chatserver.py`'s `auth_mw` does
  this).  Marking a merely-consumed connection as accepted would make the
  handler skip its own `accept()` and leave the client hanging on a
  handshake nobody completed.  Omit both and the object raises a
  `RuntimeError` naming each, rather than swallowing the message.

## [0.62.0] — 2026-07-28

### Added

- **Typed `receive`/`send` message channel.**  The 19 ASGI 3.0 message
  shapes are now declared as `TypedDict`s keyed by a `Literal` `type` tag,
  with a union per direction — `ASGIReceiveEvent` (7 members) and
  `ASGISendEvent` (12) — and a callable alias per direction,
  `ASGIReceiveCallable` / `ASGISendCallable`.  All four are exported from
  `blackbull`; the individual shapes (`HTTPResponseStartEvent`,
  `WebSocketReceiveEvent`, …) are importable from `blackbull.asgi`.

  Because the unions are discriminated on `type`, comparing or `match`-ing
  against `event['type']` narrows to a single member, so a type checker can
  reject a wrong key, a wrong value type, or an event sent in the wrong
  direction.  It also catches the 0.43.2-class type-confusion bug — a
  `Response` object reaching a middleware `send` wrapper, which fails at
  runtime on `event['type']` — statically rather than at runtime.

  **This is a declaration-only change.**  The dicts on the wire are
  unchanged, nothing is validated or converted at runtime, and unannotated
  application code keeps working exactly as before.

- **Static type-check gate.**  `tests/architecture/test_typing_gate.py` runs
  pyright over a deliberately narrow scope (`blackbull/asgi.py` +
  `tests/typing/`) and asserts both directions: the narrowing proofs produce
  zero diagnostics, and every `# EXPECT-ERROR` line in the negative proof
  draws at least one.  Requires the `[testing]` extra (pyright is pinned
  exactly); skips cleanly when pyright is unavailable.

### Changed

- Project description and overview no longer call BlackBull an "ASGI 3.0
  framework".  Since Sprint 79/80 the internal representation is a native,
  typed `Connection` threaded end to end, and ASGI is an interop boundary
  (external ASGI hosts, `BB_FORCE_ASGI_SCOPE=1`) — the prose now says so.
  ASGI-prefixed *type names* are kept deliberately: they mark the boundary
  vocabulary, and the values they carry are spec-defined ASGI strings.

### Fixed

- **HTTP/2 connection-window leak on Python 3.13+ (un-drained request
  bodies).**  When a handler responded without draining its request body —
  an early `401`/`413`, a validation reject, or simply ignoring the body —
  the un-consumed DATA bytes were meant to be credited back to the shared
  connection window as `WINDOW_UPDATE(0)` when the stream was released.  That
  replay is scheduled from a synchronous done-callback, preferring the
  connection `TaskGroup` and falling back to a bare loop task once the group
  is closing.  Both paths were handed the *same* coroutine object, and since
  CPython 3.13 `TaskGroup.create_task()` closes the coroutine before raising
  `RuntimeError` for an exiting/aborting group — so the fallback scheduled an
  already-closed coroutine, the task died with `cannot reuse already awaited
  coroutine`, and the credit was silently dropped on exactly the teardown
  path the fallback exists to serve.  The loss is cumulative: after 65535
  un-drained bytes the connection window is shut and every later request on
  that connection stalls.  Each `create_task` now gets its own coroutine.
  Unaffected on 3.11/3.12, where the interpreter does not close the
  coroutine — which is also why the repository's CI matrix (3.11 + 3.12)
  never saw it, despite 3.13 and 3.14 being declared-supported.

- `tests/integration/test_nginx.py` imported the optional `docker` /
  `testcontainers` extras at module scope, so a missing extra became a
  collection error that interrupted the whole pytest session instead of
  skipping one file.  Now guarded with `pytest.importorskip`, matching the
  sibling differential test.

## [0.61.0] — 2026-07-24

### Added

- Added Connection.stream() to iterate request-body chunks without buffering.
  It is mutually exclusive with body()/json()/text(); mixing access modes
  raises RuntimeError. A mid-body disconnect raises ClientDisconnected.

### Fixed

- Reduced repeated request-boundary allocations introduced in 0.60.0.
- **WebSocket-over-HTTP/2 access-log method.** RFC 8441 sessions now record
  their true `CONNECT` method in the access log (and expose it on
  `conn.method` to method-gating middleware) instead of a leftover `HEAD`
  placeholder, matching how HTTP/1.1 upgrades log their real `GET`. Routing
  and lifecycle events were already unaffected (they branch on
  `conn.type`).

## [0.60.0] — 2026-07-22

### Changed

- **Native `Connection` interface — the single internal request
  representation (Sprint 79).** A typed `Connection` dataclass
  (`blackbull.Connection`) is now BlackBull's one internal model of a
  request. The protocol actors (HTTP/1.1, HTTP/2, WebSocket) build it
  directly in their parsers, and the router, dispatcher, and handlers
  read it. The ASGI `scope` dict is demoted to a **derived** view,
  produced by `Connection.as_scope()` and consumed by
  `Connection.from_scope()` only where external compatibility needs it
  (uvicorn, `httpx.ASGITransport`/TestClient, third-party ASGI
  middleware). A `_CONNECTION_FIELDS` registry is the single source of
  truth for both conversions, so the two representations cannot drift;
  a `BB_FORCE_ASGI_SCOPE=1` dual-path lane forces the round-trip on
  every request even self-hosted, keeping the compat path honest. This
  is an **internal refactor with no public API break**: the middleware
  `(scope, receive, send, call_next)` contract, event `detail['scope']`
  payloads, `__call__` signature, and handler signatures are all
  preserved. On the self-hosted path the actor stashes the `Connection`
  it already built, so consumers reuse it with no re-conversion (no B1/B3
  regression).

### Deprecated

- **`blackbull.Request` → use `blackbull.Connection`.** The opt-in
  handler context object was renamed. `blackbull.Request` is now a
  deprecated alias of `Connection` that emits a `DeprecationWarning` on
  first attribute access and will be **removed no earlier than
  2027-08-01** (≥1-year migration window). Migrate by renaming the
  import and the parameter annotation — the members are identical, with
  one rename: the raw-scope escape hatch `request.scope` (a stored dict)
  becomes `conn.as_scope()` (a freshly-derived dict). Docs and examples
  now use `Connection` throughout; `examples/request_object.py` is
  renamed to `examples/connection_object.py`.

## [0.59.1] — 2026-07-20

### Fixed

- **gRPC server-streaming Watch flakiness (DEADLINE_EXCEEDED).** The
  H2 sender's trailers-coalescing optimisation buffered the first DATA
  frame when `trailers: True` was set on the response start, deferring
  the write until trailers arrived (the unary-gRPC fast path).  For
  server-streaming handlers that park after the first yield (health
  Watch, chat streams), the buffered frame was never flushed, starving
  the client.  Added a `call_soon` auto-flush: if trailers (or a
  second body chunk) don't arrive within the same event-loop iteration,
  the buffered body is flushed immediately.  The unary coalescing path
  is preserved — synchronous trailers still combine into a single
  write.  (#173)

## [0.59.0] — 2026-07-19

### Added

- **QUERY normative response semantics (RFC 10008, Sprint 78 P2).** New
  `accept_query=[...]` route option declaring the request media types a
  QUERY route accepts. It drives an **`Accept-Query`** response header (an
  RFC 9651 Structured Field list, serialized once at registration) on the
  route's responses, and **Content-Type enforcement** on QUERY requests:
  **400** when the media type is missing, **415** when unaccepted (the 415
  carries `Accept-Query` so the client can correct). Media-type matching
  ignores parameters and is case-insensitive. New `blackbull.UnprocessableQuery`
  exception (an `HTTPException` subclass) for handlers to raise → **422**.
  All three statuses flow through the normal error-router path; enforcement
  targets QUERY only, while other methods on the route still receive the
  header. Guide section extended; 16 new tests (unit + HTTP/1.1 wire).
- **HTTP QUERY method support (RFC 10008, Sprint 78 P1).** First-mover
  support for the first new standard HTTP method since PATCH — safe,
  idempotent, cacheable, with a request body.  New `blackbull.QUERY`
  plain-string constant (`http.HTTPMethod` has no member before Python
  3.16; `StrEnum` equality keeps string-registered routes matching a
  future enum member with no migration).  Routing, body access
  (`body: bytes` / `Request.json()`), 405 `Allow` advertisement, and the
  four request-lifecycle events are pinned by tests over HTTP/1.1,
  HTTP/2, and `TestClient`; the experimental clients round-trip
  `request('QUERY', ...)` on both protocols.  New guide section
  *The QUERY method (RFC 10008)* in [Routing](docs/guide/routing.md).
  QUERY routes stay out of the generated OpenAPI document — 3.1 has no
  `query` operation (3.2 does; revisit when the emitter moves) — and are
  never faked as another operation.

### Fixed

- **HTTP/2: spurious `http.disconnect` on body-less requests.** When
  HEADERS carried END_STREAM and the connection closed before the
  handler's first `receive()`, `HTTP2Recipient.put_disconnect()`
  allocated the event queue and thereby disabled the synthetic
  empty-body fast path — a body-reading handler (QUERY/POST with an
  empty body) saw `http.disconnect` instead of the complete empty
  `http.request`.  The synthetic event is now delivered first; the
  disconnect follows it.  Invisible for GET handlers, which never read
  the body.

## [0.58.0] — 2026-07-19

### Added

- **Edge inference API server positioning (Sprint 76).** New guide page
  [Edge inference serving](docs/guide/edge-inference.md): the one-process
  edge serving shape — SSE token streaming with HTTP/2 multiplexing for
  interactive clients beside MQTT device ingest and `$share/…` work queues
  for devices — including how to run a real (CPU-bound) model off-thread,
  and an explicit when-this-fits / when-it-doesn't section. Ships with the
  runnable, dependency-free `examples/edge_inference.py` (fake token model,
  browser `EventSource` demo, tap-fed `/devices` + `/status`). README,
  `docs/index.md`, the guide overview, and *Why BlackBull?* carry the
  positioning hooks.

### Changed

- **Router trie fast path (Sprint 77).** A static-path map short-circuits
  literal routes, method matching is a `frozenset` membership test, and the
  trie walk is iterative with the regex-fallback skipped when a route has no
  regex segments. Parameterised `_resolve` dropped ~1555→959 ns and static
  routes ~1244→232 ns, with no throughput regression on any profile (EC2).

### Removed

- Removed ConnCoalescer and BB_H2_CONN_BUFFER_US. The setting now has no
  effect; it previously defaulted off.

### Fixed

- **Python 3.11 compatibility restored (Sprint 77).** `HTTPStatus.is_client_error`
  and `.is_server_error` are Python 3.12-only, so importing BlackBull actually
  raised on 3.11 (regressed in 0.48.1, present through 0.57.0). Replaced with
  integer-range helpers; added a 3.11 CI lane and a source grep-guard so the
  floor can't silently break again. PyPy (3.11-compat) is now usable.
- **MQTT read-loop cancellation hang on Python 3.11 (Sprint 77).** On 3.11,
  `asyncio.wait_for` can swallow an external `CancelledError` when the wrapped
  read completes in the same event-loop iteration the cancel arrives, wedging
  the connection task. Switched the keep-alive-bounded read to `asyncio.timeout`,
  which re-raises the outer cancel. 3.12 was unaffected.

## [0.57.0] — 2026-07-17

### Added

- **MQTT 5 shared subscriptions** (§4.8.2, Sprint 75). Subscribers naming the
  same `$share/{ShareName}/{filter}` pair form a share group; each matching
  message is delivered to exactly **one** connected member, round-robin per
  group, at that member's granted QoS. Non-shared subscriptions keep broadcast
  semantics; disconnected members are skipped while any member is connected
  (§4.8.2.3); shared subscriptions never receive retained messages; `No Local`
  on a shared subscription is a Protocol Error (DISCONNECT `0x82`, §3.8.3.1).
  This also resolves the standing CONNACK wrinkle: the
  `shared_subscription_available` property (0x2A) stays absent, which per
  MQTT 5 means *supported* — now true.
- **Retain Handling 1** (§3.3.1.3, Sprint 75). `retain_handling=1` now delivers
  retained messages on SUBSCRIBE only when the subscription did not previously
  exist (it previously behaved like 0).
- **TLS for raw protocol bindings** (Sprint 75).
  `app.raw_handler(name, port=…, tls=True)` /
  `MQTTExtension(port=8883, tls=True)` serve the binding's port through the
  server's TLS machinery (`mqtts://` without a fronting proxy). Cleartext
  remains the default; `tls=True` with no certificate configured fails fast at
  startup.

### Changed

- **Spec change**: a well-formed `$share/…` SUBSCRIBE is now granted instead of
  rejected with `0x9E SHARED_SUBSCRIPTIONS_NOT_SUPPORTED` (the deliberate
  Sprint 70 fence). Malformed `$share` forms (missing/empty ShareName or filter
  portion, wildcard ShareName) are rejected per-entry with `0x8F`;
  `validate_topic_filter` now rejects an empty filter portion (`$share/g/`).
- Several raw bindings registered with `port=0` (OS-assigned) each now get
  their own listener; previously the port-keyed view collapsed them to one.

## [0.56.0] — 2026-07-16

### Added

- **Query params in the simplified handler model** (Sprint 74). A handler
  parameter that is neither a path param, `body`, `scope`, `Request`, a
  dataclass body, nor `Depends(...)` now resolves from the query string,
  coerced to its annotation (`str`/`int`/`float`/`bool`, optionally
  `| None`; unannotated → `str`): `async def search(q: str, page: int = 1)`
  handles `/search?q=bull&page=2` directly. A default makes the param
  optional; a missing required key or a failed coercion is answered with
  **400**, never a 500. Repeated keys: last occurrence wins. Classification
  happens once at registration — handlers that declare no query params keep
  the exact wrapper they had before. Query params are emitted in the
  generated OpenAPI spec (`in: query`, schema from the annotation,
  `required` from default-presence). Deferred since Sprint 41.
- **`Depends` — per-request provider injection** (Sprint 74). New module
  `blackbull.di`; `db=Depends(get_db)` as a parameter default injects the
  provider's value per request. Async-generator providers yield the value
  and tear down **after the response is sent** (`AsyncExitStack`-backed,
  LIFO across providers, exception-safe); plain async/sync callables
  inject a value with no cleanup. `use_cache=True` (default) shares one
  instance per request across parameters naming the same provider. v1
  fences: providers take no parameters, nested `Depends` is a
  registration-time `TypeError`, simplified handlers only. The
  anti-FastAPI design point: everything resolves at registration time, so
  handlers without `Depends` gain zero per-request cost (FastAPI runs
  `solve_dependencies()` + two `AsyncExitStack`s per request even with no
  dependencies declared). New guide page *Dependency injection*.

### Changed

- **Dev-mode error page: no traceback for 4xx `HTTPException`s**
  (Sprint 74). A client fault the framework itself diagnosed — missing
  required query parameter, malformed JSON body — now renders as status +
  detail line in development mode, without the Python traceback (the
  frames only showed framework internals; the detail line is the
  actionable part). 5xx `HTTPException`s and unexpected exceptions keep
  the full traceback. Mirrors the dispatcher's existing quiet-log rule
  for the same errors.
- **Simplified-handler registration contract** (Sprint 74). A scalar
  parameter that matches no other category is now a query param instead of
  a registration-time `TypeError`; the fail-fast `TypeError` remains for
  unsupported annotations (containers, arbitrary classes). A path param
  declaring a default now draws a registration-time `UserWarning` (the
  path value always wins; the default suggests a query param was
  intended).

## [0.55.0] — 2026-07-16

### Added

- **RFC 9651 Structured Field Values** (Sprint 73). New module
  `blackbull.protocol.structured_fields` implements the full RFC 9651 §4
  parse/serialise algorithms — Items, Lists, Dictionaries, Inner Lists,
  Parameters, and all eight bare-item types (Integer, Decimal, String,
  Token, Byte Sequence, Boolean, Date, Display String) — with zero new
  dependencies, verified against all 2,135 cases of the
  [httpwg/structured-field-tests](https://github.com/httpwg/structured-field-tests)
  conformance suite (vendored under `tests/conformance/structured_fields/`).
  New wrapper types `Token`, `DisplayString`, and `Date` preserve wire-form
  distinctions RFC 9651 requires.
- **`Headers.get_sf_item` / `get_sf_list` / `get_sf_dict`** — parse a header
  as a Structured Field of the given type, combining multiple field lines
  per RFC 9651 §4.2 and returning `None` for absent or malformed fields
  (strict parsing: a malformed field is ignored in its entirety).
  Documented in the new guide page *Structured Fields*.

- **Protocol translation hub showcase** (Sprint 73, C4). New example
  `examples/translation_hub.py` and guide page *Protocol translation hub*:
  MQTT → WebSocket, MQTT → SSE, and REST → gRPC translation in a single
  BlackBull process — devices publish over MQTT :1883, browsers watch the
  same feed over WS and SSE on :8000, and one gRPC service answers both
  native gRPC clients and a REST route that maps `GrpcStatus` to HTTP
  statuses in-process. No gateway, no sidecar, no config file.

### Fixed

- **MQTT `@mqtt.on_message` taps were dead in actor mode** (the default).
  `MQTTExtension` builds its `TapActor` at construction, but the actor
  compiled the tap table immediately — before any `@mqtt.on_message`
  decorator had run — so in `tap_mode='actor'` every tap registered
  afterwards (i.e. all of them, in normal usage) silently never fired.
  `TapActor` now tracks the live handler list and recompiles when it
  grows, matching the at-call-time semantics `iter_subscriptions`
  documents. Found while verifying the translation-hub showcase
  end-to-end; regression tests cover both registered-before-start and
  registered-while-running taps.
- **RFC 9218 priority parsing is now spec-strict** (`parse_priority_field`,
  used for both the `Priority` request header and the HTTP/2
  `PRIORITY_UPDATE` frame payload, which was previously handled by an
  ad-hoc splitter). Out-of-range or mistyped members are ignored per
  RFC 9218 §4 — `u=9` now falls back to the default urgency 3 instead of
  being clamped to 7 — explicit `i=?1` / `i=?0` booleans are honoured, and
  a field value that fails RFC 9651 parsing yields the defaults.

## [0.54.0] — 2026-07-16

### Fixed

- **HTTP/2 `:authority` is now validated and surfaced as the `host` header**
  (#150, Sprint 72; RFC 9113 §8.3.1). Previously the pseudo-header was parsed
  but never checked nor mapped into the ASGI scope, so
  `request.headers.get(b'host')` returned `None` for virtually every HTTP/2
  client (grpcio, browsers, and `curl --http2` send `:authority` without a
  literal `Host`), and the server-push path silently synthesised
  `:authority = localhost`. Now: an `http(s)` request carrying neither
  `:authority` nor `Host` is rejected as malformed (`RST_STREAM
  PROTOCOL_ERROR`), as are authorities containing userinfo, RFC 3986 §3.2
  delimiters, or whitespace, and multiple `Host` fields — the same grammar
  HTTP/1.1 has enforced since 0.49.3. A valid `:authority` replaces any
  literal `Host` in `scope['headers']` (mirroring H1's
  absolute-form-overrides-Host semantics) on both the request path and the
  RFC 8441 WebSocket path, so the same handler sees the same headers under
  either transport. Plain CONNECT is untouched (§8.5 tunnel semantics).
- **Experimental H2 client: send windows now honour the server's
  `SETTINGS_INITIAL_WINDOW_SIZE` for late streams** (#151, audit 1.20a).
  A sender created after the SETTINGS exchange started at the RFC-default
  65535 and could stall or overrun under a non-default window; both server
  and client now seed the per-stream window at `HTTP2Sender` construction
  (the shared helper audit item 2.11 called for).
- **Experimental WS-over-H2 client: third divergent frame parser deleted**
  (#151, audit 1.20b/F.2). `WebSocketH2Session` now reuses the same
  `WebSocketRecipient`/`FragmentAssembler` stack as the server and the H1
  client, gaining fragmentation reassembly, transparent PING→PONG (masked,
  as a client's must be), UTF-8 validation, FIN/RSV/MASK enforcement, and
  the frame-size cap. The `(opcode, payload)` `receive()` API is unchanged.
- **Experimental WS clients: `close()` completes the closing handshake**
  (#151, audit 1.20c). Both `WebSocketSession.close()` and
  `WebSocketH2Session.close()` now drain the peer's echoed CLOSE (bounded
  by a new `drain_timeout` parameter, default 5 s — a silent peer cannot
  hang `close()`) and cancel the background reader via the new public
  `WebSocketRecipient.shutdown()`, so no task outlives the session.

### Removed

- **The deprecated in-tree `Session` middleware** (`blackbull.middleware.Session`
  and its `SessionMiddleware` alias). Deprecated since 0.38; both removal
  floors (release count ≥ v0.41.0, calendar ≥ 2026-07-14) have passed.
  **Migration**: install
  [`blackbull-session`](https://github.com/TOKUJI/blackbull-session) and swap
  `app.use(Session(...))` for `SessionExtension(app, ...)` — handlers keep
  reading and writing `scope['session']` unchanged, and `BB_SESSION_SECRET`
  is still honoured by the replacement package.

## [0.53.4] — 2026-07-15

### Fixed

- **`request_completed` now reports the real status / byte count when a
  global middleware buffers the response** (issue #145). The event was
  emitted from `BlackBull._dispatch`, but an `app.use` middleware wraps
  *outside* `_dispatch` — so when `Compression` buffered the body and only
  sent the response after `call_next` returned, the event fired first and
  carried the `AccessLogRecord` placeholders (`status='-'` → `0`,
  `response_bytes=0`). Any request whose `Accept-Encoding` selected an
  installed codec (e.g. every browser visit, via `gzip`) was affected;
  this was present in every release with global-middleware support, not a
  0.53.3 regression. Emission moved to `BlackBull.__call__`, after the
  global middleware chain returns (still exactly once per request, still
  before `scope_completed`). A consequence: responses short-circuited by a
  global middleware (e.g. a cache hit answered without calling
  `call_next`) now fire `request_completed` too — previously they were
  invisible to it.

## [0.53.3] — 2026-07-14

Sprint 70 — MQTT 5.0 broker hardening: the `1.19` correctness cluster (eight
RFC-conformance bugs). All localised to the broker/connection actors on the MQTT
port; the HTTP request path is untouched. No API change.

### Fixed

- **Keep-alive is now enforced** (§3.1.2.10, bug 1.19a). A connection that
  sends no packet within 1.5× its negotiated Keep Alive is treated as an
  abnormal disconnect: its Will fires and the connection closes, so a dead peer
  (crashed client, half-open NAT) no longer holds its connection, session and
  Will indefinitely. Keep Alive `0` disables the check.
- **Session takeover** (§3.1.4, bug 1.19b). A second `CONNECT` for a
  `client_id` that is already connected now disconnects the previous connection
  with `DISCONNECT` reason `0x8E` (Session taken over) and closes it, instead of
  leaving the old connection live with its socket open.
- **QoS 2 inbound de-duplication** (§4.3.3, bug 1.19c). A retransmitted (`DUP`)
  `PUBLISH` whose Packet Identifier is already in the PUBREC-sent state is
  acknowledged with `PUBREC` but no longer re-delivered or re-retained.
- **Topic validation on `PUBLISH` / `SUBSCRIBE`** (§3.3.2.1 / §4.7, bug 1.19d).
  A `PUBLISH` with a wildcard/null Topic Name is rejected (`0x90`, or a
  `DISCONNECT` for QoS 0) and neither routed nor retained; a malformed Topic
  Filter in `SUBSCRIBE` is rejected per-entry with `0x8F`. (Wires in the
  previously-dead `validate_topic_name` / `validate_topic_filter`.)
- **`No Local` and `Retain As Published` subscription options are honoured**
  (§3.8.3.1 / §3.3.1.3, bug 1.19e). A client's own message is no longer echoed
  back to it on a `No Local` subscription, and the publisher's `RETAIN` flag is
  forwarded only when a matching subscription set Retain As Published.
- **Shared subscriptions are rejected explicitly** (§4.8, part of 1.19e). A
  `$share/...` filter now gets `0x9E` (Shared Subscriptions not supported)
  rather than being silently broadcast to every group member (which violated
  the §4.8.2 load-balancing contract).
- **QoS 2 outbound + `DUP` replay on reconnect** (§4.4 / §3.3.1.1, bug 1.19f).
  A session-present reconnect now retransmits unacknowledged outbound QoS 1 and
  QoS 2 `PUBLISH` frames with `DUP=1`, and re-drives a `PUBREL` still awaiting
  `PUBCOMP`.
- **Malformed `CONNECT` no longer drops the connection on `IndexError`**
  (§1.5.5 / §4.13, bug 1.19g). A `CONNECT` truncated before its fixed header
  fields — and any packet whose body is inconsistent with its declared
  Remaining Length — now decodes to `MQTTDecodeError`, which the framer resyncs
  on, instead of an `IndexError` unwinding the read loop or an `IncompletePacket`
  stalling it forever.
- **Packet-identifier allocation skips in-flight ids** (§2.2.1, bug 1.19h).
  `_alloc_pid` no longer hands out an identifier still awaiting acknowledgement
  in either QoS>0 outbound bucket.

### Changed

- MQTT QoS-2 flow state is now modelled with named constants and helpers
  (`_qos2_accept_inbound`, `_replay_pending`); outbound QoS-2 entries keep the
  `PUBLISH` packet (not just a state string) so §4.4 replay can retransmit it
  (refactor 2.9).
- `docs/guide/mqtt.md` capability table updated for the above (shared
  subscriptions now listed as rejected; keep-alive/session-takeover/QoS-2
  behaviours documented).

## [0.53.2] — 2026-07-14

Sprint 69 follow-on — two caching-correctness bugs found reviewing the v0.53.1
`1.21` cluster. Both are shared-cache poisoning gaps in the `Compression` +
`Cache` interaction; localised, no API change.

### Fixed

- **`Compression` now emits `Vary: Accept-Encoding` on compressible responses
  it does not actually compress** (bug 1.21f). v0.53.1 added the header only on
  the *successful-compression* path; a first request that hit one of the other
  exit paths — no codec the client accepts (a `curl`/health-check/bot sending no
  `Accept-Encoding`), body under `min_size`, or the executor-offload cap — served
  a compressible body with no `Vary`, which a downstream `Cache` then stored
  under the bare key and replayed to a later client that *did* accept an
  encoding. The `Vary` decision is now made once at the `ResponseStart` decision
  point (compressible Content-Type and no pre-existing `Content-Encoding`), so
  every exit path carries it; the no-matching-codec path gets the same via a
  lightweight send wrapper. Uncompressible types and already-encoded responses
  still get no `Vary`.
- **`Cache` no longer orphans variant entries after LRU eviction** (bug 1.21g).
  The variant bookkeeping (a response's `Vary` field names) and the cached
  entries were two independent `OrderedDict` LRUs; evicting the bookkeeping
  first left the entries unreachable (lookups rebuilt the key with empty vary
  fields and never matched), degrading to spurious misses. The store is now a
  single LRU of per-URL buckets, each holding its `Vary` fields *beside* its
  per-variant entries — so the fields can never outlive the entries they key.
  `max_entries` now bounds distinct URLs; each bucket bounds its own variants
  (16) against a hostile `Accept-*`-varying peer.

## [0.53.1] — 2026-07-13

Sprint 69 (first half) — the `1.21` middleware-correctness cluster: five
localised RFC-conformance fixes across the shipped middleware, plus native
conditional-request support in `StaticFiles`. (The in-tree `Session` removal,
the sprint's other half, is calendar-gated and lands separately as `v0.54.0`.)

### Added

- **`StaticFiles` conditional requests.** `StaticFiles` now emits a strong
  `ETag` (from the file's mtime + size) and a `Last-Modified` header on every
  response, and honours `If-None-Match` / `If-Modified-Since` with a
  `304 Not Modified` — answered before the body is read, so revalidating a
  large asset costs no disk I/O. `If-None-Match` takes precedence over
  `If-Modified-Since` (RFC 9110 §13). A new `conditional=` argument on
  `app.static(...)` / `StaticFiles(...)` (default `True`) disables it; the
  `blackbull serve --no-etag` flag now drives that argument directly and no
  longer needs the `Cache` middleware to provide validators (bug 1.21d).

### Fixed

- **`Compression` now emits `Vary: Accept-Encoding` on compressed responses**
  (RFC 9110 §12.5.5, bug 1.21a). Without it a shared cache could replay a
  brotli/gzip body to a client that sent `identity` / no `Accept-Encoding`.
  Folds into any existing `Vary`; a pre-existing `Vary: *` is left untouched.
- **`Cache` is now variant-aware** (bug 1.21b). The response `Vary` fields are
  folded into the cache key so a negotiated variant (e.g. an encoding behind
  `Compression`) is no longer served to a client that asked for a different
  one; a `Vary: *` response is passed through unstored.
- **`StaticFiles` no longer returns `500` on a malformed `Range` header**
  (bug 1.21c). A bad byte spec (`bytes=abc-def`), a non-`bytes` unit, or a
  multi-range set is ignored and the full file served `200` (RFC 9110 §14.2);
  a well-formed but unsatisfiable range still returns `416`.
- **`TrustedProxy` parses multi-element RFC 7239 `Forwarded` headers
  correctly** (bug 1.21e). Elements are split on `,` first (leftmost element
  honoured); previously a chained `for=a, for=b` folded the second element's
  `for=` into `scope['client']`.

## [0.53.0] — 2026-07-13

Sprint 68 — ASGI path-decoding conformance (percent-decoding + RFC 3986
`;` sub-delimiter preservation), a router lookup-cache refactor, and gRPC
server-reflection `v1` (shipped in the sibling `blackbull-protobuf 0.2.0`).

### Added

- **`Router(cache_max=…)`** — the route lookup-cache bound is now a
  constructor argument (default 2048; `0` disables caching). Internally the
  cache get/set mechanics moved into a swappable `_cache_get` / `_cache_set`
  method pair so a future cache strategy can be dropped in without touching
  `__getitem__` or `_resolve`. No behaviour change at the default.

### Fixed

- **ASGI conformance: `scope['path']` is now percent-decoded; `raw_path`
  no longer includes the query string** (Sprint 68 W1). Neither transport
  decoded percent-escapes, so `/a/%6A/b` routed and echoed as `/a/%6A/b`
  instead of `/a/j/b`, and RFC 3986 §2.3-equivalent URIs (`%41` vs `A`)
  were treated as distinct routes. `scope['path']` is now decoded once at
  scope construction on every transport (HTTP/1.1, HTTP/2, WebSocket
  upgrade, RFC 8441 extended CONNECT, and HTTP/2 push scopes), gated on a
  `%` scan so escape-free targets keep the previous fast path. Decode
  semantics match uvicorn: UTF-8 `unquote` with `errors='replace'`, `+`
  stays literal, malformed escapes (`%ZZ`) pass through unchanged.
  **Migration**: an encoded `%2F` now decodes to a real `/` before
  routing, so it participates in path segmentation (uvicorn/Starlette
  behaviour) — applications that must distinguish `a%2Fb` from `a/b`, or
  that match encoded paths literally, should read `scope['raw_path']`.
  On HTTP/1.1, `raw_path` is now the undecoded **path component only**
  (query string excluded, per the ASGI spec) — previously it carried the
  full request target including `?query`.
- **ASGI conformance: an RFC 3986 `;` path sub-delimiter is now preserved
  in `path` and `raw_path` on both transports** (Sprint 68). The obsolete
  RFC 2396 `;params` grammar was being split off — on HTTP/1.1 from `path`
  only, and on HTTP/2 from *both* `path` and `raw_path` (`urlparse` strips
  `;params` from a scheme-less path; `raw_path` was derived from it). So
  `/cart;sid=abc` arrived as `path='/cart'` on both, and H2 `raw_path`
  wrongly lost the sub-delimiter too — leaving `path` and `raw_path`
  describing different resources. Both now keep it (`path='/cart;sid=abc'`,
  `raw_path=b'/cart;sid=abc'`), matching uvicorn and RFC 3986, which treats
  `;` as an ordinary path character. **Migration**: applications that
  relied on the old `;params` stripping for path-segment delimiting must
  split on `;` themselves. (H2 now uses `urlsplit` instead of `urlparse`;
  both changes are also a small speed-up.)
- **WebSocket test client (`WebSocketTestSession`) now decodes `scope['path']`
  and encodes `raw_path` as UTF-8** (Sprint 68), matching what the real
  server produces — previously the test client left `path` percent-encoded
  and encoded `raw_path` as latin-1, so tests could pass against scope
  values the server would never emit.

## [0.52.0] — 2026-07-12

Sprint 67 — gRPC bidi correctness closeout plus an inter-sprint perf fix
that resolves the long-standing v0.33.1 → v0.51.0 HttpArena regression.

### Fixed

- All protocol send fragments now use BaseSender's shared 32 KiB join/vectored
  size gate.
- HTTP/2 request END_STREAM now half-closes the stream, allowing later
  WINDOW_UPDATE, PRIORITY and RST_STREAM while its response is still active.

### Changed

- Connection identifiers remain opaque hex strings; their width changed
  from 32/8 to 20 characters. Do not parse or depend on their format.
- **One connection id per connection.**  Previously the same TCP connection
  could carry up to three unrelated ids: the accept-time id
  (`ProtocolContext`), a second minted by the cap-hit counter, and a third
  uuid4 minted at WebSocket upgrade — cap-hit records could not be
  correlated with lifecycle events.  The accept-time id now flows into the
  cap-hit counter (`ConnectionActor`) and into `scope['_connection_id']` on
  both the HTTP/1.1 upgrade and RFC 8441 paths, so `websocket_connected` /
  `websocket_disconnected`, cap-hit records, and `ProtocolContext` all
  report the same id.  WS event `connection_id` format changes from uuid4
  to the 20-hex unified form (docs updated; it was always documented as
  opaque/correlation-only).

## [0.51.0] — 2026-07-12

Sprint 66 — the protobuf side of the gRPC story, shipped as the new
optional [`blackbull-protobuf`](https://github.com/TOKUJI/blackbull-protobuf)
package (`pip install 'blackbull[protobuf]'`) plus the core hooks it plugs
into. Core `blackbull.grpc` stays protobuf-free; the raw-bytes handler path
is untouched.

### Added

- **`blackbull[protobuf]` extra** → the new `blackbull-protobuf` 0.1.0
  package: `add_servicer` (object-typed handlers from generated `*_pb2`
  modules, all four RPC shapes), `enable_reflection`
  (`grpc.reflection.v1alpha` — grpcurl/Postman work with no local
  `.proto`), `enable_health` (`grpc.health.v1` `Check` + `Watch` behind a
  settable status map), and `abort_with_details` (`google.rpc.Status`
  details in the `grpc-status-details-bin` trailer).
- **`GrpcContext.trailing_metadata()`** — public getter for the trailing
  metadata set so far, so helper packages compose with (rather than
  clobber) what the handler already set.
- **Protobuf-layer interop conformance**
  (`tests/conformance/grpc/test_grpc_protobuf_interop.py`): real grpcio
  client packages — `ProtoReflectionDescriptorDatabase` (reflection-only
  dynamic invocation), the official health gencode stub, and
  `grpc_status.rpc_status.from_call` — drive BlackBull over a real h2c
  socket in the `grpc-interop` CI job.

### Fixed

- **gRPC error paths now deliver `set_trailing_metadata`.** Previously the
  error writers emitted only `grpc-status`/`grpc-message` and dropped the
  context's trailing metadata on every non-OK shape (Trailers-Only,
  after-HEADERS, mid-stream, unhandled exception, deadline). grpcio
  delivers it regardless of outcome — and the rich error model's
  `grpc-status-details-bin` trailer depends on that.
- **Interactive server-streaming no longer withholds messages.** The
  write-coalescing batcher (v0.49.x streaming-collapse fix) flushed a
  buffered message only when the *next* message completed, so a producer
  parked indefinitely between yields — a `grpc.health.v1` `Watch`, a chat
  stream — never delivered its first message (caught by the new
  health-Watch interop test). The pull-timing heuristic is replaced by a
  loop-idle flusher task that runs exactly when the producer suspends;
  synchronous bursts keep batching into single DATA frames (pinned:
  ≤5 DATA events for a 1000-message burst), and flushes are
  lock-serialised so wire order matches yield order.

## [0.50.0] — 2026-07-11

Sprint 65 — a first-class, opt-in `Request` context object for HTTP
handlers, matching the convention gRPC (`GrpcContext`) and non-ASGI
protocol handlers (`ProtocolContext`) already follow. ### Added

- **`Request` context object for simplified handlers** (`from blackbull
  import Request`). Declare `request: Request` under any parameter name —
  or the bare name `request` unannotated — and the router injects a
  per-request object exposing `method`, `path`, `headers`, `cookies`,
  `client`, `scheme`, and the awaitables `body()` / `json()` / `text()`.
  Phase 1 is the read surface, wrapping `scope` + `receive` over the
  existing `blackbull/request.py` free functions.
  - Detected by signature at registration time in `_adapt_handler` —
    no per-request reflection; handlers that don't declare it pay nothing.
  - `body()`/`json()`/`text()` cache a single drain of `receive`, shared
    with a coexisting `body: bytes` parameter — never double-drains.
  - New guide page, and `examples/request_object.py`.

### Fixed

- **`Router.validate()` no longer rejects the documented bare-`{param}`
  pattern.** A route like `{task_id}` with a typed handler annotation
  (`task_id: int`) is captured as `str` by the router and re-coerced to
  the annotation at call time by `_adapt_handler` — the tutorial pattern
  in `docs/getting-started/first-app.md` — but boot-time validation
  raised `ConfigurationError` on the spec/annotation mismatch under
  `app.run()`/`app.serve()`. The converter/annotation type-match check
  now applies only to explicit `{param:converter}` segments, where the
  router itself promises the converted type; those still fail fast at
  boot on a mismatch.
- **`blackbull.fault_injection` API reference link** — a docstring
  pointed at a git-ignored `.claude/` path and broke on the published
  API reference; it now points at the shipped docs.

## [0.49.4] — 2026-07-10

### Fixed

- Request lifecycle events fire once across native and external-ASGI transports.
- HTTP/2 request_completed includes real status, byte count and duration fields.
- Compiled-regex routes no longer fail registration; regex-source strings
  are rejected instead of silently misrouting.
- A failing app_shutdown hook sends lifespan.shutdown.failed.

## [0.49.3] — 2026-07-09

### Security and fixes

- HTTP/1.1 chunk-size and trailer lines are capped at 8 KiB. Oversized lines,
  bare-LF trailers and prohibited framing/routing/authentication/content
  trailer fields receive 400.
- Tightened Content-Length and rejected underscore-confusable framing fields.
- Missing Host on HTTP/1.1 receives 400; HTTP/1.0 may omit it. Unsupported
  HTTP major versions receive 505; HTTP/1.x-compatible minors remain accepted.
- HTTP/1.0 Expect: 100-continue is ignored; the body is read without an interim response.
- HTTP/2 stream-limit refusal consumes/decompresses a fragmented field block
  before REFUSED_STREAM, preserving connection HPACK state.

## [0.49.2] — 2026-07-08

### Fixed

- HTTP/2 inbound credit follows application consumption. A stalled consumer
  closes its inbound window rather than overflowing a window-respecting peer's
  recipient queue. Retirement restores unused connection credit.
- Malformed chunk-size tokens/extensions and chunk-data delimiters receive
  400 and close instead of a 500 or silent acceptance.
- Absolute request targets override mismatched Host and route by origin path.
  OPTIONS * answers 204 with Allow; other asterisk methods receive 400.
  CONNECT receives 501; raw non-ASCII request-target bytes receive 400.
- Userinfo in Host and duplicate Content-Type are rejected. Non-final or
  duplicate chunked receives 400; unsupported transfer codings receive 501.
- X-Forwarded-Prefix is trusted only through TrustedProxy after peer
  verification, not directly from wire headers.
- Inbound HTTP/2 window overruns emit h2_inbound_window_budget cap records.

## [0.49.1] — 2026-07-07

Correctness patch — the HTTP/1.1 and HTTP/2 bug fixes from the 2026-07-07
comprehensive audit (Sprints 61 + 62). No new features and no public-API
removals; two small additions to the public API are noted below. Every fix
ships with a regression test (`tests/unit/test_audit_sprint61.py`,
`tests/conformance/http2/test_audit_sprint62.py`).

### Fixed

HTTP/1.1 + request handling:

- **Chunked bodies split across TCP segments** are now reassembled whole — the
  chunked path reads chunk-data with `readexactly`, not an up-to-`n` read
  (RFC 9112 §7.1). *(audit 1.1)*
- **A raising `app_startup` hook** now emits `lifespan.startup.failed` instead
  of silently killing the lifespan task; `LifespanManager.__aenter__` races the
  startup ack against the task so a failed startup can no longer hang the server
  forever. *(audit 1.3)*
- **Double-response splice**: `HTTP1Sender` drops response events once a
  response has completed, so a handler that raises *after* completing can no
  longer splice a second response onto the connection (mirrors the H2 sender's
  post-`END_STREAM` drop). *(audit 1.4)*
- **Non-WebSocket `Upgrade:` tokens** (e.g. curl's `Upgrade: h2c`) are ignored
  rather than crashing dispatch and closing with no reply (RFC 9110 §7.8).
  *(audit 1.5)*
- **Keep-alive framing desync**: an unread request body is now drained (bounded)
  or the connection is closed before the next pipelined request. *(audit 1.6)*
- **Truncated uploads**: `read_body` raises the new `ClientDisconnected` on a
  mid-body disconnect instead of returning a partial upload as if whole; the
  gRPC bridge maps it to `CANCELLED`. *(audit 1.11)*
- **Malformed JSON / dataclass request bodies** raise `HTTPException(400)`
  instead of surfacing as a 500. *(audit 1.12)*
- **A mid-path `{name:path}` wildcard** is rejected at registration time rather
  than silently mis-routing. *(audit 1.13)*
- **The WebSocket handshake** rejects an absent/malformed `Sec-WebSocket-Key`
  with 400 (RFC 6455 §4.2.1). *(audit 1.15)*

HTTP/2 flow control + lifecycle:

- **Connection-level flow control** now uses one shared send window: every
  stream sender references a single `ConnectionWindow`, so N concurrent streams
  debit one stream-0 budget instead of each spending a full 65535-byte window.
  A strict peer (nghttp2, grpc-go) no longer sees a connection
  `FLOW_CONTROL_ERROR` + GOAWAY under concurrency (RFC 9113 §6.9.1). The
  connection `WINDOW_UPDATE` handler credits the shared window once and wakes
  all senders. *(audit 1.2; `stream_window_size` is now a plain int — refactor
  2.5)*
- **GOAWAY early-return** now signals recipients, so stream tasks blocked in
  `receive()` get `http.disconnect` and the connection can drain instead of
  wedging. *(audit 1.8)*
- **Closed-stream tracking is bounded** (LRU cap + high-water mark), so a
  long-lived connection cycling millions of streams no longer leaks memory.
  *(audit 1.9)*
- **A PRIORITY frame** naming an unknown dependency parents under the root
  instead of crashing the frame loop. *(audit 1.10)*
- **A single-frame HEADERS on an already-open stream** is treated as trailers
  (clean end-of-stream), not respawned as a second request over the live
  recipient/task. *(audit 1.14 #1)*
- **Oversized-frame guard**: `receive()` rejects a frame whose declared payload
  exceeds `SETTINGS_MAX_FRAME_SIZE` before buffering it — no 16 MiB allocation
  on an attacker-declared length. *(audit 1.14 #3)*

### Security

- **`H2FaultServer`'s production guard** now checks the real signal
  (`BLACKBULL_ENV=production`, with the `BB_PRODUCTION` override retained); the
  previous `BB_PRODUCTION`-only check was a no-op in production. *(audit 1.22a)*
- **`make_self_signed_h2_context`** registers a finalizer that removes its
  tempdir, so the unencrypted private key no longer accumulates in `/tmp`.
  *(audit 1.22b)*

### Added (public API)

- `ClientDisconnected` — raised by `read_body` on a mid-body client disconnect
  (carries the `.partial` bytes read so far).
- `HTTPException` — a status-carrying exception (`.status` / `.detail`) that the
  dispatcher turns into the corresponding HTTP response.

## [0.49.0] — 2026-07-07

Sprint 60 — completing the gRPC **transport** (the dependency-free gaps; no
protobuf on the wire).

### Added
- **Client-streaming and bidirectional-streaming gRPC** — all four RPC kinds are
  now served over the ASGI bridge (no dedicated actor). A request-streaming
  handler takes an async iterator of messages (`request_iter`); the request axis
  is auto-detected from the first parameter name (or set explicitly via
  `client_streaming=`). An incremental Length-Prefixed-Message de-framer
  reassembles messages across `http.request` events. Real grpcio interop tests
  for `stream_unary` and `stream_stream`.
- **gRPC gzip message compression** (`blackbull/grpc/compression.py`) — compressed
  requests (`grpc-encoding: gzip`, per-message Compressed-Flag) are decompressed
  with a decompression-bomb guard (bounded output); the server advertises
  `grpc-accept-encoding: identity,gzip` and gzip-compresses responses over a
  threshold (`BB_GRPC_COMPRESS_MIN_BYTES`, default 1 KiB) when the client accepts
  gzip and it shrinks the message. An unsupported encoding → `UNIMPLEMENTED`.
- **Fuller `GrpcContext`** — `time_remaining()` (from `grpc-timeout`), `peer()`
  (grpc-style `ipv4:host:port` / `ipv6:[host]:port`), `invocation_metadata()`, and
  `send_initial_metadata()` to flush leading response metadata (initial HEADERS)
  before the first message.

### Fixed
- **WINDOW_UPDATE(0) on empty END_STREAM DATA** (RFC 9113 §6.9) — a zero-length
  DATA frame (grpcio closes a client-streaming request this way) no longer credits
  a 0-byte window increment, which strict clients treat as a protocol error and
  drop the connection.

## [0.48.1] — 2026-07-05

### Fixed
- **IPv6 requests returned an empty reply** (RFC 3986 §3.2.2) — parsing a
  bracketed IPv6 Host header (`[::1]:8100`) with a naive `split(b':')` produced
  `int(b'')` → `ValueError`, which propagated past `HTTP1Actor.run` and closed
  the transport with no response bytes. Every IPv6 request saw "empty reply from
  server" even though the TCP handshake succeeded; IPv4 on the same host worked.
  Host parsing now understands the bracket form and falls back to the default
  port on a missing/invalid port. This unblocks deployment behind IPv6-only
  reverse proxies (e.g. Alwaysdata, whose proxy connects over `::`).
- **IPv6 `scope['client']` / `scope['server']` were 4-tuples** — `AF_INET6`
  `getpeername`/`getsockname` return `(host, port, flowinfo, scope_id)`; these
  are now truncated to the ASGI-required `(host, port)` 2-tuple.

## [0.48.0] — 2026-07-04

### Added

- Async stream/file logging batches records, default 64; batch size is floored
  at 2. Partial batches flush after BB_LOG_BATCH_TIMEOUT_MS, default 5 ms, and
  teardown drains remaining records. BB_ASYNC_LOGGING=0 flushes per record;
  syslog remains per datagram.
- BB_LOG_FORMAT=json emits structured records, with access fields at the top
  level; plain text remains the default.
- BB_SYSLOG_ADDR=host:port selects UDP syslog; an invalid address warns and
  falls back to stderr.
- BB_LOG_FILE selects an append file opened after fork per worker. Syslog
  overrides it; an unopenable path warns and falls back to stderr.
- Custom access-log handlers and filters retain the standard logging path.
- Added the default-off BB_H2_CONN_BUFFER_US experiment, later removed in
  0.58.0. It is not a current setting.

## [0.47.0] — 2026-07-03

### Added
- **Server-streaming gRPC** — a gRPC handler may now be an async generator that
  `yield`s response messages (`async def m(request, context): yield ...`); the
  registry auto-detects the streaming form (override with
  `grpc.method(path, streaming=True)`). The status rides the trailing HEADERS
  frame after the last message; a failure before the first message is a clean
  Trailers-Only error, one after is reported in trailers. The generator is
  finalized (its `finally` runs) on client cancellation, and `grpc-timeout`
  bounds the whole stream. Unary handlers are unchanged. Verified with a real
  `grpcio` `unary_stream` client, including the 5000-message flow-control shape.
  Client-/bidi-streaming remain unsupported (they need a streamed request).
- **`scope_completed` event** — a guaranteed, cross-protocol terminal event
  emitted once per ASGI scope (HTTP request, WebSocket connection, or gRPC
  call), on success or error, under any server. It is the application-level
  completion event (distinct from the server-level `request_completed`
  telemetry), and the home of the resource-cleanup hook.
- **Blocking observers** — `@app.on(name, blocking=True)` adds a third event
  delivery mode: awaited in registration order (so cleanup completes within the
  event's lifetime) yet isolated (a failing handler cannot break the emitter or
  siblings). Pair with `scope_completed` to close a per-request DB session or
  delete a temp file.
- **`app.register_converter(type, fn)`** — extend simplified-handler return
  coercion so a handler can `return my_orm_object`; the registry is empty by
  default so the common return paths pay nothing. Direct and decorator forms.
- **Real-client gRPC interop conformance** — a new
  `tests/conformance/grpc/test_grpc_real_client_h2c.py` suite drives BlackBull's
  unary gRPC over a real h2c socket with an actual `grpcio` client (success,
  every error status, large-response flow control, and concurrent multiplexed
  calls). It is the only test that puts a spec-strict external gRPC client on
  the wire; a dedicated docker-free `grpc-interop` CI job runs it on every
  push/PR (install with `pip install 'blackbull[grpc-interop]'`).
- **Pre-fork warm-up hooks** — `@app.on_warmup` registers a coroutine that runs
  **once in the master, before the listening socket is created and before
  workers fork**, so every worker inherits the warmed heap (PEP 659
  specialization, primed codecs/TLS) via copy-on-write. `app.drive_asgi(scope,
  body=, n=)` drives the ASGI dispatch path in-process (no socket) to fault in
  code pages, and `blackbull.server.warmup.warm_tls` primes the TLS handshake.
  A no-op with no hooks registered (off by default); `BB_WARMUP_BUDGET_S` caps
  total warm-up time and `BB_WARMUP_TLS_N` the number of in-memory TLS
  handshakes.

### Changed

- Raised default socket backlog from 128 to 1024, still capped by
  net.core.somaxconn.
- Response(headers=...) accepts a mapping or pair list, with str/bytes names
  and values. Malformed shapes raise TypeError at construction.
- Access-log duration is snapshotted before deferred formatting, excluding
  queue latency; structured extra fields remain eager.
- gRPC handler isolation catches Exception, while CancelledError,
  KeyboardInterrupt, SystemExit, GeneratorExit and other BaseException
  subclasses propagate to honor cancellation and cleanup.

### Fixed
- **gRPC Trailers-Only framing (real-client interop)** — unary gRPC error
  responses now carry `grpc-status` in a *trailing* HEADERS frame instead of a
  non-terminal HEADERS frame followed by an empty `END_STREAM` DATA frame. A
  spec-strict third-party client (grpcio, grpc-go) reads the status only from a
  HEADERS frame with `END_STREAM` or a trailing HEADERS frame, so the old shape
  decoded **every** error — `INTERNAL`, `PERMISSION_DENIED`, `UNIMPLEMENTED`, …
  — as `UNKNOWN` ("Stream removed (Data frame with END_STREAM flag received)").
  BlackBull's own `HTTP2Client` was lenient about the framing, which hid the bug
  until a real gRPC client (`ghz`/grpcio) exercised the wire path. The success
  path was already correct; only the error/Trailers-Only path changed.

## [0.46.0] — 2026-06-30

Sprint 57 — **gRPC** (the next protocol after MQTT) plus three supporting
HTTP/2 hot-path items.

### Added
- **Unary gRPC over HTTP/2** (`blackbull.grpc`): `GrpcServiceRegistry`,
  `GrpcStatus` / `GrpcError`, the Length-Prefixed-Message codec
  (`encode_message` / `decode_messages`), and the ASGI bridge
  (`serve_grpc` + `GrpcContext`). Enable with `app.enable_grpc(registry)`;
  gRPC requests (`content-type: application/grpc`) multiplex onto the same
  HTTP/2 port as REST and WebSocket. Served through the existing ASGI bridge
  (reusing the `http.response.trailers` emit path for `grpc-status`) — no new
  protocol Actor. Protobuf is not a dependency; handlers exchange raw message
  bytes. Optional `blackbull[grpc]` extra. Docs: `docs/guide/grpc.md`;
  example: `examples/grpc_server.py`.
- **`app.get_routes()` + `RouteInfo`** — public, stable route introspection
  (replaces reaching into `app._router._route_info`).

### Changed / Performance
- **`frame-assembly-fast-path` Tier 2**: `build_response_headers` /
  `build_trailers` in `server/sender.py` encode response HEADERS straight to
  wire bytes, bypassing the receive-oriented `Headers` object on the send
  path. All four response-HEADERS emitters use them; byte-for-byte equivalent
  to the prior `Headers.save()` path. `build_trailers` is the gRPC
  `grpc-status` trailers basis.
- **`copy-reduction-http2`**: non-padded DATA frames skip the BytesIO
  read-copy in `Data.__init__` (P2); CONTINUATION reassembly uses an in-place
  bytearray extend instead of O(n²) `bytes +=` (P3).

### Fixed
- **HTTP/2 large-payload flow-control deadlock** (three pre-existing
  transport bugs surfaced by gRPC conformance, affecting any bidirectional
  exchange over the 65535-byte initial window): the `HTTP2Client` now emits
  `WINDOW_UPDATE` for received DATA so the server's send window is replenished;
  `HTTP2Sender._write_data` no longer loses a `WINDOW_UPDATE` that arrives
  between the window check and `Event.clear()` (lost-wakeup race); and a
  `WINDOW_UPDATE` / `RST_STREAM` arriving on a stream we already closed with
  END_STREAM is now silently ignored per RFC 9113 §5.1 instead of being
  answered with `RST_STREAM` (which tore the client's stream down early).
- **Lifespan shutdown teardown race**: `LifespanManager.__aexit__` no longer
  hangs when the lifespan task is cancelled out from under it during
  `asyncio.run`'s interpreter teardown — it races the shutdown acknowledgement
  against task completion and drains the task's `finally` blocks.
- **RFC 9113 §8.2.1 field validation** (header-injection hardening): HTTP/2
  field names containing a control octet, uppercase letter, `DEL`, or an
  interior colon, and field values containing `NUL` / `CR` / `LF`, are now
  rejected as malformed instead of being forwarded. New `field_name_is_valid`
  / `field_value_is_valid` helpers in `protocol/frame_types.py`.

---

## [0.45.0] — 2026-06-27

Sprint 56 close — **DX consolidation** (no new protocol; gRPC stays queued).
A MINOR of additive developer-experience and perf items: `BLACKBULL_*` env-var /
`.env` resolution for `run()`, `RedirectResponse`, `read_json` / `read_text`
body helpers, HTTP/1.1 `Content-Length` body streaming, and two pay-for-what-you-use
hot-path wins (cached request-listener check, lazy per-connection cap counter).

### Added
- **`BLACKBULL_*` environment-variable + `.env` resolution for `app.run()`.**
  The deploy-time settings — `BLACKBULL_PORT` / `CERT` / `KEY` / `UNIX_PATH` /
  `RELOAD` — now resolve with documented precedence: explicit `run(...)` argument
  → `BLACKBULL_*` env var → `.env` file → bound `AppConfig` → built-in default
  (see `blackbull.config.resolve_run_config`). `.env` loading is gated behind a
  new optional extra `blackbull[dotenv]` (no new hard dependency); without it,
  resolution from the real process environment still works. One INFO line per
  non-default deploy setting is logged at startup on the `blackbull.config`
  logger, naming each value's source (key paths are logged, never contents).
  `BLACKBULL_*` is the deployment namespace; `BB_*` remains the tuning namespace.
- **`RedirectResponse`** — `Response` convenience subclass that sets a `Location`
  header and a 3xx status (default `302 Found`), completing the
  `JSONResponse` / `StreamingResponse` family. Exported from `blackbull`.
- **`read_json` / `read_text`** — request-body helpers wrapping `read_body`.
  `read_json(receive)` returns the parsed JSON value or `None` on empty / invalid /
  undecodable bodies; `read_text(receive, encoding='utf-8')` decodes with
  `errors='replace'` so malformed bytes never raise. Both exported from `blackbull`.
- **`BB_BODY_CHUNK_SIZE` — streamed HTTP/1.1 `Content-Length` request bodies.**
  A `Content-Length` body is now delivered to the ASGI app as successive
  `http.request` events of at most `BB_BODY_CHUNK_SIZE` bytes (default 64 KiB,
  must be > 0; `more_body: True` until exhausted) instead of one
  `readexactly(content_length)` allocation — capping per-connection buffering and
  letting the app start work before the whole body arrives. The exact-bytes
  contract is preserved (a short body still raises `IncompleteReadError`).

### Changed
- **Cached request-listener check on the request hot path.** `RequestActor.run()`'s
  `has_any_request_listeners()` fast-path guard no longer re-scans the six
  request-lifecycle events on every request; the result is cached against a new
  `EventDispatcher.generation` counter (bumped on `on` / `intercept`) and
  recomputed only when listeners change — effectively once, at startup. Behaviour
  is identical, including for listeners registered after the first request.
- **Lazy per-connection cap counter (`connection-accept` fast path).** The
  `CapHitCounter` and its `os.urandom` connection id are now built only if a cap
  actually fires (`_LazyCapHitCounter`). On the keep-alive / healthy path this
  removes a `getrandom(2)` syscall, an allocation, and a flush from every accepted
  connection; cross-task propagation and cap-hit logging are unchanged.

---

## [0.44.1] — 2026-06-26

HTTP scales across workers alongside a stateful single-owner protocol; added AsyncAPI 3.0 documentation for MQTT taps.

### Changed
- **Hot-path copy + logging reduction (no behaviour change).** Three low-risk
  perf wins on the HTTP/1.1 and HTTP/2 hot paths: `read_body()` collects chunks
  and joins once (single-chunk bodies returned with no copy at all);
  `HTTP1Actor._read_headers()` accumulates the header block in a `bytearray`
  (amortised O(1)) instead of the O(n²) `bytes +=`; and the eager per-frame
  logging on the H2 frame-assembly path (`frame.py` / `frame_types.py` /
  `stream.py`) is now lazy `%`-args or `isEnabledFor`-guarded, so nothing is
  formatted or concatenated when the log level is off. DEBUG output is unchanged
  when DEBUG is on; two valueless per-frame traces were dropped.
- **`RequestActor` fast path when no listeners are registered.** When no Level B
  request-lifecycle event handler is registered (the default), `RequestActor.run()`
  now calls the ASGI app directly, skipping the `EventAggregator` indirection
  (~4 async frames/request that Sprint 53 added for the MQTT broker pattern).
  Benefits HTTP/1.1 and HTTP/2 (both dispatch through `RequestActor`). The
  aggregator path is still taken the moment any listener — including an
  `error`-only one — is present.
- **`PrefixReader.readuntil()` short-circuit.** Once the protocol-detect prefix
  is drained (the common keep-alive case), `readuntil` delegates straight to the
  underlying reader, skipping the per-call buffer bookkeeping.

### Added
- **`AsyncAPIExtension` — AsyncAPI 3.0 docs for the MQTT broker.** Parallel to
  `OpenAPIExtension` (and coexisting with it), it serves an AsyncAPI 3.0
  document describing the app's `@mqtt.on_message` topic taps at
  `/asyncapi.json`, plus a CDN-hosted HTML viewer at `/asyncapi` (no new Python
  dependency). Each tap filter becomes a channel (the `{name}`-preserved filter
  as its address); each callback a `receive` operation. Generated lazily, so
  taps registered after the extension are still documented. `MQTTExtension`
  gains a public `iter_subscriptions()` accessor so the generator never reaches
  into private handler state. Payloads are opaque bytes for now (a `schema=`
  fast-follow is planned). `from blackbull.mqtt import AsyncAPIExtension`.
- **HTTP scales across workers alongside a stateful protocol (MQTT).**
  `app.run(port=8000, workers=4)` with, e.g., `MQTTExtension(port=1883)` no
  longer forces the whole process to a single worker. The master binds the
  protocol port once and hands it to **worker 0** only — the broker keeps its
  single owner (required by the MQTT 5 spec) while HTTP runs on every worker. A
  crashed worker 0 is respawned and re-inherits the still-open listener.
  Auto-reload (`--reload`) with a port-bound protocol still pins `workers=1`
  (the exec socket-handoff does not yet carry protocol listeners).

### Fixed
- **`BB_SOCKET_REUSEPORT` is now honoured on the HTTP listener.** The setting
  existed (`env.py`, CLI TOML mapping) but was never passed through
  `Server.open_socket()` to `create_dual_stack_sockets()`, so `SO_REUSEPORT`
  was silently inert on the bound HTTP sockets. Plumbed through (the stateful
  protocol port is still bound *without* it, by design — a single owner).
- **`WebSocketActor` no longer swallows `asyncio.CancelledError`.** `run()`
  caught `BaseException` (to isolate the connection from app/protocol errors),
  which also swallowed cancellation — so cancelling a WebSocket task completed it
  *normally* and reported the cancellation through `on_error` instead of
  propagating it. It now re-raises `CancelledError` before the generic handler
  (mirroring `HTTP1Actor`); the disconnect/close cleanup still runs in `finally`.
  (CodeQL `py/catch-base-exception`.)

## [0.44.0] — 2026-06-25

Combined release of Sprint 50 through Sprint 54 (see the Versioning note above).
Sprints 50–52 debut the Non-ASGI bridge and the first protocol to ride it — a
pure-Python MQTT 5 broker.  Sprints 53–54 rebuild that broker on the actor model
and make the connection dispatcher fully protocol-agnostic so the next protocol
adds zero hardcoded branches.

### Added
- **`{name}` topic captures for MQTT taps (Sprint 54).**
  `@mqtt.on_message(topic='sensors/{room}/temperature')` matches `{room}` as one
  level (like `+`) and injects it into the callback as a keyword argument,
  mirroring HTTP path params.
- `AbstractReader.at_eof()` (default `False`; `AsyncioReader` delegates to the
  underlying stream) so a long-lived raw-protocol read loop can detect peer
  close instead of relying solely on task cancellation.
- `Actor` accepts an optional `inbox_maxsize` (default `0` = unbounded) for a
  bounded inbox, enabling explicit overflow policies such as the `TapActor`'s
  drop-newest.
- **Generic extension mechanism.** `blackbull.extension.Extension` is the base
  class for plugins (`extension_key`, `init_app(app)`, optional async
  `startup`/`shutdown`); `app.add_extension(ext)` is the single registration
  seam on the core — it calls `init_app`, wires lifecycle into the
  `app_startup`/`app_shutdown` lifespan events, and returns the instance for
  chaining.  It duck-types on `init_app`, so legacy extensions keep working.
  `OpenAPIExtension` is retrofitted onto the base class as a second reference.
  This keeps `BlackBull` protocol-agnostic: a protocol is added by passing its
  extension to `add_extension`, never by editing the core class.  See
  `docs/guide/extensions.md`.
- **MQTT 5 broker sidecar (Sprint 52).** A pure-Python MQTT 5 broker runs on the
  Non-ASGI bridge alongside HTTP.  It is a **non-core "bridge" protocol** — it
  lives in its own `blackbull.mqtt` subpackage (distinct from the core HTTP
  family in `blackbull.protocol` / `blackbull.server`) and is opt-in via the
  `blackbull[mqtt]` extra, structured for later extraction to a standalone
  `blackbull-mqtt` package without core changes.  `blackbull.mqtt.messages` provides
  the 15 control-packet dataclasses, `encode_packet` / `decode_packet`, the full
  MQTT 5 property system (§2.2.2.2), reason codes, and `topic_matches_filter`.
  `MQTTActor` (`blackbull.mqtt.actor`) is the per-connection broker:
  CONNECT/CONNACK (protocol-level check → `0x84`), SUBSCRIBE/UNSUBSCRIBE,
  PUBLISH at QoS 0/1/2 with their acknowledgement flows, retained messages,
  Will (LWT) delivery on abnormal disconnect, keep-alive PING, and Clean
  Start / Session Present semantics.  The broker is wired in as
  `MQTTExtension`: `mqtt = app.add_extension(MQTTExtension(port=1883))`, with
  `@mqtt.on_message(topic=…)` tapping the broker's routing via an async
  `(topic, payload)` callback; `MQTTProtocolDetector` recognises the CONNECT
  first byte (`0x10`) for shared-port sniffing.  See `docs/guide/mqtt.md` and
  `examples/mqtt_broker.py`.
- **Non-ASGI protocol bridge (Sprint 50).** `app.raw_handler(name, *, port=…)`
  / `app.register_protocol_handler(...)` register a raw-TCP protocol that speaks
  the wire directly, alongside HTTP on other ports.  A `RawActor` drives the
  byte stream; see `docs/guide/raw-protocols.md` and `examples/echo_tcp.py`.
- **Unified `ProtocolRegistry` (Sprint 50).** Connection dispatch is now
  registry-driven (`Http1Binding`, `Http2Binding`, `RawBinding`) instead of a
  hardcoded `_dispatch()`; `ASGIServer` is reorganised and re-exported as
  `Server`.  Non-disruptive — all HTTP/1.1, HTTP/2, and WebSocket paths behave
  identically.
- **Protocol-agnostic Level B events (Sprint 50).** `EventAggregator` gains
  `on_connection_accepted(protocol=…)`, `on_connection_closed`,
  `on_message_received`, and `on_message_sent`, so observers can hook raw
  protocols, not just HTTP requests.
- **`ProtocolDetector` shared-port dispatch (Sprint 51).** Raw bindings may
  carry a detector consulted after the cleartext-HTTP chain, enabling a raw
  protocol to share a port with HTTP (the foundation for Sprint 52 MQTT).

### Changed
- **MQTT broker rewritten to the actor model (Sprint 53).** The procedural
  `MQTTActor` + process-global broker state (`_topic_router` / `_session_store`
  / `_retained_store`) are replaced by two `Actor`s: a single supervisor/
  lifespan-owned `BrokerActor` that owns *all* routing/session/retained state
  (serial inbox ⇒ no locks, no shared mutable state) and one
  `MQTTConnectionActor` per connection (its inbox is the sole socket writer; a
  reader loop forwards control packets to the broker). `serve_connection` wires
  the two; `MQTTExtension` owns the broker and starts/stops it on
  startup/shutdown. No user-facing wire behaviour changes — the conformance
  suite is unchanged. This makes MQTT — the reference bridge protocol — a
  first-class citizen of BlackBull's actor model, the template for future
  protocols.
- **`on_message` taps now receive a single `blackbull.mqtt.Message`**
  (`topic`/`payload`/`qos`/`retain`/`properties`) instead of `(topic, payload)`,
  mirroring how `@app.on` hands an observer one `Event`.
- **MQTT taps now dispatch on a decoupled `TapActor` by default (Sprint 54).**
  The connection *offers* each message to a single lifespan-owned `TapActor` and
  returns immediately, so a slow tap can no longer back-pressure delivery or the
  broker (the Sprint 53 inline dispatch did). The `TapActor`'s inbox is bounded;
  on overflow the newest message is dropped and a running dropped-count is logged
  — taps are best-effort observability, not a reliable delivery path.
  `MQTTExtension(tap_mode='inline')` restores the inline behaviour, and
  `tap_queue_size=` tunes the bound.
- **MQTT module split (Sprint 54).** The flat `blackbull/mqtt/actor.py` is broken
  into `broker.py` (`BrokerActor` + the Level A messages), `connection.py`
  (`MQTTConnectionActor`, `PacketFramer`, `serve_connection`), `tap.py`
  (`Message`, `Tap`, `TapActor`), and `extension.py` (`MQTTExtension`,
  `MQTTProtocolDetector`). Public imports from `blackbull.mqtt` are unchanged.
- Will (LWT) delivery on abnormal disconnect no longer relies on the old
  keep-globals-forever crutch: the long-lived `BrokerActor` outlives connection
  actors, so a peer's Will routes to live subscribers during teardown by
  construction. The broker now ends a connection on real EOF.
- `MQTTConnectionActor`'s read loop now frames packets through a small
  incremental `PacketFramer` (Sprint 54): it decodes straight off its internal
  buffer (no whole-buffer `bytes(...)` copy per attempt) and treats an incomplete
  packet as "await more bytes", dropping a byte to resync only on a genuine
  decode error.

### Fixed
- **MQTT subscription options now persist across reconnect (§3.1.2.11).** The
  broker stored each subscription as a `(filter, qos)` pair, silently dropping
  the No Local / Retain As Published / Retain Handling options — so a client
  reconnecting with Clean Start = 0 lost them. `BrokerActor` now keeps
  `session['subscriptions']` as `(filter, qos, options)` tuples (and a
  re-SUBSCRIBE to an existing filter replaces it per §3.8.4).
- **Shared-port MQTT detection no longer hangs.** A CONNECT packet with no CRLF
  in its first bytes used to ride the HTTP `readuntil(b'\r\n')` detection read
  and block until the slowloris timeout when MQTT shared an HTTP listener. The
  dispatcher now peeks a tiny protocol-agnostic discriminator, so the broker is
  recognised on the CONNECT's first byte. (Port-bound MQTT was never affected.)
- **`connection_closed` now fires for HTTP connections too.** Previously only
  raw/non-ASGI (MQTT) connections emitted `connection_closed`; HTTP connections
  emitted `connection_accepted` but never the matching close event. The
  lifecycle is now symmetric for every protocol, and the event carries the
  served protocol name (`http1` / `http2` / the binding name) and duration.
  **Behaviour change:** an `@app.on('connection_closed')` handler will now also
  receive HTTP connection events.

## [0.43.2] — 2026-06-22

### Fixed

- **Middleware `send` wrappers received `Response` objects instead of ASGI
  dicts.**  The `_wrap_send` adapter was installed at the outermost layer
  (`BlackBull.__call__`), but `send` flows handler→outward, so it normalised
  *last* — after every middleware had already seen the raw object.  A
  middleware that wrapped `send` and inspected `msg['type']` therefore crashed
  with `TypeError: 'Response' object is not subscriptable` whenever a handler
  returned a `dict`/`str` (auto-`Response`) or called `send(Response(...))`.
  Fix: install `_wrap_send` at the *handler boundary* in `_dispatch`, so
  everything above the route handler observes plain ASGI dicts.  (The defect
  shipped in 0.43.0; it surfaced only in 0.43.1 once the lifespan-startup crash
  it hid behind — the beartype forward-ref bug — was fixed.)

## [0.43.1] — 2026-06-21

### Fixed

- **`Router.validate()` — forward-ref annotation crash on lifespan startup.**
  Route handlers annotated with string types (`'str'`, `'int'`, etc.) or compiled
  under `from __future__ import annotations` (PEP 563) caused a `SyntaxError`
  inside beartype's code generator (`${FORWARDREF:str]?}` — mismatched bracket),
  which surfaced as `RuntimeError: Lifespan startup failed` for all integration
  tests and the production `app.run()` path.
  Fix: resolve annotations via `typing.get_type_hints()` before passing to
  `die_if_unbearable`, and catch `BeartypeException` (beartype's base error class)
  as a defensive fallback for any other internal beartype code-gen failure.
  Affected `beartype` ≥ 0.22.8; no beartype version change required.

## [0.43.0] — 2026-06-20

### Added
- **`AppConfig` — declarative startup config.** A frozen dataclass holding
  exactly the parameters `run()`/`serve()` accept (port, TLS, workers,
  queue depths, reload, …).  `BlackBull(config=AppConfig(...))` declares the
  server settings once; `app.run()` resolves each setting **explicit arg →
  bound config → built-in default**.  Additive — existing programmatic
  startup is unchanged.  Exported as `blackbull.AppConfig`.
- **`blackbull serve` — zero-code static file server.** `blackbull serve
  [DIR]` serves a directory over HTTP/1.1 (and HTTP/2 when `--certfile` /
  `--keyfile` enable TLS) with ETag / `304` conditional requests, a
  directory index, and precompressed-sibling negotiation — a drop-in
  upgrade over `python -m http.server`.  The existing `blackbull
  module:attr` runner is unchanged.
- **`StaticFiles` directory index.** New opt-in `index=` parameter on
  `StaticFiles` and `app.static()` (default off): a request resolving to a
  directory serves the named file (e.g. `index.html`) when present, guarded
  by the same realpath + traversal check.

## [0.42.3] — 2026-06-19

**HTTP/2 perf: deferred HEADERS write coalesces HEADERS + DATA into one TCP segment.**

`HTTP2Sender` now buffers the `http.response.start` HEADERS frame internally
and flushes it together with the first `http.response.body` DATA frame in a
single `write()` call.  For single-body responses that fit within the current
flow-control windows and `max_frame_size`, this halves the number of `drain()`
calls per response and eliminates the inter-frame TCP segment gap produced by
the previous eager-write path.

Wire order is unchanged: HEADERS precedes DATA per RFC 9113 §8.1.  Date header
auto-injection (RFC 9110 §6.6.1) is preserved on all paths — bytes, ASGI event,
and trailers.

## [0.42.2] — 2026-06-19

**RFC 9113 compliance fix: stream_id==0 validation for RST_STREAM and PUSH_PROMISE.**

Two frame types were missing the stream_id==0 connection-error check required
by RFC 9113: RST_STREAM (§6.4) and PUSH_PROMISE (§6.6).  A misbehaving client
sending either frame type targeting the connection stream (stream_id==0) would
not have been caught and rejected.  Both checks are now enforced alongside the
existing HEADERS, CONTINUATION, DATA, and PRIORITY checks.

The implementation consolidates all six stream-only checks from four
individual `if` tests into a single `frozenset` lookup (`_STREAM_ONLY_FRAME_TYPES`),
and similarly replaces a per-frame tuple allocation in `_frame_loop` with a
class-level `frozenset` (`_FRAME_SIZE_CONNECTION_ERROR_TYPES`).

### Fixed

- `HTTP2Actor`: RST_STREAM and PUSH_PROMISE frames with `stream_id == 0` now
  raise a connection error per RFC 9113 §6.4 and §6.6 respectively.

## [0.42.1] — 2026-06-18

**Sprint 47: Custom HTTP Method Support (Proposal 009 Phase 1).**

Routes can now be registered and dispatched using non-IANA HTTP method
strings such as `BREW`, `PROPFIND`, and `WHEN` from RFC 2324 / RFC 4918.
Previously, any method not in `http.HTTPMethod` was rejected at dispatch
time with an immediate 405; the router never had a chance to match.

Key changes:

- `app.py` dispatch: `HTTPMethod(scope['method'])` `ValueError` now keeps
  the raw string and continues to the router instead of short-circuiting
  to 405.  IANA methods still resolve to the `HTTPMethod` enum value.
- `router.py`: `isinstance(x, HTTPMethod)` guard removed from `route_fn`;
  `methods` annotation broadened to `str | HTTPMethod | Iterable[str | HTTPMethod]`
  on all public registration surfaces (`RouteGroup.route`, `BlackBull.route`,
  `Router.route_fn`, `Router.route`, `BaseRouter.route`).
- RFC 9110 §5.6.2 token validation added at registration time: strings
  that are not valid HTTP tokens (e.g. `'BREW METHOD'` with a space) raise
  `ValueError` early.
- `blackbull-htcpcp` extension unblocked: `BREW`, `PROPFIND`, and `WHEN`
  routes now register and dispatch without the previous `try/except HTTPMethod`
  workaround; the three `xfail(strict=True)` tests are promoted to passing.

## [0.42.0] — 2026-06-16

**Sprint 46 close: deliberate-misbehaviour toolkit.**

A new top-level module — `blackbull.fault_injection` — that lets
test suites drive deliberately bad HTTP/1.1 against a real server
or serve deliberately bad HTTP/2 to a real client.  The scenario /
oracle surface that lived under `blackbull.client` in Sprint 45 is
promoted into a first-class public API, joined by a new HTTP/2
programmable fault server (`H2FaultServer`) with a named catalogue
of canned misbehaviours, an optional TLS path so the server can be
driven by httpx or curl, and a `[fault-injection]` install extra
that pulls in the optional dependencies.

This release also restructures `README.md` around the toolkit and
refreshes `SECURITY.md` (supported versions + in-scope modules).

### Added

- **`blackbull.fault_injection` public module** — a single
  namespace for the two directions of protocol fault injection.
  Re-exports the HTTP/1.1 client-side scenario / oracle / category
  surface previously at `blackbull.client.scenario` /
  `blackbull.client.scenario_oracle`, plus the new HTTP/2
  server-side surface below.  Refuses to start when `BB_PRODUCTION`
  is set so a deliberate-misbehaviour code path cannot fire in a
  production deployment.
- **`H2FaultServer`** (`blackbull/fault_injection/h2_server.py`) —
  a programmable HTTP/2 server built directly on `hpack` + the raw
  RFC 9113 frame layer (no use of BlackBull's own HTTP/2 actor —
  the point is to misbehave in ways the conformant stack would
  refuse to emit).  Accepts a `ScenarioH2` step list of
  `SendFrame` / `SendRawBytes` / `WaitForClientFrame` / `Sleep` /
  `Abort` / `CloseGracefully` and replays it against the connected
  client.
- **HTTP/2 fault catalogue** (`blackbull/fault_injection/catalogue.py`) —
  four spec-grade scenario constructors covering distinct failure
  modes: `half_closed_stream_no_data`, `exhausted_window_zero_initial`,
  `settings_max_frame_size_below_minimum`, `headers_continuation_dropped`.
  Each carries a docstring naming the expected client-side
  observable.
- **TLS support for `H2FaultServer`** — new `ssl_context=` kwarg
  on the server plus a `make_self_signed_h2_context()` helper
  (`blackbull/fault_injection/_tls.py`) that mints an ephemeral
  RSA-2048 self-signed cert (SAN `DNS:localhost,IP:127.0.0.1`,
  ALPN `[h2, http/1.1]`).  Required for any client that only
  speaks HTTP/2 via ALPN over TLS (httpx, curl, browsers).
  `server.url` advertises `https://` when an SSL context is
  provided.
- **`[fault-injection]` install extra** — `pip install
  'blackbull[fault-injection]'` adds `cryptography` (the TLS
  helper) and `httpx[http2]` (the canonical client example).
  `H2FaultServer` itself only depends on the stdlib; users driving
  it over plaintext h2c can skip the extra.
- **`examples/scenario_h1_fault_injection.py`** — HTTP/1.1
  scenarios driven against stdlib `http.server` in a background
  thread.  Four scenarios: `well_formed_request`,
  `slowloris_trickle`, `partial_headers_idle`,
  `abort_after_request_line`.
- **`docs/guide/fault_injection.md`** — full tutorial covering
  the install extra, the two directions, the TLS quick-start, and
  a `pytest.parametrize`-shaped fixture pattern that fans the
  catalogue across a client under test.

### Changed

- **`examples/scenario_h2_fault_injection.py`** — rewritten to use
  httpx (`http2=True` over TLS) instead of a synthetic-byte test
  client.  Each catalogue scenario now demonstrates a distinct,
  named real-client error, making the example genuinely
  instructive.
- **`README.md`** restructured per the narrative proposal: leads
  with a one-sentence value prop, drops the reader into Hello
  World with curl output, rewrites the "Why BlackBull" bullets as
  benefits, gives fault injection its own section, moves the
  Early Alpha warning to after the feature tour, ends with a CTA.
  Adds an Event API section and a `websocket` row to the
  middleware table.  Fixes stale links (`docs/guide.md` →
  `docs/guide/index.md`, `docs/ActorDesign.md` →
  `docs/about/internals.md`).
- **`SECURITY.md`** — supported versions moved to 0.41.x + 0.40.x
  (was stuck at 0.28.x for thirteen MINOR releases).  In-scope
  list now covers the `blackbull.fault_injection` safety locks
  (`BB_PRODUCTION`, `allow_remote=`).  Out-of-scope deps cleaned
  up: removed `h2` (never a runtime dep), added the optional
  extras (`brotli`, `zstandard`, `uvloop`, `watchfiles`).

### Compatibility

Additive on the public Python surface — no existing import path
breaks, no behaviour of previously shipped APIs changes.
`blackbull.client.scenario` / `blackbull.client.scenario_oracle`
still resolve as deprecation shims emitting `DeprecationWarning`;
removal floor is v0.45.0 / 2026-09-16 per the project's
deprecation policy.  New surface (`blackbull.fault_injection.*`)
is public and stable from this release forward.

## [0.41.0] — 2026-06-16

**Sprint 45 close: HTTP/2 SSE with proper backpressure.**

Real-demand streaming pattern (LLM token streams, log tails)
shipped on the existing HTTP/2 sender + flow-control path
touched by Sprint 38 trailers.  Simplified-handler shape:
`async def stream(): yield ...` returning an async generator is
auto-wrapped in a `StreamingResponse`; a new
`EventSourceResponse` subclass adds WHATWG Server-Sent Events
formatting on top of the same iterator-driven pipeline.  No
protocol-level work was needed — `HTTP2Sender._write_data`
already blocks on the per-stream / per-connection
flow-control credit (RFC 9113 §6.9) so each `yield`
naturally throttles to the credit the peer has granted.

### Added

- **`EventSourceResponse`** (`blackbull/response.py`) — formats
  each yielded item per the WHATWG SSE grammar.  Accepts
  `str`, `bytes`, or `Mapping` (with optional `data` /
  `event` / `id` / `retry` keys).  Auto-emits
  `Content-Type: text/event-stream` and
  `Cache-Control: no-cache`; both overridable via the
  `headers=` argument.  Multi-line `data` strings split into
  one `data:` field per line per the spec; non-string `data`
  values are JSON-serialised.
- **Async generator return type** for simplified handlers
  (`blackbull/router.py`) — a route that returns an
  `async def stream(): yield ...` generator is now wrapped
  automatically.  A returned `StreamingResponse` (or any
  subclass, including `EventSourceResponse`) is passed
  through verbatim so it can drive `scope/receive/send`
  directly.
- **`docs/guide/streaming.md`** — covers the simplified async-
  generator shape, the `StreamingResponse` / `EventSourceResponse`
  classes, the HTTP/1.1 (drain-based) and HTTP/2
  (flow-control-credit-based) backpressure models with a
  pointer to the unit test that proves the stall+resume
  behaviour experimentally, and a comparison table for
  picking between SSE, WebSocket, and plain chunked HTTP.
- **`examples/sse_token_stream.py`** — end-to-end demo: a
  browser EventSource page subscribing to a `/sse` endpoint
  that fakes LLM tokens, plus a `/raw` endpoint showing the
  bare async-generator handler shape.

### Compatibility

Additive surface — no existing handler shape changes
behaviour.  The new async-generator branch sits ahead of the
existing `bytes` / `str` / `dict` / `Response` dispatch in
`_adapt_handler`; handlers that used to raise `TypeError` on a
generator return now succeed.

## [0.40.1] — 2026-06-15

**Patch release: cap-hit observability follow-ups.**

Two correlation / resilience gaps in the Sprint 44 cap-hit
logger, addressed in a single inter-sprint patch.  Sprint 45
(HTTP/2 SSE with proper backpressure) remains the next sprint
and is unaffected.

### Added

- Every `blackbull.caps` record (first-hit, intermediate
  summary, and graceful-close summary) now carries a
  `connection_id` field in `record.extra`.  The id is an
  8-character hex string auto-generated per
  `CapHitCounter` and accessible via the new
  `CapHitCounter.connection_id` property.  Pass an explicit
  string to `CapHitCounter(connection_id=...)` when integrating
  with an upstream correlation system.  Lets log aggregation
  pipelines (SIEM / Loki / Datadog) join records from a single
  connection even when `peer` is shared across many clients
  behind a NAT / CGNAT.  Resolution order on the emission path:
  explicit `connection_id=` kwarg → active counter's id → None.
- `CapHitCounter` gains two dirty-flush triggers so a
  connection torn down by RST (or any abnormal close that skips
  the graceful `flush()` path) still emits a summary for
  suppressed hits:
    - **Threshold trigger** (`flush_threshold=`, default 100)
      — after this many suppressed hits on any single cap, emit
      one intermediate summary per non-zero cap and reset
      counts.  Defends against an attacker that RSTs after
      every cap-hit to suppress summaries entirely.  Set to 0
      to disable.
    - **Interval trigger** (`flush_interval=`, default 60.0 s)
      — an asyncio timer task lazily armed on the first
      suppressed hit emits + resets after this many seconds if
      any cap has suppressed hits.  Cancelled on every reset
      (threshold trigger, timer fire, or graceful `flush()`).
      Set to 0 to disable.
- Intermediate summaries carry the marker text "(connection
  still open)" in the message so subscribers can distinguish
  them from the graceful-close summary without inspecting
  state.

### Compatibility

`CapHitCounter()` is backwards-compatible — all new parameters
are keyword-only with sensible defaults.  Existing call sites
in `blackbull/server/connection_actor.py` need no change; the
counter auto-generates a `connection_id` and arms the
dirty-flush triggers transparently.

## [0.40.0] — 2026-06-15

**Sprint 44 close: cap-hit observability.**

Every user-tunable resource cap in BlackBull (header sizes, the
four timeouts, connection cap, WebSocket frame cap, HTTP/2
stream caps, compression in-flight, and the HTTP/2 per-stream
queue) now emits one `WARNING`-level record on the new
`blackbull.caps` logger when it rejects traffic.  Before this
sprint a cap firing was silent — the peer saw a 503 / CLOSE 1009
/ RST_STREAM / dropped event but operators got nothing.  The
1 MiB WebSocket frame default that shipped in v0.35.0 and was
caught by the v0.39.0 conformance lane is the kind of regression
this surfaces immediately.

A single misbehaving peer cannot flood the log: each
`ConnectionActor` carries a `CapHitCounter` bound on a
`contextvars.ContextVar`, so the first hit per
`(connection, cap)` logs in full and subsequent hits are
silently counted; one summary record per suppressed cap fires
on connection close.

### Added

- `blackbull/server/cap_log.py` — the single emission point
  `log_cap_hit()` plus `CapHitCounter` with the
  first-hit-then-summary rate-limit pattern.  `CapHitCounter.bind()`
  is a context manager that installs the counter on a
  `contextvars.ContextVar`; `ConnectionActor.run()` does this
  once per connection so every actor / stream / recipient task
  spawned under it picks up the counter without constructor
  plumbing (TaskGroup children inherit the context automatically).
- `tests/unit/test_cap_log.py` — 15 unit tests covering the
  helper in isolation: emission, rate limiting, summary on
  flush, ambient binding, child-task inheritance via TaskGroup.
- `tests/unit/test_cap_log_sites.py` — coverage gate: one test
  per inventory cap plus a parametrised static audit that fails
  CI if a future PR adds a `BB_*` cap to the inventory list
  without wiring a `log_cap_hit('<cap>', ...)` call.

## [0.39.1] — 2026-06-15

**Patch release: two cross-platform bug fixes surfaced via the
proposals folder.**

Inter-sprint patch — no sprint scope change.  Two reproducible
defects reported by external triage notes were both verified
against current `master` and fixed in the smallest possible
diff.  Sprint 44 (cap-hit observability) remains the active
sprint and is unaffected.

### Fixed

- `blackbull/server/server.py` — `SocketManager` no longer
  crashes on platforms where `socket.AF_UNIX` is undefined
  (notably some Windows builds where the `socket` module ships
  without Unix-domain socket support).  The attribute is now
  resolved via `getattr` once at context entry; sockets are
  compared against the sentinel only when it is non-`None`.
  Before the fix, every accepted connection raised
  `AttributeError: module '_socket' has no attribute 'AF_UNIX'`
  on those platforms, making BlackBull unusable.
- `blackbull/response.py` — `Response(..., headers=[('Foo', 'bar')])`
  with `str`-typed tuple elements is now accepted.  The
  constructor coerces both key and value to ASCII `bytes`
  (per RFC 9110 §5.5) on the way in so the sender's later
  `b''.join(parts)` no longer raises
  `TypeError: sequence item N: expected a bytes-like object,
  str found`.  Bytes-typed tuples continue to pass through
  unchanged.  Non-ASCII input raises `UnicodeEncodeError` at
  construction time rather than letting obs-text bytes onto
  the wire.

## [0.39.0] — 2026-06-15

**Sprint 43 close: conformance lane.**

The h2spec + Autobahn external conformance suites are now wired
into CI alongside a new docker-free regression replay of the
HTTP/1.1 differential user-corpus.  A push or PR to `master`
triggers
[`conformance.yml`](https://github.com/TOKUJI/BlackBull/blob/master/.github/workflows/conformance.yml)
on a fresh `ubuntu-latest` runner; the README's *RFC conformance*
badge tracks workflow status, and per-run artefacts (h2spec
JUnit XML, Autobahn `index.json`, pytest output) are attached
for 30 days.  A weekly cron run catches upstream container /
binary-release regressions between pushes.

### Added

- `.github/workflows/conformance.yml` — three-job workflow
  running h2spec (RFC 9113 + RFC 7541), Autobahn|Testsuite (RFC
  6455 + RFC 7692), and the docker-free corpus replay on push,
  PR, and weekly cron.
- `tests/conformance/http1/test_h1_user_corpus_replay.py` —
  reads each `diff_*.meta.json` sidecar in
  `tests/conformance/http1/fuzz/user-corpus/`, sends the
  recorded `wire_request_latin1` to a live in-process
  BlackBull, and asserts the response status still matches the
  recorded `blackbull_status`.  Runs in well under a second
  with no Docker dependency.  Complements the full nginx-
  oracle differential test (which still requires Docker and so
  skips on most CI runners).
- `bench/conformance/h2spec_app.py` — minimal HTTPS+HTTP/2
  fixture for h2spec, matching the shape of `autobahn_app.py`
  so the CI workflow can start a self-contained conformance
  server.

### Changed

- WebSocket inbound-frame payload cap default raised from **1 MiB
  to 64 MiB** and made configurable via the new
  `BB_WS_MAX_FRAME_PAYLOAD` env var.  The cap itself (Sprint 39
  v0.35.0) is the right defense against an adversary advertising
  a 2^63 - 1 payload to OOM the server; the original 1 MiB
  *value* was conservative enough to silently regress
  Autobahn|Testsuite 9.1.4-9.1.6 / 9.2.4-9.2.6 / 9.3.9 / 9.4.9
  (4–64 MiB single- and fragmented-message cases) that BlackBull
  passed pre-v0.35.0.  The Sprint 43 conformance CI lane
  surfaced the regression on its first run — exactly the
  function the lane was wired in for.  64 MiB matches the
  largest Autobahn 9.x case while still bounding per-connection
  memory; lower for stricter exposure (e.g. 1 MiB matching the
  `python-websockets` default).
- `docs/about/conformance.md` gains a *Verifying your fork
  stays RFC-correct* section with a five-step recipe (pytest →
  corpus replay → h2spec → Autobahn → CI push) and a *Docker-
  free regression replay* subsection under the differential
  corpus discussion.  The coverage-summary table now reflects
  CI coverage for h2spec / Autobahn / RFC 8441.
- `README.md` gains the *RFC conformance* badge linking to the
  workflow runs.  No peer-framework claims (per
  `feedback_public_docs_humble`).

## [0.38.0] — 2026-06-14

**Sprint 42 close: prove the extension surface.**

The Sprint 40 `init_app(app)` convention now has a real second
implementation living outside the BlackBull repo: the
[`blackbull-session`](https://github.com/TOKUJI/blackbull-session)
package on PyPI.  Packaging the existing in-tree `Session` middleware
as a separate distribution was the proving exercise — the convention
survived contact with a real cross-repo release cycle, OIDC trusted
publishing, dependency floor selection, and a deprecation cycle, and
no convention adjustments were needed.

### Added

- `docs/guide/extensions.md` gains a *Patterns and pitfalls from real
  extractions* appendix, capturing concrete decisions from the
  `blackbull-session` packaging (dependency floor, public middleware
  helpers, eager+deferred construction, the `extension_key` class
  attribute, `app` as first positional argument, the
  `blackbull[testing]` dependency for downstream test suites, and the
  recommended deprecation cycle).
- `docs/guide/extensions.md` gains a *Common extension categories*
  fair-treatment section, listing reasonable shapes for sessions,
  authentication, authorisation, observability, rate limiting,
  caching, database integration, background tasks, admin panels, CORS
  / CSRF, WebSocket helpers, and static / template engines.  No
  endorsements — the framework does not curate a "blessed extension"
  registry.

### Deprecated

- `blackbull.middleware.Session` now emits `DeprecationWarning` on
  construction.  Migrate to `pip install blackbull-session` and
  `from blackbull_session import SessionExtension`.  The in-tree
  form will be removed no earlier than BlackBull v0.41 (and not
  before 2026-07-14) — see the
  [Patterns and pitfalls](https://github.com/TOKUJI/BlackBull/blob/master/docs/guide/extensions.md#deprecating-an-in-tree-class-youre-extracting)
  section for the deprecation-window policy.

### Changed

- `examples/ChatServer/chatserver.py` migrated from the in-tree
  `Session` middleware to `SessionExtension`, demonstrating the
  `pip install blackbull-session` adoption path.
- `docs/guide/middleware.md` Session section rewritten to lead with
  the `blackbull-session` extension; an admonition documents the
  deprecation and removal target.

## [0.37.0] — 2026-06-14

**Sprint 41 close: OpenAPI as the reference implementation of the
`init_app(app)` extension convention.**

Most of the OpenAPI surface (`generate_spec`, `swagger_ui_html`, v1
router introspection, v2 type → JSON-schema synthesis with dataclass
support, the user guide, and 30 unit tests) was already in tree from
earlier work.  Sprint 41 closes the remainder: the public
`OpenAPIExtension` class, an `openapi-spec-validator` conformance
check, and the doc + example updates that make this the canonical
example of Sprint 40's extension convention.

### Added
- `blackbull.openapi.OpenAPIExtension` — the in-tree reference
  implementation of the `init_app(app)` extension convention.
  Supports both the eager `OpenAPIExtension(app, ...)` and deferred
  `ext = OpenAPIExtension(...); ext.init_app(app)` construction styles
  documented in the extensions guide.  Raises `RuntimeError` with
  module attribution when another extension is already registered
  under `app.extensions['openapi']`.  Retains handler references on
  `self` so the registered routes survive past `init_app` return.
- `tests/unit/test_openapi.py`: +6 `TestOpenAPIExtension` cases
  (deferred / eager / `docs_path=None` / collision / same-instance
  idempotency / `enable_openapi` parity) plus 2 conformance cases
  that validate the generated spec against `openapi-spec-validator`
  for both the fixture app and a dataclass-driven app.
- `openapi-spec-validator` added to the `[testing]` extra so the
  conformance check runs with `pip install -e '.[testing]'`.

### Changed
- `BlackBull.enable_openapi(...)` refactored to a thin delegating
  wrapper around `OpenAPIExtension`.  Behaviour and signature are
  unchanged; the core convenience method is now written in terms of
  the public extension surface — the same shape third-party authors
  use.
- `examples/SimpleTaskManager/app.py` switched from
  `app.enable_openapi(...)` to `OpenAPIExtension(app, ...)` to
  demonstrate the reference form in a real end-to-end app.

### Migration risk
Zero.  `BlackBull.enable_openapi(...)` signature and behaviour are
unchanged; `OpenAPIExtension` is purely additive.

## [0.36.0] — 2026-06-14

**Sprint 40 close: slim extension surface.**

### Added
- `BlackBull.extensions: dict[str, object]` — namespace for
  third-party integrations following the `init_app(app)`
  convention.  Empty at construction; extensions write themselves
  into it under a documented key.
- `app.on_error(int)` — accepts a plain `int` HTTP status code
  in addition to `HTTPStatus` and exception classes.  Coerced to
  `HTTPStatus` internally; ergonomic shortcut for extension code
  that already uses raw status codes.

## [0.35.0] — 2026-06-14

**Sprint 39 close: RFC 8441 interop, default-on safety guards,
HTTP/2 + WebSocket security hardening.**

Sprint 39 closed the RFC 8441 (WebSocket-over-HTTP/2) interop
gap with a public client, then layered in the safety guards
needed before the eventual `BB_H2_ENABLE_WEBSOCKET` default
flip — plus three security-hardening fixes for pre-existing
exploitable gaps in the HTTP/2 and WebSocket paths.  One of
those fixes (server-side connection-level `WINDOW_UPDATE` on
inbound DATA) was surfaced during the WS-over-H2 64 KiB interop
test but turned out to affect any HTTP/2 upload past 65,535
cumulative bytes per connection — pre-Sprint-39 hangs on
plain HTTP/2 POST workloads above that boundary.

### Security

- **HTTP/2 CONTINUATION header-block size cap** (high severity).
  `HTTP2Actor._on_continuation_frame` previously appended every
  CONTINUATION payload to `header_frame.raw_block` with no size
  limit; an attacker could flood the server with CONTINUATION
  frames until OOM.  Mirror the HTTP/1.1 `BB_HEADER_MAX_TOTAL`
  budget (64 KiB default) and emit `RST_STREAM(ENHANCE_YOUR_CALM)`
  (RFC 6585 §5 / RFC 9113 §7) on over-cap streams — the same
  error code nginx and Envoy use.
- **WebSocket frame payload size cap** (medium severity, requires
  established WebSocket connection).  `WebSocketRecipient._read_loop`
  did not bound the declared payload length; a post-handshake
  adversary could advertise a 2**63 - 1 payload (RFC 6455 §5.2
  maximum) and the server would attempt to buffer it.  New
  `_MAX_FRAME_PAYLOAD` class attribute (default 1 MiB) +
  `max_frame_payload` constructor parameter — the check fires
  *before* any body bytes are read off the wire, raises
  `FramePayloadTooLarge` from `read_payload`, and the recipient
  translates it into `CLOSE(1009)` (MESSAGE_TOO_BIG).
- **HTTP/2 inbound RST_STREAM rate limit** (high severity —
  CVE-2023-44487 "Rapid Reset").  Per-second rolling counter on
  inbound `RST_STREAM` frames.  Over `_RST_RATE_LIMIT=20/s`, the
  connection is closed with `GOAWAY(ENHANCE_YOUR_CALM)`; a fresh
  handshake is required to retry.  The check is placed before
  stream-state validation so both the canonical attack shape
  (`HEADERS`+`RST_STREAM` cycles) and abusive RSTs on idle
  streams count toward the budget.

### Added

- **`BB_H2_WS_MAX_STREAMS_PER_CONNECTION`** (default `5`) caps
  concurrent WebSocket (Extended CONNECT) streams per HTTP/2
  connection.  Defends against stream-exhaustion DoS: without this
  cap, an attacker can hold up to `BB_H2_MAX_CONCURRENT_STREAMS`
  (default 100) idle WS streams per connection across an unbounded
  `BB_MAX_CONNECTIONS` (default 0).  `0` disables the cap (no upper
  bound beyond `BB_H2_MAX_CONCURRENT_STREAMS`).  Only meaningful
  when `BB_H2_ENABLE_WEBSOCKET=1`.  Exceeded requests receive
  `RST_STREAM(REFUSED_STREAM)`; the cap is per-connection, not
  global.
- **`blackbull.client.WebSocketH2Client` / `WebSocketH2Session`** —
  public RFC 8441 client built on `HTTP2Client` and BlackBull's own
  `ws_codec.encode_frame`.  Splits outgoing WebSocket payloads
  across multiple H2 DATA frames at `max_frame_size`, emits
  `WINDOW_UPDATE` for stream + connection-level receive flow control,
  and runs the Extended CONNECT handshake through a small
  `register_raw_stream` mechanism on `HTTP2Client`.

### Fixed

- **Server-side connection-level `WINDOW_UPDATE` on inbound DATA**
  (RFC 9113 §6.9.1).  `HTTP2Actor._on_data_frame` previously
  credited only the stream-level window when delivering a DATA
  frame, leaving the connection-level receive window depleting
  toward zero across requests.  Any single request body — or
  cumulative inbound across a keep-alive H2 connection — past
  65,535 bytes stalled waiting for credit that never came.  The
  server now sends both `WINDOW_UPDATE(stream_id, length)` and
  `WINDOW_UPDATE(0, length)` after delivery.  Surfaced during the
  WS-over-H2 64 KiB interop test; the bug was broader than RFC 8441
  and affects any large H2 upload.
- **`HTTP2WSReader` unbounded buffer growth**.  Without a cap,
  ``put_DATAFrame`` credited every incoming DATA frame's window
  even when the WS actor wasn't draining — a misbehaving peer
  could grow ``_buffer`` without bound.  Now caps at ``max_buffer``
  (default 1 MiB) with a credit-on-drain backpressure model: bytes
  are always buffered (no silent loss — the peer's window already
  debited on the wire), but ``WINDOW_UPDATE`` is withheld while
  over the cap and replayed once ``readexactly`` drains back
  under it.  `_on_data_frame` recognises the
  `backpressures_via_credit` marker so the backpressure path
  doesn't `RST_STREAM` the connection; recipients without the
  marker keep the legacy `ENHANCE_YOUR_CALM` semantics.

## [0.34.0] — 2026-06-13

**Sprint 38 close: cross-protocol parity.**

Two of the same family of HTTP/1.1 ↔ HTTP/2 inconsistencies, one
direction in each path — closed in one sprint.

### Added

- **HTTP/2 response trailers** (`http.response.trailers`).  The
  HTTP/2 sender at `blackbull/server/sender.py` now emits a
  `HEADERS` frame with `END_STREAM | END_HEADERS` and regular
  fields only (no pseudo-headers, per RFC 9113 §8.1).  Previously
  this event logged `HTTP2Sender: unhandled event type` and was
  silently dropped — an ASGI 3.0 conformance gap and the
  prerequisite primitive for any future gRPC work.  Receive-side
  trailers (scope-passed-to-handler) remain out of scope.
- **`BB_REQUEST_TIMEOUT` on the HTTP/1.1 path.**  Previously the
  env var applied only to HTTP/2 streams (via
  `HTTP2Actor._spawn_stream_task`'s `asyncio.wait_for` wrapper);
  the HTTP/1.1 path ran handlers unbounded.  Now the HTTP/1.1
  keep-alive loop wraps each dispatch with the same
  `asyncio.wait_for` guard.  On expiry the server emits
  `408 Request Timeout` with `Connection: close` (and synthesises
  the response cleanly when the handler had only buffered
  `http.response.start` without flushing it to the wire) and
  closes the connection — no keep-alive across a timed-out
  request.  `0` (the default) preserves the pre-Sprint-38
  unbounded behaviour.
- **Defensive `END_STREAM`-already-sent guard on `HTTP2Sender`.**
  RFC 9113 §8.1 — frames after `END_STREAM` are a connection
  error.  If an ASGI application erroneously sends another
  `http.response.body` / `http.response.start` /
  `http.response.trailers` event after the response is complete,
  the sender now logs a warning and drops the event rather than
  writing a frame the peer would treat as a protocol violation.
  Control-plane frames (`WINDOW_UPDATE`, `RST_STREAM`, `GOAWAY`,
  …) bypass the guard since the framework needs to send those
  after the response ends.

### Fixed

- **`HTTP1Sender` per-request state was sticky across keep-alive
  requests.**  The sender is constructed once per TCP connection
  and reused across N keep-alive requests, but
  `_started`/`_chunked`/`_buffered_status`/`_buffered_headers`/
  `_expect_trailers` were never reset between requests.  After
  the first response, the `_started` flag stayed `True`, which
  caused the new `BB_REQUEST_TIMEOUT` synthesis to silently skip
  the 408 emit on a second-or-later keep-alive request (because
  the timeout branch checks `if not send._started`).  Reset
  inline in HTTP1Actor's keep-alive loop alongside the existing
  `send._head_mode` / `send._log_record` resets.  Pre-Sprint 38
  this had no externally observable effect because no caller
  consulted `_started`; the new timeout path required it.
- **`HTTP1Actor._dispatch_request` was swallowing
  `CancelledError`.**  The aggregator path's
  `try: await request_actor.run() except BaseException: return
  False` deliberately catches handler errors to keep the
  keep-alive loop alive — but `asyncio.wait_for`'s cancellation
  mechanism IS a `CancelledError`, so the swallow silently
  turned timeouts into normal close-without-response.  Inserted
  `except asyncio.CancelledError: raise` ahead of the
  `BaseException` catch so `wait_for` sees the cancellation and
  raises `TimeoutError` to the outer keep-alive loop.

## [0.33.1] — 2026-06-12

**Brotli default quality aligned with documented dynamic-content
usage.**

The brotli library's own default — used implicitly by the
`Compression` middleware in 0.33.0 and earlier — is quality 11,
designed for build-time / static pre-compression of assets that
will be served thousands of times from disk.  Applied to live
dynamic responses, q=11 spends 5–15 ms of CPU per response on
small payloads, saturating the event loop under any load.

This release sets the dynamic-response default to **q=4** and
makes the value configurable.  The fix follows the brotli
library's intended usage modes (q=4–6 dynamic, q=11 offline
static) rather than introducing a benchmark-mode toggle.

### Changed

- **Brotli default quality lowered from 11 to 4** for the
  `Compression` middleware's dynamic-response path.  q=4 matches
  Google's and Cloudflare's recommendation for dynamic content;
  q=5 matches Apache `mod_brotli`'s default; q=6 matches nginx
  `ngx_brotli`'s default.  q=11 remains the right pick for
  build-time pre-compression of static sibling assets (`.br`
  files served from disk) — never on live responses.

  Configurable via `BB_BROTLI_QUALITY` (env var) or
  `Compression(brotli_quality=...)` (constructor kwarg).
  Behavioural wire output is unchanged (still valid brotli);
  only CPU cost on the request path drops.

### Added

- `BB_BROTLI_QUALITY` env var and `Settings.brotli_quality`
  field.  Documented in
  [`docs/reference/env-vars.md`](docs/reference/env-vars.md).

## [0.33.0] — 2026-06-12

**Sprint 37 — defaults reset to RFC / kernel baselines; static
body cache becomes opt-in.**

This release moves BlackBull's defaults from a benchmark-tuned
posture to RFC 7540 / Linux kernel baselines, so a fresh install
behaves predictably regardless of host tuning state and the
framework can stand on its architecture alone.  The previous
tuned values are preserved as documented production
recommendations.

### Changed

- **`StaticFiles` body cache is now opt-in** (default
  `cache=False`).  `app.static(url_prefix, root_dir)` reads files
  from disk on every request unless explicitly opted in via
  `app.static(url_prefix, root_dir, cache=True)`.  Sibling
  existence (for `.br` / `.zst` / `.gz` precompressed serving) is
  recomputed per-request when the cache is off; memoised when on.
  Most production deployments terminate static traffic at nginx
  or a CDN and won't notice — standalone setups that previously
  benefitted from the in-process cache should opt in to keep
  prior performance.  See
  [`docs/guide/static-files.md`](docs/guide/static-files.md) for
  the full discussion.

- **Seven framework defaults reset to platform baselines**:

  | Setting | Pre-0.33 | 0.33 | Baseline source |
  |---|---|---|---|
  | `BB_SOCKET_BACKLOG` | 4096 | 128 | kernel `net.core.somaxconn` traditional default |
  | `BB_SOCKET_SNDBUF` | 262144 | 0 | kernel default (unchanged unless set) |
  | `BB_SOCKET_RCVBUF` | 262144 | 0 | kernel default (unchanged unless set) |
  | `BB_SOCKET_REUSEPORT` | True | False | kernel default |
  | `BB_TCP_USER_TIMEOUT_MS` | 60000 | 0 | kernel default (off) |
  | `BB_H2_INITIAL_WINDOW_SIZE` | 1048576 | 65535 | RFC 7540 §6.9.2 |
  | `BB_H2_CONNECTION_WINDOW_SIZE` | 4194304 | 65535 | RFC 7540 §6.9.2 minimum |

  Production deployments that need throughput should set these
  explicitly — the previous values plus per-variable rationale
  are documented under "Performance recommendations" in
  [`docs/reference/env-vars.md`](docs/reference/env-vars.md).

- **`BB_FRAME_YIELD_EVERY`, `BB_COMPRESSION_MAX_INFLIGHT`,
  `BB_KEEP_ALIVE_TIMEOUT` deliberately kept** at their previous
  values (8, `cpu*2`, 5.0 respectively).  These are
  correctness / fairness / safety mechanisms (cooperative-yield
  fairness, compression-offload backpressure cap, keep-alive
  idle timer), not numerical optimisations above a platform
  baseline.

### Added

- `cache` keyword parameter on
  [`StaticFiles.__init__`](blackbull/middleware/static.py) and
  [`app.static()`](blackbull/app.py) — opt in to the in-process
  body cache for standalone deployments that serve static
  traffic directly.

- [`docs/guide/static-files.md`](docs/guide/static-files.md) —
  rewrote "In-memory cache" as an opt-in feature with explicit
  when-to-turn-on / when-to-leave-off guidance.  New
  "Precompressed sibling serving" section documenting
  `.br` / `.zst` / `.gz` lookup as an official feature (same
  pattern as nginx's `gzip_static` / `brotli_static`), including
  the Range-bypass and `Vary: Accept-Encoding` behaviour.

- [`docs/reference/env-vars.md`](docs/reference/env-vars.md) —
  new "Performance recommendations" section that documents the
  pre-0.33 tuned values as production tuning targets with
  per-variable rationale.

### Notes

- **Migration**: standalone deployments serving static files
  directly should pass `cache=True` to `app.static(...)` to keep
  prior performance.  Deployments behind nginx / a CDN are
  unaffected — static traffic doesn't reach the framework on
  that topology.
- **Production tuning**: deployments that previously implicitly
  benefitted from the tuned socket / H/2 window defaults should
  set the recommended env vars explicitly — see
  `docs/reference/env-vars.md` "Performance recommendations" for
  the recipe.
- BlackBull has no production users yet (per `CLAUDE.md`, this
  is a personal learning project) so the default flip doesn't
  break anyone in the wild.

---

## [0.32.0] — 2026-06-11

**Sprint 36 close — `TestClient`, per-stream `__slots__`, ASGI 3.0
compliance fixes.**

This release ships a new public surface
[`blackbull.testing.TestClient`](blackbull/testing.py) for in-memory
ASGI 3.0 testing, applies `__slots__` to the per-HTTP-stream and
per-frame hot path, and fixes three latent bugs that had silently
prevented BlackBull apps from running behind any external ASGI
server (uvicorn, hypercorn, `httpx.ASGITransport`).

### Added

- New module [`blackbull/testing.py`](blackbull/testing.py)
  exposing `TestClient`, `WebSocketTestSession`, and
  `WebSocketDisconnect`.  Synchronous façade over
  `httpx.AsyncClient` + `httpx.ASGITransport` with a dedicated
  background-thread event loop bridging sync calls, the ASGI
  lifespan protocol, and WebSocket sessions.  Full pass-through of
  httpx kwargs (`json=`, `content=`, `data=`, `files=`, `auth=`,
  `params=`, `headers=`, `cookies=`, `timeout=`,
  `follow_redirects=`); cookie / header jars exposed via
  `client.cookies` / `client.headers`.  Streaming WebSocket
  receives via `ws.iter_text()` / `ws.iter_bytes()`.

- `__slots__` on per-stream / per-frame hot-path classes —
  [`Stream`](blackbull/protocol/stream.py),
  [`BaseSender`](blackbull/server/sender.py),
  [`HTTP1Sender`](blackbull/server/sender.py),
  [`HTTP2Sender`](blackbull/server/sender.py),
  [`WebSocketSender`](blackbull/server/sender.py).  Removes the
  per-instance `__dict__` on the per-HTTP/2-stream and
  per-HTTP/1.1-request hot path.

- New doc page [`docs/guide/testing.md`](docs/guide/testing.md)
  leading with the `TestClient` pattern, with worked examples for
  HTTP, WebSocket streaming, lifespan, file upload, auth, timeout,
  and per-request kwargs.

### Fixed

- `BlackBull.__call__` is now correctly ASGI 3.0 compliant under
  external transports.  Three independent bugs that had locked the
  framework to its own server:

  - [`blackbull/app.py`](blackbull/app.py) `_wrap_send` was
    calling the external send with three positional args (the
    BlackBull-internal sender signature).  Now emits standard
    ASGI 3.0 `http.response.start` + `http.response.body` event
    dicts.

  - `scope['headers']` is normalised to a
    [`Headers`](blackbull/headers.py) instance once at the entry
    point.  External transports deliver the standard
    list-of-tuples; BlackBull handlers and helpers
    (`parse_cookies`, `TrustedProxy`, `StaticFiles`) reach into
    `Headers.get` / `.getlist`.

  - [`blackbull/request.py`](blackbull/request.py) `parse_cookies`
    now accepts both the `Headers` shape and the standard
    list-of-tuples — belt-and-braces with the `__call__`
    normalisation.

### Changed

- KNOWN_LIMITATIONS.md now lists user-facing limits and deployment constraints.

- 14 integration test files migrated from `live_server` +
  `httpx.AsyncClient` to `TestClient` (net −271 lines).  Files
  testing the wire (HTTP/2, WebSocket, TLS, chunked streaming,
  static-file serving) stay socket-bound.

### Notes

- The `_wrap_send` fix means BlackBull apps now run unchanged
  under uvicorn / hypercorn / granian / any other ASGI 3.0
  server.  Before this release, they did not — every response
  crashed with a `TypeError` on the external send signature.
- BlackBull's own server is unchanged in behaviour; its internal
  sender already handled the dict event shape on its match arms.
- Second regression test for the Sprint 35 auto-release tooling:
  pushing the `v0.32.0` tag should automatically create the
  GitHub Release from this CHANGELOG section.

---

## [0.31.3] — 2026-06-10

**Static-path perf fix.**  `StaticFiles` + `Compression` middleware
chain on slim container images (`python:3.13-slim`, distroless, etc.)
no longer runs inline brotli at default quality 11 on already-
compressed font payloads.  Slim images ship no system MIME database,
so `mimetypes.guess_type('foo.woff2')` returned `None`,
`StaticFiles` fell back to `application/octet-stream`, and
`Compression`'s skip list did not recognise the type — brotli ran on
~22 KB WOFF2 bodies, blocking the worker for tens of ms per request.

### Changed

- [`blackbull/middleware/static.py`](blackbull/middleware/static.py)
  registers common web-asset MIME types at module import via
  `mimetypes.add_type`: `font/woff`, `font/woff2`, `image/webp`,
  `image/avif`, `application/wasm`.  Idempotent; benefits every
  `mimetypes.guess_type` caller — not just `StaticFiles`.
- [`blackbull/middleware/compression.py`](blackbull/middleware/compression.py)
  adds `font/woff`, `font/woff2`, `application/font-woff`,
  `application/font-woff2` to `_SKIP_CONTENT_TYPES`.  Belt-and-braces
  — the mime fix on its own resolves the deployed case, but the skip
  list keeps the middleware honest if a caller hand-sets a font
  Content-Type without the registration happening first.  `font/ttf`
  / `font/otf` / `font/sfnt` are intentionally NOT skipped — those
  are uncompressed font tables that do benefit from gzip / brotli.

### Added

- Phase-trace observability (`BB_PHASE_TRACE=1`) gains finer marks
  inline in the HTTP/1 sender (`start_arm_in`, `start_arm_out`,
  `body_arm_in`, `body_arm_out`) and new `AccessLogRecord` fields for
  request `Accept-Encoding` / `Range` and response `Content-Type` /
  `Content-Encoding`.  Each access-log line gains a
  `req[ae=… range=…] resp[ct=… ce=…]` trailer when phase trace is
  on.  Off by default; no per-request overhead in production.
- `publish.yml` now auto-creates a GitHub Release after the PyPI
  publish job succeeds, sourcing release notes from the matching
  `## [x.y.z]` section in this file.  v0.31.3 is the first release
  exercising this — the Release should appear at
  `https://github.com/TOKUJI/BlackBull/releases/tag/v0.31.3`
  automatically.

### Notes

- No public API change.  No migration needed.
- The static-path perf characteristics improve materially when
  serving WOFF / WOFF2 fonts behind `Compression` middleware on slim
  container images; deployments on hosts with a populated
  `/etc/mime.types` (Debian with `mime-support`, Ubuntu, macOS) were
  already fine and see no change.

---

## [0.31.2] — 2026-06-10

**README documentation links on PyPI now resolve.**  `v0.31.1`'s
README used GitHub-relative paths (`docs/guide.md`, `CHANGELOG.md`,
…) which render correctly on github.com but 404 under
`pypi.org/project/blackbull/`.  Rewritten as absolute
`https://github.com/TOKUJI/BlackBull/blob/master/<path>` URLs.

### Fixed

- Six relative documentation links in `README.md`
  (`docs/about/conformance.md`, `KNOWN_LIMITATIONS.md`,
  `docs/guide.md`, `docs/ActorDesign.md`, two refs to
  `CHANGELOG.md`) now point at GitHub so PyPI's rendered
  project page resolves them.

### Notes

- No code change; no API surface change; no migration needed.

---

## [0.31.1] — 2026-06-10

**Sprint 33 static-path perf fixes reach PyPI.**  `v0.31.0` shipped
on 2026-06-04 and predates Sprint 33's static-middleware work; the
three landed PRs below were on master but never made it into a
published wheel.  Sprint 34's release-management audit surfaced
the gap.  No new code in
this release — just the cut from the correct git revision.

### Changed

- **Static cache documents `stat()`-based invalidation, not
  permanent staleness** (PR #47, `docs(known-limitations): clarify
  static cache is stat-invalidated`).
- **Static cache hits avoid `mimetypes.guess_type()` regex on every
  request** — mime is computed once at cache-store and held in the
  cache entry; `stat()` is throttled by `BB_STATIC_STAT_TTL_S`
  (default 1 s); response body + headers go out as a single
  `writelines()` vectored write instead of two `write()` calls
  (PR #48, `perf(static): cache mime + throttle stat + vectored
  write on cache hit`).
- **Static middleware hot path uses `os.path` instead of
  `pathlib.Path`** — `_root` is a `str`; traversal check is a
  single string-prefix comparison against the pre-computed
  `<root>/` form; precompressed-sibling existence is
  `os.path.isfile(target + suffix)`; `_root: Path` is kept as a
  back-compat property (commit `7b63fbe`,
  `perf(static): replace pathlib with os.path on the hot path`).

### Notes

- Public surface unchanged.  No deprecations; no migration needed.
- `v0.32.0` (Sprint 33 close release) will fold in the
  phase-trace API and Compression pass-through fast-path PRs
  currently in review.

---

## [0.31.0] — 2026-06-04

**Sprint 32 close — HTTP/2 stream-info ASGI extensions.**  Moves
the existing RFC 9218 priority hint from `scope['http2_priority']`
under `scope['extensions']` per ASGI convention and adds a new
HTTP/2 stream-info extension exposing `stream_id` and send-side
flow-control state.  Lays the foundation for future gRPC over
HTTP/2 work; no gRPC code in this release, but a written
assessment is included.

### Added

- **`scope['extensions']['http.response.priority']`** — RFC 9218
  priority hint at the conventional ASGI scope-extensions
  location.  Field name matches gunicorn's beta HTTP/2 surface;
  the *contents* are RFC 9218 urgency/incremental rather than the
  RFC 7540 weight/depends_on tree that RFC 9113 §5.3.2
  deprecated.  Shape: `{'urgency': int 0-7, 'incremental': bool}`.
- **`scope['extensions']['http.response.http2_stream']`** — new
  BlackBull HTTP/2 stream-info extension.  Snapshot at scope
  build time of `{'stream_id': int, 'send_window_remaining':
  int, 'connection_send_window_remaining': int}`.  Peer
  recv-window is intentionally absent (we send WINDOW_UPDATE per
  consumed DATA frame, so there's no scalar to snapshot).
- **`docs/about/grpc-assessment.md`** — written assessment of
  what gRPC over BlackBull would need, what's available today,
  what Sprint 32 unlocks (server-streaming back-pressure
  visibility), and what's still missing for a minimum gRPC
  server.  No commitment; the document is decision input for a
  future sprint.

### Changed

- **`docs/guide/http2.md`** leads with the new
  `scope['extensions']['http.response.priority']` location.  A
  *Migrating from `scope['http2_priority']`* subsection explains
  the rename.
- **`examples/PriorityExample/`** updated to read priority from
  the new extension location.  The example no longer reads
  `scope['http2_priority']`; that key remains populated only for
  the deprecation window.

### Deprecated

- **`scope['http2_priority']`** — the top-level scope key that
  carried the same RFC 9218 urgency/incremental dict.  Still
  populated for backwards compatibility during the v0.31 cycle
  and scheduled for removal in `0.32.0`.  Apps should read
  `scope['extensions']['http.response.priority']` instead.

### Notes for adopters

- **Migrating from `scope['http2_priority']`.**  Replace
  `scope.get('http2_priority', DEFAULT)` with
  `(scope.get('extensions') or {}).get('http.response.priority', DEFAULT)`.
  The dict shape is unchanged.
- **HTTP/1.1 requests** do not advertise the new HTTP/2
  extensions.  `scope['extensions']` will contain
  `http.response.pathsend` (from v0.30) but not
  `http.response.priority` / `http.response.http2_stream`.
- **Window snapshot caveat.**  The send-window fields are taken
  at scope-build time; they shift as the response body streams.
  Live readings (e.g. for iterative gRPC server-streaming
  back-pressure) need a future sprint — see *Open question* in
  `docs/about/grpc-assessment.md`.

## [0.30.0] — 2026-06-04

Added sendfile for uncached static files above 4 MiB on supported cleartext HTTP/1.1 transports.

### Added

- **`http.response.pathsend` ASGI extension** — cleartext HTTP/1.1
  scopes now advertise the standard ASGI extension
  ([asgi.readthedocs.io](https://asgi.readthedocs.io/en/latest/extensions.html#path-send)).
  The application sends `http.response.start` (with Content-Length)
  followed by `{'type': 'http.response.pathsend', 'path': str}`;
  the sender takes responsibility for delivering the file bytes
  via `loop.sendfile`.  TLS connections do NOT advertise the
  extension — `loop.sendfile` raises `NotImplementedError` on SSL
  transports because the kernel can't see the plaintext.  (PR #44)
- **`AbstractWriter.sendfile(file, offset, count)`** — protocol-
  agnostic zero-copy primitive.  Default implementation raises
  `NotImplementedError`; `AsyncioWriter` drains buffered writes
  then calls `loop.sendfile` against the underlying transport.
  Propagates `NotImplementedError` so `HTTP1Sender` can fall back
  to a chunked read+write loop for TLS connections.

### Changed

- **`StaticFiles` middleware large-file path** — when scope
  advertises `http.response.pathsend` AND the response is not 206
  (Range requests carry no offset/count in the extension), the
  middleware emits `http.response.pathsend` instead of the chunked
  `http.response.body` stream.  Cached (small) files are
  unchanged: the bytes are already in Python, so the cache path
  stays the same.

### Notes for adopters

- **No API change.**  Existing apps see zero-copy file serving
  automatically for large files over cleartext HTTP/1.1.  TLS and
  HTTP/2 connections continue using the chunked streaming path.
- **HTTP/2 not affected.**  `h2` frames in user-space; there is
  no kernel path to interleave DATA frames around our HEADERS
  block.  HTTP/2 keeps the existing chunked streaming.
- **Range requests not affected.**  The ASGI pathsend extension
  carries no offset/count, so Range responses keep the chunked
  path that correctly honours `Content-Range`.
- **`KNOWN_LIMITATIONS.md`** — static-file note refreshed to
  reflect the three-way classification (cached / sendfile /
  chunked) while keeping the "front a real CDN for anything
  user-visible" framing.

## [0.29.0] — 2026-06-04

**Sprint 30 close — event-loop integrity under hostile / burst load
(Tier 1 only).**  Supersedes the `0.29.0a1` alpha pre-release: the
custom-protocol path (Tier 1.5, PRs #36 / #37 / #38) shipped in `a1`
behind `BB_USE_CUSTOM_PROTOCOL=False` was **reverted before the
final**. The final release contains no custom-protocol path. See
*Notes for adopters* below for migration from a1.

### Added

- **`BB_WRITE_TIMEOUT`** (default 30 s, `0` disables) — bounds the
  time spent in `StreamWriter.drain()` waiting for the kernel send
  buffer to flush.  Defends against the **slow-read** shape of
  slowloris: a client that reads the response 1 byte/sec eventually
  fills the kernel send buffer and the server's drain blocks
  indefinitely without this timeout.  On timeout the transport is
  force-closed and the failure surfaces as a peer-side
  `ConnectionResetError` for the sender's existing error path.
  (PR #33)
- **`BB_MAX_CONNECTIONS` graceful 503 response** — when the cap is
  reached, new connections now receive HTTP/1.1 `503 Service
  Unavailable` with `Retry-After: 1` before close.  Previously the
  rejection path silently closed the socket, which load-balancers
  interpret as a server crash.  ALPN-h2 connections still close
  without writing (no SETTINGS exchange yet for clean GOAWAY).
  (PR #35)

### Changed

- **`BB_KEEP_ALIVE_TIMEOUT` default lowered from `60` to `5` seconds.**
  Aligns with the industry-standard short-idle default (uvicorn,
  granian, Caddy, Apache, Go `net/http` — all 5 s; gunicorn 2 s).
  60 s was a long-standing outlier that parked ghost / idle
  connection tasks in the loop's `readuntil` for far longer than
  necessary, inflating suspended-task count and amplifying drain
  time on burst-close.  **Behaviour change**: clients that pause
  >5 s between requests on a keep-alive connection will be closed
  and must reopen.  Set `BB_KEEP_ALIVE_TIMEOUT=60` to restore the
  prior default.  (PR #34)
- **`BB_MAX_CONNECTIONS` default raised from `0` (disabled) to
  `1024` per worker.**  Unbounded per-worker concurrency lets a
  single client, burst, or slowloris-class workload park thousands
  of suspended-readuntil tasks on the event loop, amplifying drain
  time on burst-close and inflating worst-case latency.  1024 is
  the typical ceiling for a single asyncio loop; multi-worker
  servers multiply the ceiling (`workers × max_connections`).
  **Behaviour change**: deployments accepting >1024 concurrent
  connections per worker now see HTTP/1.1 503 once the cap is
  reached.  Set `BB_MAX_CONNECTIONS=0` to restore unbounded.
  (PR #35)

### Fixed

- **`AsyncioWriter.close()` no longer awaits `wait_closed()`.**  The
  synchronous `self._sw.close()` already initiates the TCP shutdown
  and schedules the transport's `connection_lost` callback.  Awaiting
  `wait_closed()` afterwards serialised our connection-actor
  coroutine with full transport-close completion, adding 1-3
  event-loop turns per connection.  Under burst-keepalive workloads
  (HttpArena `static` at c=4096) those extra turns multiplied into
  multi-second drains that monopolised the loop and degraded
  throughput on back-to-back wrk runs.  (PR #32)
- **`ConnectionActor.run` drops redundant `asyncio.TaskGroup` wrap.**
  Both HTTP/1.1 (`HTTP1Actor`) and HTTP/2 (`HTTP2Actor`) run their
  protocol-specific logic without spawning sibling tasks at this
  level; HTTP/2 manages per-stream tasks via its own internal
  TaskGroup inside `HTTP2Actor.run()`.  The outer wrap added no
  supervision — just an extra `asyncio.Task` allocation per
  connection (observed 2× alive-task count vs connections in
  diagnostic dumps).  Replaced with a direct `await self._dispatch()`
  + plain `except Exception`.  (PR #32)

### Notes for adopters

- **Default keepalive 60 s → 5 s** matches every other major HTTP
  server.  If your clients legitimately need longer idle periods,
  set `BB_KEEP_ALIVE_TIMEOUT` explicitly.
- **Default max-connections 0 → 1024** caps per-worker concurrency.
  For higher load, set `workers=N` (multi-worker scales the
  ceiling).  `BB_MAX_CONNECTIONS=0` restores unbounded.
- **Migrating from `0.29.0a1`.**  The `a1` alpha shipped a
  `BB_USE_CUSTOM_PROTOCOL` env var (default off) wiring a custom
  `asyncio.Protocol` subclass.  That env var is removed in `0.29.0`;
  anyone who set it explicitly should unset it.  The code is parked
  on `Sprint30-tier1.5-custom-protocol` if you need to keep
  experimenting.

## [0.28.1] — 2026-06-02

**PATCH release — fixes a `Compression` + `StaticFiles` interaction
discovered while preparing the Sprint 29 HttpArena leaderboard
submission.**  Adds precompressed-variant serving so a static-file
workload with `Accept-Encoding: br/gzip/zstd` no longer engages
on-the-fly compression for every request.  Adds backpressure on
the Compression executor so the same workload degrades gracefully
when no precompressed sibling is available instead of collapsing
under burst load.

### Fixed
- **`Compression` middleware emitted duplicate `http.response.start`
  events when the upstream response was already encoded.**  Under
  HTTP/1.1 keep-alive this caused the sender to treat the second
  start as the end of the first response and close the connection
  — visible as a 1:1 success/read-error ratio in `wrk` and a
  ~500× throughput drop on `Accept-Encoding`-bearing static
  workloads.  Now: when `skip_compression` triggers, the start
  event is forwarded inline and the outer code path returns
  early.  Regression test added at
  [`tests/unit/test_compression_backpressure.py::test_skip_path_emits_exactly_one_start_event`](tests/unit/test_compression_backpressure.py).

### Added
- **Precompressed-variant serving in `StaticFiles`.**  When the
  client offers `Accept-Encoding: br | gzip | zstd` and a
  `<path>.br` / `.gz` / `.zst` sibling exists on disk,
  `StaticFiles` serves that file directly with the matching
  `Content-Encoding` header (and `Vary: Accept-Encoding`).  No
  on-the-fly compression on the static hot path.  Server
  preference order matches the `Compression` middleware
  (`br > zstd > gzip`).  Range requests bypass sibling lookup
  to avoid encoded-vs-Range size confusion.  Same pattern as
  nginx `gzip_static`, Caddy `file_server { precompressed }`,
  Apache `mod_negotiation`.
- **`Compression` executor-queue backpressure.**  New
  constructor argument `executor_max_inflight` and env var
  `BB_COMPRESSION_MAX_INFLIGHT` (default
  `max(os.cpu_count() * 2, 4)`).  When at the cap, additional
  eligible responses are served **uncompressed** rather than
  queued.  Prevents the unbounded executor backlog that caused
  the HttpArena `static` profile to collapse to 0 r/s on
  run 2/3 under c=1024.  `0` disables the cap (pre-0.28.1
  unbounded behaviour, if you want it back).
- **`Compression` skips already-encoded responses.**  When the
  upstream response has a `Content-Encoding` header set (e.g.
  by the new precompressed-variant `StaticFiles` path), the
  middleware forwards as-is rather than wrapping again.  Same
  shape Starlette / Caddy / nginx use.

### Changed
- **`StaticFiles` cache key extended** to record content-encoding
  alongside (path, mtime, size).  Different encodings of the
  same file now coexist in the cache as separate entries.

### Notes for adopters
- For `static` content under burst load, the right pattern is to
  ship precompressed `.br` / `.gz` / `.zst` siblings on disk
  (build-time step) and rely on the new variant-serving path.
  Compression on the fly via the `Compression` middleware is
  fine for small dynamic responses but doesn't scale to thousands
  of concurrent requests on large bodies — for that, terminate
  compression at a CDN or reverse proxy.

---

## [0.28.0] — 2026-05-31

**Sprint 28 — Early Alpha readiness.**  First release labelled
*Early Alpha*: the framework now has a soak-tested leak-free
posture and an EC2-reproducible benchmark cross-check against
FastAPI.  API may still break between MINOR versions per
ZeroVer; see [`KNOWN_LIMITATIONS.md`](KNOWN_LIMITATIONS.md) for
the explicit "what's not promised yet" list.

### Added

- Consolidated user-facing protocol and deployment limitations in KNOWN_LIMITATIONS.md.
- CLI --version prints the installed blackbull version and exits 0.

### Changed

- StaticFiles caches bodies up to 4 MiB in a 256-entry per-process LRU;
  larger files stream. Subsequent releases made the body cache opt-in.
- Development error responses include tracebacks; production responses show
  only status and phrase, without exception class or message.

### Fixed
- **Static-file middleware run-2/run-3 collapse to 0 r/s** under
  HttpArena's high-concurrency wrk passes.  Root cause was
  asyncio thread-pool exhaustion (see "Changed" above), not a
  memory leak — RSS climbed because thousands of in-flight scope
  dicts and file descriptors accumulated while waiting on the
  shared executor.
- **`bench/peers/asgi_app.py`** + **`bench/app.py`** — replaced
  `status: 200 / 404` integer literals with `HTTPStatus.OK` /
  `HTTPStatus.NOT_FOUND`.  Cosmetic; no runtime behaviour
  change.

## [0.27.1] — 2026-05-31

Packaging cleanup ahead of first PyPI publish.  Between-sprints PATCH
work per the ZeroVer rule — no `blackbull/` source changes outside
the new PEP 561 marker.

### Fixed
- **`beartype` promoted from `[validation]` optional extra to a hard
  dependency.**  `Router.validate()` imports `beartype.door` at every
  `app.run()` / `app.serve()` boot; with the prior packaging, a cold
  `pip install blackbull` followed by running any app crashed with
  `ModuleNotFoundError: No module named 'beartype'`.  The
  `[validation]` extra is retained as an empty no-op for
  backwards-compatible install commands.

### Packaging
- **Wheel slimmed from 243 → 67 files** (~590 KiB → ~209 KiB).  `[tool.setuptools.packages.find]`
  now `include = ["blackbull*"]` with explicit exclusions for `bench`,
  `tests`, `examples`, `docs`, `site`, `templates`.  Previously the
  wheel shipped benchmark snapshot directories and the full test
  suite, which `pip install blackbull` users had no reason to
  download.
- **PEP 561 typed distribution** — added `blackbull/py.typed` marker
  + `[tool.setuptools.package-data]` entry so downstream type-checkers
  (mypy, pyright) trust the inline annotations.
- **PyPI classifiers** — Development Status, Framework :: AsyncIO,
  License :: OSI Approved :: Apache Software License, Python 3.11 /
  3.12 / 3.13, HTTP Servers topic, Typing :: Typed.
- **Keywords** — `asgi asyncio http http2 websocket web framework
  server`.
- **`project.urls`** expanded — separate Documentation, Changelog,
  Issues entries (previously just two redundant pointers at the
  GitHub repo).

## [0.27.0] — 2026-05-30

Sprint 27 — methodology pin (cascade-multiplier rule) + HttpArena
local-only integration prep.  No optimisation Phase 2: the new
profile data placed the original Sprint 28 candidate (SSL/TLS Python
glue) under deployment-posture conditions and the `httptools` target
sub-cascade, both reclassified accordingly.

### Fixed
- **HTTP/2 query-string scope (`scope['path']`)** — the H/2 `:path`
  pseudo-header was copied verbatim into `scope['path']` including
  any `?query`, and `scope['query_string']` was set to `str` where
  ASGI requires `bytes`.  Router pattern `/json/{count:int}` then
  failed to match `/json/3?m=2.0` and returned 404.  Centralised the
  split into a `_split_h2_path()` helper called from `parse_headers`
  (http + RFC 8441 websocket branches), `Stream.update_scope`, and
  the push-promise scope builder in `http2_actor.py`.  HTTP/1.1 was
  unaffected (its parser already partitions path + query at
  request-line decode time).
- **`Compression` middleware Content-Length** — when the upstream
  handler sets `Content-Length` on the uncompressed body (e.g.
  `StaticFiles`), the middleware previously left the original value
  in place after compressing.  Broke HTTP/1.1 keepalive framing and
  triggered protocol errors on strict HTTP/2 clients.  Now strips
  upstream `Content-Length` and writes the post-compression length.

## [0.26.0] — 2026-05-30

Sprint 26 — deadline subsystem rework.

### Changed

- Deadlines use a shared per-process scanner. Enforcement can lag by one
  BB_DEADLINE_TICK_MS interval, default 300 ms.

### Fixed
- `bench/aws/install.sh` — apt source swapped from
  `us-east-1.ec2.archive.ubuntu.com` to `archive.ubuntu.com` after
  the regional EC2 mirror was observed serving a 14-hour-stale
  `noble-updates/universe/binary-amd64/Packages.xz`.  Tolerate-on-
  failure retained as belt-and-braces.
- `full_ab.sh` — provisioning warnings now log exit code + tail of
  failing log into `orchestrator.log`; `up.sh` retries once after
  partial-state teardown.
- `_pair_bench.sh` — uvicorn bookend now pins `--loop uvloop`
  explicitly (was silently auto-detected; pair.log label
  `kind=uvicorn, uvloop=0` was misleading).

---

## [0.25.0] — 2026-05-29

Sprint 25 — HTTP/1 parser hot-path + cross-pair EC2 harness.

- HTTP/1.1 parser optimizations preserve framing and validation behavior.

### Added
- `bench/aws/full_ab.sh` + `bench/aws/_pair_bench.sh` +
  `bench/aws/_aggregate_ab.py` — multi-pair cross-instance harness
  with uvicorn bookends (host-drift detection), identity check
  (`_assert_server_kind`), mpstat / vmstat capture, trap-cleanup.
- Per-sprint findings + raw numbers split out to
  `bench/sprint-logs/` (gitignored — protects external-server
  numbers from being cited as competitive benchmarks).
  `bench/CHARACTERIZATION.md` trimmed to current-state only.

---

## [0.24.0] — 2026-05-28

Sprint 24 — follow-ups + Lane E.

### Changed
- Methodology hardening: `RUNS_WRK=3` with MAD noise column + 🌫
  flag; `DURATION` default 30 → 60 s; `WARMUP=15` to settle
  allocator + TCP autotune + TLS session cache.
- Single-worker baseline-of-record refreshed against the new
  warmup + duration defaults.
- HPACK fastpath extended to request-side pseudo-headers
  (PUSH_PROMISE path).

### Added
- Lane E — connection churn (`Connection: close` per request),
  opt-in via `LANES="E-wrk"`.  Exposes accept-loop + TLS-handshake
  cost that the keep-alive-dominated Lane B hides.
- `/etc/sysctl.d/99-blackbull-bench.conf` installed by
  `bench/aws/install.sh` (`tcp_tw_reuse=1` + widened
  `ip_local_port_range`) to lift Lane E off the default
  accept-queue / port-range floor.
- Top-of-file cross-topology warning box in
  `bench/CHARACTERIZATION.md`; per-sprint status badges;

---

## [0.23.0] — 2026-05-25

Sprint 23 — `asyncio.timeouts.*` cost removed from the per-request
hot path.

- Reduced per-phase timeout scheduling without changing the timeout settings.

### Added
- `blackbull/server/deadline.py::ConnectionDeadline` with `guard()`
  contextmanager (Phase A surface; later replaced by class-based
  `__enter__`/`__exit__` in 0.26.0).

---

## [0.22.0] — 2026-05-23

Sprint 22 — framework / server separation.

### Changed
- `Headers` + `HeaderList` moved from `blackbull/server/` to
  top-level `blackbull/headers.py`.
- `ASGIEvent` folded into `blackbull/asgi.py`.
- `import blackbull` no longer transitively loads the server
  stack — use `from blackbull.server import ASGIServer` when
  embedding the server.

### Removed
- `BlackBull.{serve, create_server, has_server, wait_for_port,
  stop, port}` — embedded-server lifecycle is no longer part of
  the public API.  Callers wanting async lifecycle use
  `ASGIServer` from `blackbull.server` directly.
- `BlackBull.run()` is now synchronous (was async).

---

## Pre-0.22 — Phase 6 actor-model refactor

### Added

- **Level B event API** — `@app.on(event)` for fire-and-forget observation and
  `@app.intercept(event)` for synchronous interception with `call_next` chaining.
  Nine built-in events: `app_startup`, `app_shutdown`, `request_received`,
  `before_handler`, `after_handler`, `request_completed`, `request_disconnected`,
  `error`, `websocket_connected`, `websocket_message`, `websocket_disconnected`.
- **`asgi.py`** — `ResponseStart` / `ResponseBody` dict subclasses and
  `parse_response_event()` for typed ASGI send-event dispatch.
- **Observer task lifecycle** — in-flight `@app.on` tasks are tracked and drained
  at shutdown with a configurable timeout (`observer_shutdown_timeout`).
- WebSocket connection identity: `scope['_connection_id']` set to `uuid4` on connect.

### Changed

- **Middleware re-implemented as intercept sugar.** `app.use(mw)`,
  `middlewares=[...]` on routes/groups, `@app.on_startup`, `@app.on_shutdown`,
  and `@app.on_error(status)` all lower to `@app.intercept('...')` registrations.
  There is now a single runtime path; the old middleware chain is removed.
- **`StreamingAwareMiddleware` ABC removed.** Streaming is handled transparently
  by `HTTP1Sender`; middleware authors no longer need to subclass it.
- All built-in middleware (`compress`, `websocket`, `StaticFiles`) re-implemented
  as intercept hook registrations.
- Examples (`SimpleTaskManager`, `ChatServer`, `LoggingExample`, `PriorityExample`)
  rewritten to use the event API.

### Added (Phase 6 — Actor model)

- `blackbull/actor.py` — `Message` dataclass base and `Actor` base class with
  queue-based inbox (`asyncio.Queue`).
- `blackbull/event_aggregator.py` — `EventAggregator` bridges Level A Actor messages
  to Level B `EventDispatcher` calls. Framework-internal; not exported from
  `blackbull/__init__.py`.
- `blackbull/server/http1_actor.py` — `HTTP1Actor` (keep-alive loop per connection)
  and `RequestActor` (single request lifetime). Transport metadata (`peername`,
  `sockname`, `ssl`) injected as explicit keyword args — no `asyncio.StreamWriter`
  dependency.
- `blackbull/server/http2_actor.py` — `HTTP2Actor` (connection state machine) and
  `StreamActor` (per-stream ASGI dispatch). Runs stream tasks in `asyncio.TaskGroup`
  so all streams complete before the connection closes.
- `blackbull/server/websocket_actor.py` — `WebSocketActor` drives the WebSocket
  lifecycle after the HTTP upgrade.
- `blackbull/server/connection_actor.py` — `ConnectionActor` accepts TCP connections
  and dispatches to the correct protocol actor.
- `blackbull/client/` — async client package: `HTTP1Client`, `HTTP2Client`,
  `WebSocketClient`, and `Client` (ALPN-dispatching front door).

### Changed (Phase 6)

- `HTTP11Handler`, `HTTP2Handler`, `WebSocketHandler` deleted; Actors are the sole
  runtime path.
- `AbstractReader` / `AbstractWriter` used throughout — no implicit
  `asyncio.StreamWriter` dependency anywhere.
- Test suite reorganised into `tests/unit/` (parsing, framing, data structures),
  `tests/architecture/` (actor + event contracts), and `tests/conformance/http1/`
  and `tests/conformance/http2/` (full round-trip tests against a real `ASGIServer`).

### Fixed

- `parse_cookies()` now collects all `Cookie` headers. Firefox sends separate
  headers per cookie over HTTP/2; the previous code discarded all but the first.
