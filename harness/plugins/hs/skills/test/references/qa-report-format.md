# QA report format (on-demand)

Load when: generating a QA report after running the suite.

Rules: concise; list **ALL** failures — do not summarize away names; sacrifice grammar for concision.
Write it under the active plan (`plans/<plan>/reports/`): `hs-run test next` reads every QA report
there and will not report `verified` while one compares a measured value without an effect
`Verdict:` line (state `effect_unjudged`).

## Thresholds come from the repo, or there are none

A threshold is a floor the project DECLARED, read live and named with its source:
`codemap.yaml` `coverage.floors` (what `hs-code test --coverage` judges against), the
harness's own `harness/data/coverage-floors.yaml` in this repo, `pyproject.toml`
`[tool.coverage.report] fail_under`, jest/vitest `coverageThreshold`. Found none ⇒ the
Threshold cell is `—`, the source is `no configured threshold`, and the status is
`reported`: the number is shown, never judged PASS/FAIL. Never type a percentage the repo
did not declare. A critical path (auth, state mutation, gate logic) with an uncovered
branch is a PASS_WITH_RISK naming the file/function, whatever the floor says.

## Template

```markdown
# QA Report — {date} — {scope / plan}

## Summary
- **Total**: X tests | **Pass**: X | **Fail**: X | **Skip**: X
- **Time**: Xs
- **Runs**: first run X fail → rerun X fail (omit when there was one run)

## Coverage
| Metric | Value | Threshold | Threshold source | Status |
|--------|-------|-----------|------------------|--------|
| Lines  | X%    | Y%        | `codemap.yaml` `coverage.floors.<group>` | PASS/FAIL |
| Branches | X%  | —         | no configured threshold | reported |

Specific gaps (if any): `file:function` — percentage alone is not sufficient.

## Test failures (list all)

Every test that failed in ANY run, the first run included. A test that failed and then
passed on a rerun stays listed, marked `flaky: failed run 1, passed run 2` — the rerun is
evidence the test is unstable, not evidence the failure never happened.

### `harness/tests/path/test_module.py::TestClass::test_name`
- **Error**: <short message>
- **Root cause**: <1 line>
- **Suggested fix**: <specific action>

## Costs
- **Wall time / CPU / tokens / money**: the measured value, or `unknown` — never `0` for a
  cost nobody measured.

## Comparisons (only when two runs are compared)

One entry per compared measure (before/after, A/B). The effect is judged on its own interval
(`"${HARNESS_BIN_ROOT:-.}"/harness/scripts/effect_interval.py`), never on two numbers side by side — rule `"${HARNESS_BIN_ROOT:-.}"/harness/rules/measured-effect.md`.

### <measure> — A: <baseline> · B: <candidate>
- A: median Xs (n=N, spread [min, max]) · B: median Ys (n=N, spread [min, max])
- Effect B−A: Zs, 95% CI [lo, hi] — `effect_interval.py --a … --b … [--paired]`
- Verdict: higher | lower | within_margin | inconclusive

## Items to watch
1. <risk / flaky / slow — record PASS_WITH_RISK if not blocking>

## Verdict

`PASS` | `PASS_WITH_RISK` | `BLOCKED`

> PASS_WITH_RISK: state the specific risk + file/function.
> BLOCKED: list the FAIL checks that block the hard stage.
```

## Accompanying artifact

After the report is complete → write `verification.yaml` (schema `"${HARNESS_BIN_ROOT:-.}"/harness/schemas/artifact-verification.json`, rule `"${HARNESS_BIN_ROOT:-.}"/harness/rules/verification-mechanism.md`).
Details: `references/verification-artifact.md`.

## Saving the report

Use the naming pattern injected by hooks (timestamp + scope in the filename). Save to `plans/<plan>/reports/` or `plans/reports/` if no plan is active.
