# Fault injection

BlackBull ships a deliberate-misbehaviour toolkit under
`blackbull.fault_injection` for testing other HTTP implementations
against bad-server / bad-client behaviour.

The `blackbull.client.scenario` and `blackbull.client.scenario_oracle` modules
were removed in 0.83.0. Import from `blackbull.fault_injection` instead;
replace the old `scenario.SendBytes` with `H1CSendRawBytes`.

## What it covers

Both roles, on both HTTP protocols — the grid, rather than a count,
because which cell you need depends on which side you are testing:

| | Broken **client** → your server | Broken **server** → your client |
|---|---|---|
| **HTTP/1.1** | ✅ `HTTP1Client.execute_scenario` + catalogue + `oracle_h1` | ✅ `H1FaultServer` + catalogue |
| **HTTP/2** | ✅ `HTTP2Client.execute_scenario` + catalogue + `oracle_h2` | ✅ `H2FaultServer` + catalogue |
| **WebSocket** | ✗ not implemented | ✗ not implemented |
| **gRPC** | — | ⚠ transport only, via `H2FaultServer` |
| **MQTT** | — | — out of scope |

Role prefixes tell same-named steps apart: `H1S` and `H2S` (or `H2`) for a
server, `H2C` for an HTTP/2 client; HTTP/1.1 client steps are mostly
unprefixed. `H2C` names that role only; it is not the `h2c` upgrade token
that RFC 9113 §3.1 deprecates.

* **Broken client → your server** drives a target server through
  slowloris-style misbehaviour: on HTTP/1.1 trickled bytes, partial
  headers, mid-request idle, abrupt RST; on HTTP/2 a preface that never
  arrives, a Rapid Reset burst, a PING or SETTINGS flood, a header block
  opened and abandoned, a frame header that lies about its length.  The
  `oracle_h1` and `oracle_h2` halves compare two servers' responses to the
  same scenario, so you can diff your server against a reference such as
  nginx (see [Comparing two HTTP/2 servers](#comparing-two-http2-servers)).
* **Broken server → your client** emits misbehaviour at a connected
  client: on HTTP/1.1 a trickled status line, a `Content-Length` that
  lies, a chunked body that stops mid-chunk; on HTTP/2 half-closed
  streams, exhausted flow-control windows, illegal SETTINGS, weird
  frame sequences.  Both are backed by a named catalogue you can
  `parametrize` over.

All four cells are reachable by name through
`blackbull.fault_injection.catalogue.CATALOGUES`, keyed `h1_client`,
`h1_server`, `h2_client`, `h2_server` — so a suite can sweep the whole
toolkit without remembering four module paths.

### One vocabulary, four cells

Whichever cell you are in, the steps mean the same things:

| | HTTP/1.1 | HTTP/2 |
|---|---|---|
| **Breaking client** waits for the peer | `WaitForResponse` | `WaitForServerFrame` |
| **Breaking client** asserts about the peer | `ExpectResponse` | `ExpectServerFrame` |
| **Breaking server** waits for the peer | `WaitForRequest` | `WaitForClientFrame` |
| **Breaking server** asserts about the peer | `ExpectRequest` | `ExpectClientFrame` |

`WaitFor…` is a **filter**: it reads past what does not match and counts
the skips in `wait_skipped`.  `Expect…` is a **guard**: it reads exactly
one message, skips nothing, and appends `(match, matched)` to
`expectations` either way — so a scenario whose premise quietly failed
does not report a pass.

On HTTP/2 the distinction is load-bearing rather than stylistic.  The
first frame any correct server sends is its handshake SETTINGS, so a
verdict — `GOAWAY`, `RST_STREAM` — always arrives *behind* frames the
scenario does not care about, at a depth that varies by peer.  A single
read can only ever report that the handshake started:

```python
from blackbull.client import HTTP2Client
from blackbull.fault_injection import (
    H2CSendFrame, H2CSendPreface, ScenarioH2Client, WaitForServerFrame,
)
from blackbull.protocol.frame_types import FrameTypes

async with HTTP2Client('127.0.0.1', my_port, scenario_mode=True) as client:
    result = await client.execute_scenario(ScenarioH2Client(steps=(
        H2CSendPreface(),
        # SETTINGS with ACK set *and* a payload — RFC 9113 §6.5.
        H2CSendFrame(FrameTypes.SETTINGS, flags=0x1, stream_id=0,
                     data=b'\x00' * 6),
        WaitForServerFrame(match={'type': 'GOAWAY', 'error_code': 6},
                           timeout=5.0),
    )))

assert result.response is not None      # the GOAWAY itself
assert result.wait_skipped == 1         # the handshake SETTINGS, passed over
assert result.received                  # every frame read, in order
```

`result.received` holds everything a read step took off the wire, in
order; `result.response` stays the most recent one.

### Closing the connection: three ways, not two

| Step | What the peer sees |
|---|---|
| `Abort` | RST — buffered data discarded, nothing left to read.  Terminal |
| `CloseGracefully` | FIN in both directions (HTTP/2: a GOAWAY first).  Terminal |
| `HalfClose` | FIN on the sending side only; the connection stays readable.  **Not terminal** |

`HalfClose` is in all four vocabularies.  It is the ordinary end of a
non-keep-alive exchange — "I have finished sending, I am still waiting for
your answer" — and a distinct code path on the receiving side, because a
reset discards buffered data and a FIN does not.  Reaching for `Abort` to
stand in for it tests reset handling instead.

`result.half_closed` records whether the transport actually accepted it.
TLS has no half-close, so a scenario that assumed one would otherwise
report a pass while exercising the keep-alive path.

**Where it stops, stated because you would otherwise plan around it:**

* **gRPC** has no fault injection of its own.  gRPC rides HTTP/2, so
  `H2FaultServer` already misbehaves *beneath* a gRPC client at the
  transport layer — but gRPC-specific faults (an invalid `grpc-status`,
  a malformed length-prefixed message, a trailers-only response) have no
  dedicated typed API or catalogue. Raw-byte steps can construct them.
* **MQTT** has none and is not planned to.  The broker is server-side by
  design and fault injection for it is out of scope.
* **WebSocket** has none in either direction.

This module is an opt-in testing instrument.  It refuses to start in a
production context (`BLACKBULL_ENV` unset or `production`, or
`BB_PRODUCTION` as an explicit override; run it with `BLACKBULL_ENV=test`) so the deliberate-misbehaviour code path cannot
accidentally fire on a production deployment, and both fault servers
refuse a non-loopback bind without `allow_remote=True`.

## Install

```bash
pip install 'blackbull[fault-injection]'
```

The extra adds `cryptography` (for the self-signed TLS helper) and
`httpx[http2]` (so the canonical example runs out of the box).
`H2FaultServer` itself only needs the stdlib — if you drive it over
plaintext h2c you can skip the extra.

## Quick start — HTTP/2 server-side

`H2FaultServer` accepts an `ssl.SSLContext` so it can negotiate
HTTP/2 over TLS with real clients (httpx, curl, ...) via ALPN.  Use
`make_self_signed_h2_context()` to spin up a localhost-only TLS
context with ALPN ``h2`` advertised:

```python
import pytest
from blackbull.fault_injection import H2FaultServer, make_self_signed_h2_context
from blackbull.fault_injection.catalogue import (
    half_closed_stream_no_data,
    exhausted_window_zero_initial,
    settings_max_frame_size_below_minimum,
    headers_continuation_dropped,
)

@pytest.fixture
async def fault_server(request):
    scenario = request.param()
    ssl_ctx = make_self_signed_h2_context()
    async with H2FaultServer(scenario=scenario, ssl_context=ssl_ctx) as srv:
        yield srv

@pytest.mark.parametrize('fault_server', [
    half_closed_stream_no_data,
    exhausted_window_zero_initial,
    settings_max_frame_size_below_minimum,
    headers_continuation_dropped,
], indirect=True)
async def test_my_client_survives_each_catalogue_scenario(fault_server):
    client = MyH2Client(fault_server.url, verify=False)
    # The exact assertion depends on the scenario — see the catalogue
    # docstrings for the expected client-side behaviour.  Most reduce
    # to: client must error within a bounded time, not hang forever.
    with pytest.raises((TimeoutError, MyClient.ProtocolError)):
        await asyncio.wait_for(client.get('/'), timeout=2.0)
```

Omitting `ssl_context=` runs the server as plaintext h2c — fine for
prior-knowledge clients such as `curl --http2-prior-knowledge`. For clients
that require ALPN, such as httpx, supply the TLS context.

After each connection, `fault_server.last_result` is a
`ScenarioH2Result` carrying step-completion count, byte counters,
whether a `WaitForClientFrame` step timed out, and the
elapsed wall time.  Both fault servers keep only the most recent result
since `start()`; `stop()` stops accepting, then cancels and waits for every
connection still mid-scenario.

## The four spec-grade catalogue categories

| Category | Catalogue builder | What the server does |
|---|---|---|
| Half-closed streams | `half_closed_stream_no_data()` | Sends HEADERS without END_STREAM, then nothing.  Client must time out. |
| Exhausted windows | `exhausted_window_zero_initial()` | Advertises SETTINGS_INITIAL_WINDOW_SIZE=0 then never grants WINDOW_UPDATE.  Client must respect backpressure. |
| Custom / illegal SETTINGS | `settings_max_frame_size_below_minimum()` | Advertises SETTINGS_MAX_FRAME_SIZE below the RFC 9113 §6.5.2 floor (16384).  Client must treat as PROTOCOL_ERROR. |
| Weird frame sequences | `headers_continuation_dropped()` | Sends HEADERS without END_HEADERS, then no CONTINUATION.  Client must close with PROTOCOL_ERROR. |

Stack `parametrize` over the catalogue to assert resilience across
all four categories with a few lines of test code.

## Building your own scenario

A `ScenarioH2` is a tuple of typed steps the server walks per
connection:

```python
from blackbull.fault_injection import (
    ScenarioH2, SendRawBytes, WaitForClientFrame,
    H2Sleep, H2Abort, CloseGracefully,
)

scenario = ScenarioH2(
    steps=(
        # Wait for the client to open stream 1.
        WaitForClientFrame(
            match={'type': 'HEADERS', 'stream_id': 1},
            timeout=5.0,
        ),
        # Emit an unknown frame type; outside a field block the peer must ignore it.
        SendRawBytes(b'\x00\x00\x00\xff\x00\x00\x00\x00\x01'),
        # Pause so the client has time to react.
        H2Sleep(0.5),
        # Tell the client we're done.
        CloseGracefully(error_code=1, last_stream_id=1),
    ),
    send_preface=True,
    initial_settings=((0x5, 16383),),  # MAX_FRAME_SIZE below the floor
)
```

The supported steps:

* `SendFrame(frame)` — emit a typed `FrameBase` instance through the
  framework's frame factory.  Most frames carry their own type byte,
  flags, stream id, and payload.
* `SendRawBytes(data, byte_interval=0.0)` — escape hatch for bytes
  the typed factory cannot construct (unknown type bytes, oversize
  frames, malformed length fields).  `byte_interval > 0` trickles
  byte-by-byte for slowloris patterns.
* `WaitForClientFrame(match, timeout=5.0)` — pause until an inbound
  frame matches the declarative match dict (`type`, `stream_id`,
  `flags_set`, `flags_unset`).  On timeout the scenario advances and
  the result's `wait_timed_out` flips to `True`.
* `H2Sleep(duration)` — idle.
* `H2Abort()` — hard-close the transport (RST on Linux).
* `CloseGracefully(error_code, last_stream_id)` — GOAWAY then close.

`H2Abort` and `CloseGracefully` are terminators; subsequent steps
short-circuit.

## Quick start — HTTP/1.1 client-side

```python
from blackbull.client import HTTP1Client
from blackbull.fault_injection import Scenario, H1CSendRawBytes, Sleep, ReadResponse

# Send a request one byte every 200 ms — classic slowloris.
trickle = Scenario(steps=(
    H1CSendRawBytes(b'GET / HTTP/1.1\r\nHost: target\r\n\r\n', byte_interval=0.2),
    ReadResponse(timeout=10.0),
))

async with HTTP1Client('127.0.0.1', 8080) as client:
    result = await client.execute_scenario(trickle)
    assert result.response is not None or result.timed_out
```

In all four halves, a read step that meets end of stream sets
`result.peer_closed` and later steps still run, since the peer may only have
half-closed; a reset sets it and ends the scenario.  `wait_timed_out` means
only that time ran out.

The matching differential oracle
(`blackbull.fault_injection.run_scenario`) drives the same scenario
against two servers.  Each side is `Observed` as a response, a close, an
unreadable reply, a timeout, an unmet `WaitFor…`/`Expect…` premise, no read
at all, or a harness error, and `categorize` accepts only what both sides
confirmed alike: equal responses, the same error status, or both closing.
Silence, an unmet premise and a harness error are never a rejection
(`INCONCLUSIVE`, `HARNESS_ERROR`).

## Quick start — HTTP/1.1 server-side

Point your own HTTP/1.1 client at a server that is wrong on purpose:

```python
import pytest
from blackbull.fault_injection import (
    H1FaultServer, H1SCloseGracefully, H1SSendRawBytes,
    ScenarioH1Server, WaitForRequest,
)

@pytest.mark.asyncio
async def test_my_client_rejects_a_short_body():
    scenario = ScenarioH1Server(steps=(
        WaitForRequest(),
        # Declares 100 bytes, sends 5, then closes.
        H1SSendRawBytes(b'HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nshort'),
        H1SCloseGracefully(),
    ))
    async with H1FaultServer(scenario) as srv:
        with pytest.raises(Exception):
            await my_client.get(f'http://{srv.host}:{srv.port}/')
```

!!! note "Why the `H1S` prefix"

    Four scenario vocabularies live in this package, one per cell, and they
    share step names because they describe the same shapes of misbehaviour.
    The transport steps — `SendRawBytes`, `Sleep`, `Abort`, `HalfClose` — are
    one class under every name.  The package exports the role-specific names
    role-qualified: `H1S…` is HTTP/1.1 server-side, `H2…` is HTTP/2, and the
    unprefixed `Abort` / `Sleep` are the HTTP/1.1 *client* vocabulary that
    had the names first.

    Importing from the submodule directly (`from
    blackbull.fault_injection.scenario_h1_server import SendRawBytes`) gives
    you the unprefixed names if you prefer them.

The named cases live in `blackbull.fault_injection.catalogue.h1`:

| Case | What the server does |
|---|---|
| `content_length_overstated` | declares 100 bytes, sends 5, closes |
| `content_length_understated` | declares 2, sends a whole second response after it |
| `conflicting_content_length` | two `Content-Length` headers that disagree |
| `chunked_stops_mid_chunk` | announces a 5-byte chunk, sends 2, EOF |
| `chunked_never_terminates` | well-formed chunks, no zero-length terminator |
| `trickled_status_line` | a *correct* response, one byte at a time |
| `headers_never_end` | header lines forever, never the blank line |
| `closed_without_response` | accepts the request, resets the connection |
| `silent_after_request` | holds the connection open, writes nothing |

Two of those are not failures to be caught.  `trickled_status_line` is
correct HTTP delivered slowly — a client that rejects it has a bug of its
own.  `content_length_understated` should *succeed*: RFC 9112 says read
exactly `Content-Length` octets, so returning the 2-byte body is the
conformant answer.  The hazard is the next exchange, not this one — the
surplus is a whole second response left in the buffer, which a keep-alive
client reusing the connection will parse as the reply to a request it has
not sent.

### Waiting for a particular request

Two steps, because there are two questions.

**`WaitForRequest(match=...)` — which request do I want to break?**  Reads
heads until one matches, skipping the rest.  On a pipelined connection
(RFC 9112 §9.3.2) that is how a scenario answers the GET normally and breaks
on the POST:

```python
ScenarioH1Server(steps=(
    WaitForRequest(match={'method': 'POST'}),
    H1SSendStatusLine(code=500), H1SEndHeaders(),
))
```

**Skipping desyncs the connection, and the result says so.**  HTTP/1.1
responses are positional, so a head the step passed over is a request the
scenario can no longer answer — everything after it is off by one.  The count
is on `ScenarioH1ServerResult.wait_skipped`.  (On HTTP/2 the same skip is
harmless, because streams are independent.)

**`ExpectRequest(match=...)` — is the client behaving as I assumed?**  Reads
one head, skips nothing, and records the verdict:

```python
ScenarioH1Server(steps=(
    ExpectRequest(match={'header': ('expect', '100-continue')}),
    H1SSendStatusLine(code=100), H1SEndHeaders(),
))
```

A scenario staging a fault against `Expect: 100-continue` is testing nothing
at all if the client never sent that header — and without this the run looks
like a pass.  Mismatches are **recorded, not raised**, on
`ScenarioH1ServerResult.expectations`.

The grammar is shared: `method`, `target`, `version`, `header` (a
`(name, value)` pair, or `value=None` for presence alone) and
`header_absent`.  **An unrecognised key never matches** — a typo in a
scenario is almost always a bug, and silently matching on a key nobody reads
would hide it.  The HTTP/2 side's `frame_matches` made the same choice.

### Every scenario is raw bytes, deliberately

There is no typed `SendResponse` step, and both fault servers assemble
their own output rather than calling BlackBull's production send path.
That is load-bearing rather than stylistic: **a fault server built on the
production serialiser cannot emit a fault that serialiser has**, so the
one bug class it would be least able to find is the one in the code it
shares.  The HTTP/2 half carries its own frame encoder for the same
reason.

## Quick start — HTTP/2 client-side

Drive your own HTTP/2 **server** through misbehaviour a real client can
produce:

```python
import pytest
from blackbull.client import HTTP2Client
from blackbull.fault_injection.catalogue.h2_client import rapid_reset_burst

@pytest.mark.asyncio
async def test_my_server_meters_rapid_reset():
    async with HTTP2Client('127.0.0.1', my_port,
                           scenario_mode=True) as client:
        result = await client.execute_scenario(rapid_reset_burst())
    # Peer and transport failures land on the result, not as exceptions.
    assert result.exception is None
```

`scenario_mode=True` is required, and is the one place the two client
vocabularies genuinely differ.  HTTP/1.1 has nothing to send on connect,
so an HTTP/1.1 scenario owns the wire from byte zero for free.  HTTP/2
does not: the client normally sends the preface and a SETTINGS frame as
soon as it connects, and a scenario running on top of that would put a
*second* preface on the wire, corrupting the frame stream ahead of every
later step.  `scenario_mode` suppresses the client's own preamble and its
receive loop, handing the connection to the scenario intact.

Without it, `execute_scenario` raises before writing a byte rather than
sending something the peer will read as garbage.

The vocabulary mirrors the HTTP/1.1 client side — `SendRawBytes`,
`ReadResponse`, `Sleep`, `Abort`, and `ScenarioResult`'s field names — and
adds two steps HTTP/1.1 has no use for:

| Step | Why HTTP/2 needs it |
|---|---|
| `SendPreface` | HTTP/1.1 has no connection preface.  A *step* rather than a flag, because a client scenario may want to delay it, split it, or never send it |
| `SendFrame` | HTTP/2 is framed where HTTP/1.1 is a byte stream.  `declared_length` sets the header's length independently of the payload — the direct way to say "the peer lied about how much is coming" |

Eleven named cases ship in `blackbull.fault_injection.catalogue.h2_client`,
drawn from the HTTP/2 rows of the project's own attack-surface work so the
names line up with the defences that answer them: `rapid_reset_burst`
(CVE-2023-44487), `ping_flood` (CVE-2019-9512), `settings_flood`
(CVE-2019-9515), `empty_continuation_flood` (the CVE-2024-27983 shape),
`header_block_never_finished`, `data_frame_lies_about_length`,
`unknown_frame_type`, `settings_ack_with_payload`, `preface_never_arrives`,
`preface_trickled`, `abort_mid_header_block`.

Three of them end with a long `Sleep` because *holding* the connection is
the fault they stage; what ends those is your server's own deadline.

## Comparing two HTTP/2 servers

`oracle_h2.run_scenario` runs a broken-client scenario and returns what the
server did, normalised to an `H2Outcome`: each stream's final answer, the
GOAWAY code, and whether the connection ended.  It reads frames and decodes
field blocks itself, never through BlackBull's parser, and acknowledges
SETTINGS and PING as a well-behaved peer would; so it runs write steps,
`Sleep`, `HalfClose` and `Abort` only.  `categorize` compares two outcomes:

```python
from blackbull.fault_injection.catalogue.h2_differential import BROKEN_CLIENTS
from blackbull.fault_injection.oracle_h2 import ACCEPTED_CATEGORIES, categorize, run_scenario

scenario = BROKEN_CLIENTS['connection_header'].build()
mine = await run_scenario('127.0.0.1', 8000, scenario)
reference = await run_scenario('127.0.0.1', 8080, scenario)
assert categorize(reference, mine) in ACCEPTED_CATEGORIES
```

A 400 answer and `RST_STREAM(PROTOCOL_ERROR)` count as the same rejection
(RFC 9113 §8.1.1 allows either), and under one shared connection error a
stream answered on one side but not the other is not a difference
(RFC 9113 §5.4.1).  `catalogue.h2_differential` holds the broken clients
(`BROKEN_CLIENTS`) and broken servers (`BROKEN_SERVERS`) that CI runs
against nginx, nghttpd, httpx and curl, each tagged with its RFC 9113
section and the matching h2spec check, if any.

## Saving scenarios as JSON Lines

Every vocabulary writes the same format: a `HEADER` line carrying the
format version and the scenario's own fields, then one line per step named
by its class, with bytes as hex.  Inside a `match`, bytes are written as
`{"hex": "..."}` and a tuple as `{"tuple": [...]}`.

```text
{"op": "HEADER", "format": 2, "name": "half_a_status_line"}
{"op": "WaitForRequest", "match": {}, "timeout": 5.0}
{"op": "SendRawBytes", "data": "485454502f312e31203230", "byte_interval": 0.0}
{"op": "CloseGracefully"}
```

Use `Scenario.to_json` / `from_json` on the HTTP/1.1 client side and the
`scenario_*_to_json` / `scenario_*_from_json` pairs for the other three.
A file in the earlier per-vocabulary format (no `format` key) is refused;
convert it with BlackBull 0.83 and `to_json(from_json(text))`.

## Running scenarios from the command line

`blackbull-client` runs a saved client scenario without writing Python.
`--protocol` says which vocabulary the file is (`h1` for `Scenario`, `h2`
for `ScenarioH2Client`); the JSON does not record it.

```bash
export BLACKBULL_ENV=test          # the safety locks below apply here too
blackbull-client run get.jsonl --protocol h1 --target 127.0.0.1:8000 \
    --json run.json --junit run.xml
blackbull-client oracle te_gzip.jsonl --protocol h2 \
    --target 127.0.0.1:8000 --reference 127.0.0.1:8080 --junit oracle.xml
```

`run` executes every step and records, per step, the bytes it wrote and
whether it completed, plus what the target sent.  `oracle` runs the
scenario against both and reports the `oracle_h1` / `oracle_h2` category;
an HTTP/2 scenario for it must not contain read steps.

| Exit | Meaning |
|---|---|
| 0 | completed; the oracle's category is accepted |
| 1 | divergence: a category outside the accepted ones, or a `run` whose `Expect…` step did not match |
| 2 | usage: bad arguments, an unreadable scenario or `--cafile`, an unwritable report path, or a refused production context or remote target |
| 3 | transport or harness failure, such as a refused connection or a failed TLS handshake |

With `--tls` the certificate is verified against the system CAs; add
`--cafile` for a private CA or `--insecure` to skip verification.  A
non-loopback target needs `--allow-remote`.

## Safety locks

Two locks ensure the deliberate-misbehaviour code path is unreachable
from a production process:

1. `BB_PRODUCTION=1`, or `BLACKBULL_ENV` unset or `production`, in the environment
   causes the constructor of `H2FaultServer` and of `H1FaultServer` to
   raise.
2. Binding to a non-localhost interface raises unless
   `allow_remote=True` is passed.  The misbehaviour mode is for
   local-loop tests.

Both locks are on both fault *servers* and on `blackbull-client`, which
checks them before it connects.  The client-side scenario models used from
Python are benign by construction — they are clients, not a server-side
code path — and carry no equivalent lock.

## Examples

One walkthrough ships with the framework and covers the whole grid:

[`examples/fault_injection.py`](https://github.com/TOKUJI/BlackBull/blob/master/examples/fault_injection.py)

| Cell | What it runs |
|---|---|
| **A** | A broken *client* against a real server — slowloris trickle, partial-headers idle, abrupt RST — driven at a stdlib `http.server` in a background thread.  No third-party deps |
| **B** | A broken *server* against real clients: all nine HTTP/1.1 catalogue cases, driven **twice**, once with BlackBull's `HTTP1Client` and once with `httpx`.  The two columns sit side by side because that is the point — if our client and our fault server ever agree on something wrong, an independent implementation is what notices |
| **C** | A broken *server* against a real HTTP/2 client — every HTTP/2 catalogue case against `httpx` over the self-signed TLS context |
| **D** | Prints what is **not** implemented, and why, so the gap is visible from the same output as the coverage |
| **E** | The same scenarios as **JSON Lines** — serialised, round-tripped, and one loaded from hand-written JSON and executed |

Cells B and C need `pip install 'blackbull[fault-injection]'`; without it
they report themselves skipped rather than failing.

Cell B's output is worth reading for the two rows that come back **200**:
`trickled_status_line` is correct HTTP delivered slowly, and
`content_length_understated` is the conformant answer to a response that
understates its body — the hazard there is the *next* exchange, not this
one.  A fault catalogue is not a list of things a client must reject.
