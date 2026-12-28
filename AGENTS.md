# AGENTS.md — BlackBull

This file extends the `AGENTS.md` in the parent directory; do not restate its
rules here.

## Code Review Rules

Independent reviewers must use [independent-review](skills/independent-review/SKILL.md).
Apply these rules to both independent and automatic pull request reviews.

- **Bytecode measurement exception.** In BlackBull, the main agent or the
  independent reviewer may spawn additional lightweight subagents (e.g.
  Luna, Sonnet or Flash) solely to run [bytecode-compare](skills/bytecode-compare/SKILL.md)
  and report evidence. These workers are exempt from the parent directory's
  reviewer-only rule and do not count toward its per-session subagent limit.
  Keep one independent reviewer. Workers may not delegate, review or
  change the implementation.
- Review correctness and security first. Check that equivalent operations
  behave consistently across affected protocols, including HTTP/1.1, HTTP/2
  and gRPC. Check that the implementation is concise and fits the existing
  code. Look for repeated work that can be shared across old and new paths
  within established responsibility boundaries. Keep comments and docs to
  what users or maintainers need to avoid mistakes.
- After correctness and security fixes, compare executed Python bytecode
  against the PR base. Show the user base, final and delta for every affected
  path, including increases, unchanged counts and gaps. Investigate increases,
  remove avoidable work and recheck against the same base. Do not use timing
  results (including ABBA) to infer or rule out a regression.
- Post only actionable findings introduced or worsened by the change on GitHub.
  Include the affected line, evidence,
  and impact for each finding. Keep the overall assessment and reviewed
  revision metadata, including base and head SHAs, out of the posted review text.

## Implementation discipline

Before writing code, follow this order:

1. Search the Python standard library, available packages, and this repository
   for the required capability.
2. If an equivalent implementation exists, reuse it; do not add another.
3. If a similar implementation exists, determine whether both can share one
   abstraction or implementation.
4. If they can, refactor them to share it.
5. Add a new implementation only after establishing that neither reuse nor
   commonization is possible.

Add prose, including comments and documentation, only when omitting it would
cause a user or developer to make a mistake. Prefer a name, type, signature,
or test; do not restate one in prose. The same holds for a pull request
description: a summary, not a second copy of the commit message.

Run `just typecheck`, `just test`, and `just docs-build` as applicable. When behavior
or an API changes, update `docs/guide/` for users or `docs/about/` for internals.
Record a change users notice in `changelog.d/` (see its `README.md`), never in
`CHANGELOG.md`.

Tests assert what crosses the wire or what an application observes: drive the
server through `tests/harness.py`, not hand-written readers or writers. Private
reach from tests is capped per file by
`tests/architecture/private_access_allowlist.json`, which only shrinks. Delete a
test only when `just mutate PATTERN TESTS...` shows the remaining tests kill its
mutants.

## Architecture invariants

- **Protocol ownership:** HTTP/1.1, HTTP/2, WebSocket, gRPC, and MQTT wire
  handling stays pure Python. Do not depend on `h11`, `h2`, `wsproto`, or any
  other third-party protocol implementation.
  See `docs/about/architecture.md`.
- **Actors:** concurrency uses message passing, not shared locks.
  `ConnectionActor` creates one protocol actor and inbox loop per connection;
  only that loop mutates its state. Use a per-connection `asyncio.TaskGroup`.
  See `docs/about/internals.md`.
- **Connection boundary:** the native server carries typed `Connection`
  objects end to end. ASGI scope dictionaries exist only for external ASGI
  hosts and `ASGIApp` (`Server(asgi=True)` or `BB_FORCE_ASGI_SCOPE=1`);
  `scope` always means such a dictionary.
  See `docs/about/internals.md` (Read-path invariant).
- **One runtime:** all protocols share one process and runtime. Attach non-HTTP
  protocols with `app.add_extension(...)`.
  See `docs/about/architecture.md`.
- **Events:** Level A messages are internal actor traffic. Level B exposes
  `@app.on` (fire-and-forget, isolated exceptions) and `@app.intercept`
  (synchronous, may short-circuit). Each of the four request-lifecycle events
  fires exactly once per request on every transport.
  See `docs/guide/events.md`.
- **Send path:** protocol senders pass parts to `BaseSender._write_many(parts)`;
  they do not choose joining or vectored writes. The 32 KiB size gate decides.
  See `docs/about/internals.md` (Send-path invariant).

## Required conventions

- Header keys are bytes and lookups use lowercase, for example
  `headers.get(b"content-type")`.
  See `docs/guide/requests-and-responses.md`.
- WebSocket servers never mask outgoing frames. `FragmentAssembler` gives the
  application complete messages; RSV1 denotes per-message deflate.
  See `docs/guide/websockets.md`.
- The router recognizes a full handler only when both `receive` and `send` are
  present; simplified handlers return `str | bytes | dict | Response | None`.
  WebSocket handlers always use `(conn, receive, send)`.
  See `docs/getting-started/first-app.md`.
- Middleware uses `(conn, receive, send, call_next)` and short-circuits by not
  calling `call_next`. `@as_middleware` converts `Response` objects to ASGI
  events. See `docs/guide/middleware.md`.
- `@log` checks its logger level at decoration time. Use `blackbull.*` for
  DEBUG and `blackbull.access` for INFO.
  See `docs/guide/logging.md`.

## Measurements

- Before measuring, find the question in `bench/README.md` and use its tool.
  Extend an existing tool rather than add a second one for the same question;
  a new tool gets an index entry and a test.
- Every measurement, including a one-off script, writes only to its run
  directory from `bench/lib/results` (`bench/results/<tool>/<UTC>-<rev>/`);
  never `/tmp`, the repository root, or `$HOME`.
- Results are evidence for an issue, not code: attach them with
  `just yt-attach ISSUE FILE` and summarize them in a comment. Never commit
  them; documents under `bench/` keep methods, not numbers.
- Cloud measurements (`just ab-verify`, `just httparena-bench`) need the
  user's explicit approval for each run.

## YouTrack safety

- Use only the `just yt-*` commands in `justfile`; do not call the REST API
  directly, hard-code credentials, or print `YOUTRACK_URL` or
  `YOUTRACK_TOKEN`.
- Issues use `BLA-<n>` and Knowledge Base articles use `BLA-A-<n>`. Use
  `just yt-show` for issues and `just yt-article` for articles.
- Every `just yt-article-update` invocation requires the user's explicit
  permission for that specific edit. This gate does not apply to issues.

Tracker planning uses issue `Type` and the `active`, `candidate`, `archive`,
and `sprint-log` tags. Close superseded work; do not move or delete its record,
and do not infer staleness from age. Prioritize `tag: active #Unresolved` by
`Priority`.
