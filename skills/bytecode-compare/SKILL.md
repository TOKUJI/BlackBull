---
name: bytecode-compare
description: Compare executed BlackBull Python instructions across revisions for specified operations. Verify outcomes, report per-function deltas and locate added work.
---

# Compare executed bytecode

When assigned as a [measurement worker](../../AGENTS.md#code-review-rules),
run the requested comparisons yourself and return the evidence to the
requester. Write only in the run directory. Leave review and implementation
decisions to the requester.

Establish the base, target, operation boundaries and expected outcomes.
Run trusted local code only. Use the same interpreter and driver for both
sides. From the repository root, pass commit IDs or worktree directories.
Use `.` for uncommitted changes. Only `blackbull/` is copied.

```sh
timeout 240 .venv/bin/python bench/micro/bytecode_compare.py --base BASE --target TARGET
```

The [default cases](../../bench/micro/dispatch_cases.py) cover one warmed
application call. Native HTTP includes constructing the Connection. Mount
cases and ASGI calls start with prepared input. The control registers both
paths to allow equivalent responses. Compare each row only to its counterpart.

For another boundary, use an existing [instrument](../../bench/micro/README.md)
if it fits. Otherwise create a driver in a fresh directory from
`.venv/bin/python bench/lib/results.py bytecode_compare`. Pass it with
`--cases FILE`. Define `cases()` returning a mapping of names to zero-argument
factories. Each returns a coroutine. Only the await is measured. Return a
stable JSON result or a zero-argument function to extract it after counting.
Check status, content, terminal events and relevant side effects. Keep
unrelated tasks out of the loop. Separate setup, steady state, teardown
and errors.

## Verify and report

Use the printed run directory. Check `comparison.json` for both revisions,
imported source hashes, outcomes and nonzero counts. Each side runs in a
fresh Python 3.12+ process with 100 warmups and 10 checked samples. Report
different outcomes separately and use an equivalent control when possible.
Investigate variation without dropping samples.

Show base, target and signed delta for every requested case, including
unchanged rows. Include each row's signed function deltas from the tool
and verify their sum. Group rows only if every function delta matches.
For increases, inspect each arm's `cases[case].instructions` (qualified
name, first line, then offset, opcode and executions) and matching source
in `tmp/base` and `tmp/target`. Verify each cited line with `rg -n` or
`nl -ba` in that arm's snapshot. The function's first line may be far
from the changed operation. Explain the added work and report gaps and
the evidence directory.

Counts include BlackBull callees and generated methods with BlackBull
module globals. They exclude testing helpers, user code, other packages
and C internals. Application cases exclude sockets, TLS and protocol
parsing. Do not infer elapsed time or throughput from counts or use
timings as review evidence.
