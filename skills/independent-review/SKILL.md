---
name: independent-review
description: Independently review BlackBull changes before handoff or on a pull request, including whether changed tests exercise observable behavior through the project harness.
---

# Independent review

Review the change against its base and acceptance criteria. Include pending
edits for a local review. Apply the [Code Review Rules](../../AGENTS.md#code-review-rules)
and architecture invariants. Try to disprove the claimed behavior.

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

Once correctness and security findings are resolved, check the performance
evidence against the same base. Report actionable findings with a location,
observable impact and a focused fix. In the internal handoff, identify the
test boundaries checked and any missing evidence. Recheck fixes and affected
behavior with the same reviewer.
