# Coverage and edge cases (on-demand)

Load when: checking coverage, defining test scope, or validating error paths.

## Scope by change type

| Change | Minimum scope |
|---|---|
| New feature | new test (intentional failure → implement → green) + full unit suite |
| Bug fix | regression test targeting the exact bug + full related suite |
| Refactor | existing suite (no new tests unless a gap is found) |
| Coverage check | full suite with `--cov` |

## Coverage thresholds

Read the floor the repo declares — never a number of this skill's own. Sources and the
no-floor rule: `references/qa-report-format.md` ("Thresholds come from the repo"). In
short: a declared floor is judged and its source named; no floor ⇒ the number is
`reported`, not judged. Branches hide in `if/else`; a critical path (auth, state mutation,
gate logic) with an uncovered branch is `PASS_WITH_RISK` naming the file/function.

Command: `hs-code test run --coverage` when the code map declares floors; in this repo the
floors gate is `scripts/coverage_gate.py` over `harness/data/coverage-floors.yaml`.

## Error paths and edge cases

Checklist before closing a TDD cycle:

- [ ] Happy path has a test
- [ ] Boundary inputs (empty, None, overflow, wrong type) are tested
- [ ] Error handlers and exception paths have coverage
- [ ] State mutation after failure is safe (rollback / fail-closed)
- [ ] No flaky tests (race condition, shared state) — if found → record in `PASS_WITH_RISK`, do not skip
- [ ] Test isolation: every test is self-contained, no ordering dependency

## Analyzing results

Prioritize in this order:
1. **Test FAIL** — read the stack trace, identify root cause before fixing
2. **Flaky** — inconsistent pass/fail → race condition or state leak
3. **Slow** (>5s/test) — a smell; record in risk if no plan exists
4. **Intentional skip?** — a skip that hides a failure is treated as FAIL until confirmed

Every coverage gap requires a specific `file:function` — a percentage alone is not sufficient evidence.

## Systematic gap-finding (when the checklist feels ad-hoc)

The checklist above is hand-built and covers ~2 of the 13 edge dimensions (boundary inputs, error paths). For a non-trivial new-feature code-path where a coverage gap is suspected but not yet named, **consider** `hs:scenario <target>` to decompose the path across all 13 dimensions (timing/race, authorization, data integrity, integration, business logic, …) and surface the untested ones —
turning a vague "coverage gap" into named `file:function` targets. Advisory, not a gate; skip for trivial or already-covered changes.
