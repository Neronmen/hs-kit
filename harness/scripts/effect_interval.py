#!/usr/bin/env python3
"""effect_interval.py — a confidence interval for the EFFECT between two measured series.

The failure this exists to stop: "B is 9% slower than A", read off two medians of a handful
of timings each, or "no difference" read off two ranges that overlap. A continuous measure
(wall time, memory, tokens, cost) differs only when the interval of the DIFFERENCE (or the
ratio) excludes no-change; each side's own range is spread, not uncertainty, and two
overlapping per-side ranges prove nothing either way. The rate-shaped twin is `wilson.py`.

Stdlib only, deterministic (seeded resampling): a percentile bootstrap of the chosen
statistic. `--paired` resamples PAIRS (run i of A beside run i of B, interleaved on the
same machine state) and measures the per-pair effect; otherwise each side resamples on its
own. Sampling the way the runs were taken is the point — a paired design judged unpaired
throws away the noise it cancelled.

Verdicts — `inconclusive` is never a pass:
  higher         the effect interval lies wholly above no-change (B > A)
  lower          wholly below (B < A)
  within_margin  wholly inside the declared ±margin (only with --margin)
  inconclusive   anything else, and every run with fewer than MIN_N per side

Exit: 0 a decided verdict (matching --expect when given) · 1 inconclusive or not the
expected verdict · 2 invalid input. Rule: harness/rules/measured-effect.md.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from pathlib import Path
from statistics import fmean, median
from typing import Callable

STATS = ("median", "mean", "p95")
SCALES = ("diff", "ratio")
VERDICTS = ("higher", "lower", "within_margin", "inconclusive")
MIN_N = 5          # below this the percentile bootstrap cannot cover; the verdict is inconclusive
MIN_N_P95 = 20     # a p95 of fewer runs is the maximum or next to it

EXIT_DECIDED = 0
EXIT_INCONCLUSIVE = 1
EXIT_INVALID = 2


def _p95(xs):
    s = sorted(xs)
    pos = 0.95 * (len(s) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


_STAT: dict[str, Callable[[list[float]], float]] = {
    "median": median, "mean": fmean, "p95": _p95}


def _effect(a_stat: float, b_stat: float, scale: str) -> float:
    if scale == "ratio":
        if a_stat <= 0:
            raise ValueError("ratio needs a positive baseline statistic, got %r" % a_stat)
        return b_stat / a_stat
    return b_stat - a_stat


def _quantile(sorted_xs, q):
    pos = q * (len(sorted_xs) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_xs) - 1)
    return sorted_xs[lo] + (sorted_xs[hi] - sorted_xs[lo]) * (pos - lo)


def interval(a, b, *, stat="median", scale="diff", paired=False, conf=0.95,
             resamples=10000, seed=0, margin=None) -> dict:
    """The effect of B over A with its bootstrap interval and verdict. Raises ValueError on bad input."""
    a = [float(x) for x in a]
    b = [float(x) for x in b]
    if stat not in STATS or scale not in SCALES:
        raise ValueError("stat must be one of %s, scale one of %s" % (STATS, SCALES))
    if not (0.5 < conf < 1.0):
        raise ValueError("conf must lie in (0.5, 1)")
    if not a or not b:
        raise ValueError("both series need at least one value")
    if any(not math.isfinite(x) for x in a + b):
        raise ValueError("every value must be finite")
    if paired and len(a) != len(b):
        raise ValueError("--paired needs equal lengths, got %d and %d" % (len(a), len(b)))
    if stat == "p95" and min(len(a), len(b)) < MIN_N_P95:
        raise ValueError("p95 needs at least %d runs per side (got %d/%d): with fewer it is "
                         "the maximum or next to it" % (MIN_N_P95, len(a), len(b)))
    if margin is not None and margin < 0:
        raise ValueError("margin must be >= 0")
    f = _STAT[stat]
    rng = random.Random(seed)
    point = _effect(f(a), f(b), scale)
    draws = []
    if paired:
        n = len(a)
        for _ in range(resamples):
            idx = [rng.randrange(n) for _ in range(n)]
            draws.append(_effect(f([a[i] for i in idx]), f([b[i] for i in idx]), scale))
    else:
        for _ in range(resamples):
            ra = [a[rng.randrange(len(a))] for _ in a]
            rb = [b[rng.randrange(len(b))] for _ in b]
            draws.append(_effect(f(ra), f(rb), scale))
    draws.sort()
    alpha = 1.0 - conf
    lo, hi = _quantile(draws, alpha / 2), _quantile(draws, 1 - alpha / 2)
    null = 1.0 if scale == "ratio" else 0.0
    reasons = []
    if min(len(a), len(b)) < MIN_N:
        verdict = "inconclusive"
        reasons.append("fewer than %d runs per side: the interval cannot be trusted" % MIN_N)
    elif margin is not None and null - margin <= lo and hi <= null + margin:
        verdict = "within_margin"
    elif lo > null:
        verdict = "higher"
    elif hi < null:
        verdict = "lower"
    else:
        verdict = "inconclusive"
        reasons.append("the effect interval contains no-change (%g)" % null)
    return {
        "stat": stat, "scale": scale, "paired": paired, "conf": conf,
        "resamples": resamples, "seed": seed, "margin": margin,
        "n_a": len(a), "n_b": len(b),
        "a": f(a), "b": f(b), "effect": point, "lower": lo, "upper": hi,
        "no_change": null, "verdict": verdict, "reasons": reasons,
        # Spread is reported so nobody reads it as uncertainty: it is how wide each side ran.
        "spread": {"a": [min(a), max(a)], "b": [min(b), max(b)]},
    }


def _series(value: str):
    p = Path(value)
    if p.is_file():
        text = p.read_text(encoding="utf-8").strip()
        if text.startswith("["):
            return json.loads(text)
        return [x for x in text.replace(",", " ").split()]
    return [x for x in value.replace(",", " ").split()]


def _render(r: dict) -> str:
    unit = "x" if r["scale"] == "ratio" else ""
    return ("A %s=%g (n=%d)   B %s=%g (n=%d)%s\n"
            "effect B vs A (%s) = %g%s   %.0f%% CI [%g, %g]\n"
            "Verdict: %s%s"
            % (r["stat"], r["a"], r["n_a"], r["stat"], r["b"], r["n_b"],
               "   paired" if r["paired"] else "",
               r["scale"], r["effect"], unit, r["conf"] * 100, r["lower"], r["upper"],
               r["verdict"], ("  — " + "; ".join(r["reasons"])) if r["reasons"] else ""))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="confidence interval for the effect between two measured series")
    p.add_argument("--a", required=True, help="baseline series: comma/space list, or a file (JSON list or one value per line)")
    p.add_argument("--b", required=True, help="candidate series, same forms")
    p.add_argument("--paired", action="store_true", help="run i of A pairs with run i of B")
    p.add_argument("--stat", choices=STATS, default="median")
    p.add_argument("--scale", choices=SCALES, default="diff", help="diff = B-A, ratio = B/A")
    p.add_argument("--conf", type=float, default=0.95)
    p.add_argument("--resamples", type=int, default=10000)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--margin", type=float, help="equivalence margin around no-change, same unit as the effect")
    p.add_argument("--expect", choices=VERDICTS[:3], help="exit 0 only on this verdict")
    p.add_argument("--json", action="store_true")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        r = interval(_series(args.a), _series(args.b), stat=args.stat, scale=args.scale,
                     paired=args.paired, conf=args.conf, resamples=args.resamples,
                     seed=args.seed, margin=args.margin)
    except (ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc)}) if args.json else "invalid: %s" % exc)
        return EXIT_INVALID
    print(json.dumps(r) if args.json else _render(r))
    if r["verdict"] == "inconclusive":
        return EXIT_INCONCLUSIVE
    if args.expect and r["verdict"] != args.expect:
        return EXIT_INCONCLUSIVE
    return EXIT_DECIDED


if __name__ == "__main__":
    sys.exit(main())
