---
name: independent-review
description: Independently review BlackBull changes before handoff or on a pull request. Check correctness, security, test boundaries, design and executed bytecode, then propose focused improvements.
---

# Independent review

Apply the [Code Review Rules](../../AGENTS.md#code-review-rules). Review the
full change against its base, including pending and new files locally.
Return findings to the implementer. Leave edits and publication to them
unless explicitly asked.

## Challenge correctness and security first

- Derive acceptance criteria from the issue, public contract and architecture
  invariants. Trace callers through observable effects. Look for an input or
  sequence that breaks each claim, including regressions outside the fix.
- Check trust boundaries, limits and compatibility. Follow failure, timeout,
  cancellation and shutdown through resource release and connection reuse.
  Verify who owns state and whether each required event fires exactly once.
- Compare equivalent paths across affected protocols, including HTTP/1.1,
  HTTP/2 and gRPC, and native and ASGI entry points. Explain any intentional
  differences. Check public API, guide and changelog consistency.

## Check test boundaries before performance

For every new or changed test, identify the observable outcome and the
regression that would make the assertion fail. Follow fixtures and helpers
to the actual transport, including helpers unchanged by the diff.

- Check wire bytes or application-visible results, including public errors.
  Flag assertions about internal state, call order or mock interactions that
  can pass with incorrect behavior.
- For server traffic use [the harness](../../tests/harness.py) via `served`,
  `running` or `exchange`. For client traffic use `peer` with `Wire` or
  `read_h2_frame` as appropriate.
  For controlled reads use `fed` or `paced`. Flag hand-written readers or
  writers, including new reliance on existing doubles. A public validation
  error can be tested directly without a transport.
- Check private access even when the per-file count passes. Reject increases
  to the allowance. For deleted tests require mutation evidence under the
  [implementation rules](../../AGENTS.md#implementation-discipline).

## Review simplicity and responsibility

- Identify removable state, branches, helpers and prose. Check names and
  interfaces against nearby code. Keep protocol rules and lifecycle decisions
  with their owners. Check whether optional features burden unrelated paths.
- Follow data through unchanged callers, callees and sibling paths. Look for
  repeated parsing, validation, scans, copies, conversions and cleanup, even
  when the code looks different. Distinguish shared code from work done once.
  Consider reusing an existing result, combining passes or sharing a rule.
  Explain the trade-off if consolidation would couple owners or weaken checks.
- Compare how often each operation runs with how often its inputs change.
  Check what can move from each message or request to connection setup,
  registration or startup. Look for no-op calls and generic conversions
  applied to unchanged values, including in existing code.

## Compare performance after correctness and security fixes

Use [bytecode-compare](../bytecode-compare/SKILL.md) for application calls.
Under the [measurement exception](../../AGENTS.md#code-review-rules), you
may delegate counting to lightweight workers beyond the session limit.
Specify the revisions, boundaries, cases and expected behavior. Independently
verify coverage, outcomes, delta signs and source locations against the
artifacts, whoever collected them. Keep review decisions with the reviewer.

Before reporting, use the
[benchmark guide](../../bench/README.md) to measure missing paths and test
viable improvements locally without waiting for another request. Use an
isolated copy for experiments. Leave a check open only if a specific
technical constraint or required approval blocks it. Explain the blocker
and complete all other checks.

Compare the PR base and final code on the same interpreter
with matching inputs and outcomes. Separate setup and teardown from
steady-state requests, and normal traffic from exceptional paths.

Count executed Python instructions per operation including callees. State
the counting boundary and exclusions. Include a table for the user with
base, final and delta for every path, even when unchanged or no finding
remains. Flag missing measurements and different outcomes explicitly.
Use disassembly to explain changes. Check whether removing redundant work
in the surrounding path can offset added cost without weakening checks.
Repeat comparisons against the original base after optimization.

Do not use elapsed time, throughput or ABBA results as review evidence.
Environment noise can obscure small changes. Instruction counts describe
Python work and cannot establish latency or the cost of native calls.

## Hand off findings and proposals

Lead with blockers. Summarize simplicity, responsibility boundaries, duplicate
work and executed bytecode separately. Rank recommended changes by impact.
For each, give the file and line, evidence, smallest viable change, trade-offs
and a way to verify it. List rejected alternatives and why. If no candidate
emerges, identify the paths examined and the evidence for that conclusion.
Label unmeasured gains as hypotheses. Distinguish required work from avoidable
overhead and pre-existing opportunities from regressions.

Report the test boundaries checked, results and remaining uncertainty even
when there are no findings. Recheck fixes and affected behavior with the
same reviewer until no material findings remain.

For runtime changes, report performance review status separately. Both
reviewer and implementer must keep the overall review open until they have
verified the per-path counts, explained the deltas and assessed nearby
opportunities to reduce work. State what remains if evidence is missing.
