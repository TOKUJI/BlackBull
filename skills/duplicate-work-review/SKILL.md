---
name: duplicate-work-review
description: Find repeated work and copied Python logic in BlackBull changes and surrounding paths. Use during independent review or when evaluating consolidation.
---

# Review duplicate work

Trace one operation from input to observable output. Include unchanged callers,
callees, adjacent middleware and sibling protocols. Separate startup, connection,
request, message and cleanup. For prose-only changes check for duplicate rules
and identify the canonical source. State why runtime checks do not apply.

## Find candidates

For Python changes use a Python version that parses both revisions. Run the [scanner](scripts/scan.py) from the repository root
on the affected functions and helpers. Include relevant files outside blackbull/
as additional paths. Repeat on the base for comparison. Use the same scanner.

```sh
timeout 60 python3 skills/duplicate-work-review/scripts/scan.py blackbull --focus FUNCTION
```

Repeat `--focus` for additional bare function names, or omit it for all functions.
Locations give the definition line and, for blocks, the first statement line.
The scanner groups function bodies and three-statement windows by AST with
parameter and local names normalized. It also lists repeated call sites per
function. Review scope, aliases, literals, effects and ownership before merging.
Nested bindings and dynamic dispatch can obscure or falsely suggest matches.

Follow each input and intermediate result across boundaries even with no hits.
Look for repeated parsing, validation, scans, copies, conversions, construction
and cleanup, including short expressions, inlined logic, different algorithms,
loop iterations and results overwritten before use.

## Verify and propose

- Separate duplicated rules on mutually exclusive paths from repeated work on
  one path. Check branches, early returns, exceptions and changes to inputs.
  Compare how often each result is needed with how often it is produced.
- For runtime paths reuse the [bytecode comparison](../bytecode-compare/SKILL.md)
  in the parent review. Check per-case instruction executions at the candidate
  sites and inside callees, including differently named copies. Verify that
  an instruction used to count calls runs exactly once per invocation. Compare
  outcomes and executions on both revisions. Report unexercised branches.
- For each material candidate give both locations, input, frequency and the
  smallest safe consolidation or reason to keep it. Consider reusing a result,
  combining passes, sharing a rule or moving invariant work to setup. Preserve
  validation, error behavior, lifetimes and protocol ownership. Distinguish
  maintenance benefits from saved execution. Report coverage and gaps even
  when no candidate survives.
