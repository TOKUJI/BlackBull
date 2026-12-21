# Deprecations

Every feature BlackBull plans to remove is listed here, with what to use
instead and when it goes.

## Policy

- A deprecated feature keeps working for at least one year after it is first
  deprecated. It is then removed in a release that meets its **Removal**
  condition below; where that names both a version and a date, both must have
  passed.
- Each deprecation has an ID (`BBDnnn`). Where it can warn at runtime, the
  warning is a `blackbull.BlackBullDeprecationWarning`, a subclass of
  `DeprecationWarning`, and names the ID, the replacement and the removal.
- `CHANGELOG.md` records each deprecation under *Deprecated* and each removal
  under *Removed*.

## Seeing the warnings

Python hides a `DeprecationWarning` unless the code that triggered it runs as
`__main__`. pytest shows them, and so does `python -X dev`. To show only
BlackBull's, or to turn them into errors in a test run:

```bash
python -W default::blackbull.BlackBullDeprecationWarning app.py
pytest -W error::blackbull.BlackBullDeprecationWarning
```

## Current deprecations

| ID | Deprecated | Use instead | Since | Removal | Warns | Issue |
|---|---|---|---|---|---|---|
| BBD001 | blackbull.middleware.CacheMiddleware, CompressionMiddleware and TrustedProxyMiddleware | Cache, Compression and TrustedProxy | v0.28.0 | no earlier than 2027-05-20 | yes | BLA-581 |
| BBD002 | the pre-built blackbull.middleware.compress instance | an explicit Compression() | v0.28.0 | no earlier than 2027-05-20 | yes | BLA-581 |
| BBD004 | blackbull.Request | blackbull.Connection, which has the same members | v0.60.0 | no earlier than 2027-08-01 | yes | BLA-582 |
| BBD005 | SendBytes and H2CSendBytes | SendRawBytes (H1CSendRawBytes and H2CSendRawBytes in blackbull.fault_injection) | v0.78.0 | no earlier than 2027-08-19 | yes | BLA-583 |
| BBD008 | the BLACKBULL_* environment variables | the same names with the BB_ prefix | v0.82.0 | no earlier than October 2027 | no | BLA-559 |
| BBD009 | Python 3.11 support | Python 3.12 or later | v0.82.0 | in the first release from October 2027 | no | BLA-586 |
| BBD010 | sending ASGI event dicts from handlers and middleware | Response or NativeResponse for HTTP; the WebSocket object or NativeWSMessage for WebSocket | v0.83.0 | no earlier than 2027-12-01 | yes | BLA-672 |
| BBD011 | reading ASGI event dicts from receive() in handlers and middleware | conn.body(), conn.stream() or read_body(); the WebSocket object | v0.83.0 | no earlier than 2027-12-01 | yes | BLA-672 |
| BBD012 | as_middleware on a middleware whose first parameter is scope | native (conn, receive, send, call_next) middleware; wrap the whole app for ASGI middleware | v0.83.0 | no earlier than 2027-12-01 | yes | BLA-672 |
| BBD013 | WebSocketResponse | ws.send_text(), ws.send_bytes() or ws.send_json() | v0.83.0 | no earlier than 2027-12-01 | yes | BLA-672 |
| BBD014 | StaticFiles called as a standalone ASGI app | app.static() on a BlackBull app | v0.83.0 | no earlier than 2027-12-01 | yes | BLA-588 |
| BBD015 | calling CORS, Compression, TrustedProxy or StaticFiles with a scope dict | register them with app.use() or app.static() on a BlackBull app | v0.83.0 | no earlier than 2027-12-01 | yes | BLA-588 |
| BBD016 | StepOp, StepOpH1Server, StepOpH2 and StepOpH2Client, the step tags of the v1 scenario JSON | the step classes, which name each step in the JSON | v0.84.0 | no earlier than 2027-12-12 | yes | BLA-584 |
| BBD017 | the scenario_*_to_json and scenario_*_from_json functions | the scenario class methods to_json() and from_json() | v0.85.0 | no earlier than 2027-12-17 | yes | BLA-403 |
| BBD018 | blackbull.client.WebSocketH2Session | blackbull.client.WebSocketSession | v0.85.0 | no earlier than 2027-12-17 | yes | BLA-556 |
| BBD019 | blackbull.CORS and blackbull.TrustedProxy | blackbull.middleware.CORS and blackbull.middleware.TrustedProxy | v0.86.1 | no earlier than 2027-12-21 | no | BLA-805 |

The table is generated from `blackbull/deprecations.py`; a test fails when
the two differ.
