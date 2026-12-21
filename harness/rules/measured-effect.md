# Measured effect (on-demand)

Load when a claim compares a **continuous measure** between two runs, builds, or
candidates — wall time, latency, memory, tokens, cost, size: "B is 9% slower", "the
rewrite saves 2 s", "no measurable difference". The engine is
`harness/scripts/effect_interval.py`.

The two neighbours own the other number shapes; this rule does not repeat them:
`counting-discipline.md` (is the count itself sound — denominator, exclusions, did the
measurement run) and `sampled-rate-reporting.md` (a rate `k/n` and its Wilson interval).
Every check those two require still applies to the runs behind an effect.

## The claim grammar

A difference is claimed only from the **interval of the effect** — the difference
(`B − A`) or the ratio (`B / A`) — never from the two sides' own numbers:

```
python3 harness/scripts/effect_interval.py --a base.json --b cand.json [--paired] --json
```

- `higher` / `lower` — the effect interval lies wholly on one side of no-change.
- `within_margin` — the interval lies wholly inside a margin you **declared before the
  run** (`--margin`), never one picked after seeing the numbers.
- `inconclusive` — anything else, and every comparison with fewer than 5 runs a side.

**`inconclusive` is never a pass.** It is not "the same", not "no regression", not "no
measurable difference" — it means the runs cannot tell. The honest next step is more runs
(or a quieter machine), or reporting it as unknown. Write the line as
`Verdict: <verdict>` beside the effect and its interval, with the command that produced it.

## What is not the answer

- **Spread is not uncertainty.** The min–max of each side says how wide it ran, not how
  sure the effect is. Report it, labelled as spread.
- **Overlapping per-side ranges or intervals are not a comparison**, in either direction:
  overlap does not prove "no difference", and a gap between two point values does not
  prove one.
- **A tail needs runs.** A p95 of fewer than 20 runs is the maximum or next to it; the
  engine refuses it.

## Sample the way you will judge

Interleave A and B on the same machine state and pass `--paired` when run i of A sits
beside run i of B — pairing cancels the drift both share. Judging a paired design
unpaired throws that away; judging an unpaired one paired invents a link. Fix the number
of runs before the first one, record what else was running, and label each answer to
"what limited this measurement" with the four evidence labels (`[OBSERVED]` /
`[DERIVED]` / `[PRIOR]` / `[ASSUMED]`, defined in `verification-mechanism.md`).

## The failure this rule exists to prevent

"Measured 9% slower" read off two medians of three runs each on a loaded machine, then
carried into a decision. Three signs it has happened: no interval of the difference
appears anywhere; the word "same" or "no difference" stands where `inconclusive` belongs;
the run count is absent or was chosen after the numbers came in.
