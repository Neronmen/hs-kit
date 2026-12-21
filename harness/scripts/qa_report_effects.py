#!/usr/bin/env python3
"""qa_report_effects.py — a QA report may not claim a measured difference it did not judge.

A section of a QA report that compares a continuous measure (time, memory, tokens, cost,
size) between two runs must carry an effect `Verdict:` line from `effect_interval.py`'s
vocabulary — `higher | lower | within_margin | inconclusive`. A comparison with no such line,
or a `Verdict:` that names a difference the vocabulary does not have ("same", "no
difference", "equal"), is a finding: inconclusive is never a pass. The test verdict
(`PASS | PASS_WITH_RISK | BLOCKED`) is a different question and is left alone.

What counts as a comparison is deliberately narrow — a direction word beside a number with
a unit, or two unit-bearing numbers joined by `vs` / `→` / `->` — so a single "Time: 41 s"
or "first run 2 fail → rerun 0 fail" is not one. Rule: harness/rules/measured-effect.md.

CLI: qa_report_effects.py <report.md>...   exit 0 clean · 1 findings · 2 unreadable
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import List

EFFECT_VERDICTS = ("higher", "lower", "within_margin", "inconclusive")
TEST_VERDICTS = ("PASS", "PASS_WITH_RISK", "BLOCKED")
_UNIT = r"\d+(?:[.,]\d+)?\s*(?:%|ms|µs|us|s|sec|secs|seconds?|min|m|h|KB|MB|GB|KiB|MiB|GiB|tokens?|tok|x|×|\$)(?![\w])"
_DIRECTION = re.compile(
    r"\b(?:faster|slower|speed-?ups?|slow-?downs?|regress(?:ed|ion|es)?|improv(?:ed|ement|es)?|"
    r"reduc(?:ed|tion|es)|increas(?:ed|es)|decreas(?:ed|es)|saves?|saved|cheaper|costlier|"
    r"lighter|heavier|smaller|larger|bigger)\b[^\n]*?" + _UNIT
    + r"|" + _UNIT + r"[^\n]*?\b(?:faster|slower|regression|improvement|cheaper|smaller|larger|less|more)\b",
    re.I)
_JOINED = re.compile(_UNIT + r"\s*(?:vs\.?|→|->)\s*~?" + _UNIT, re.I)
_VERDICT_LINE = re.compile(r"^\s*(?:[-*]\s*)?\**Verdict\**\s*:\s*\**`?([A-Za-z_ -]+?)`?\**\s*(?:[—(;,.]|$)", re.M)
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$")


def _sections(text: str):
    """(title, body) per `## ` section; the preamble is titled ''."""
    parts = re.split(r"(?m)^## +", text)
    yield "", parts[0]
    for chunk in parts[1:]:
        title, _, body = chunk.partition("\n")
        yield title.strip(), body


# A rate (coverage, pass fraction, accuracy) is sampled-rate-reporting's, not this gate's.
_RATE = re.compile(r"\b(?:coverage|pass(?:ing)? (?:rate|fraction)|accuracy|recall|precision)\b", re.I)


def _claims(body: str) -> List[str]:
    out = []
    for line in body.splitlines():
        if _TABLE_SEP.match(line) or _VERDICT_LINE.match(line) or _RATE.search(line):
            continue
        if _DIRECTION.search(line) or _JOINED.search(line):
            out.append(line.strip())
    return out


def findings(text: str) -> List[str]:
    """Every unjudged or mis-judged comparison in a QA report, as one sentence each."""
    out: List[str] = []
    for title, body in _sections(text):
        verdicts = [v.strip() for v in _VERDICT_LINE.findall(body)]
        effect = [v for v in verdicts if v.upper() not in TEST_VERDICTS]
        for v in effect:
            if v.lower() not in EFFECT_VERDICTS:
                out.append("section %r: `Verdict: %s` is not an effect verdict (%s) — a tie "
                           "the runs cannot tell apart is `inconclusive`, never a pass"
                           % (title or "(top)", v, " | ".join(EFFECT_VERDICTS)))
        claims = _claims(body)
        if claims and not [v for v in effect if v.lower() in EFFECT_VERDICTS]:
            out.append("section %r compares a measured value with no effect `Verdict:` line "
                       "(effect_interval.py): %s" % (title or "(top)", claims[0][:160]))
    return out


def qa_reports(plan_dir: Path) -> List[Path]:
    """Markdown files under a plan whose first heading is a QA report."""
    found = []
    for p in sorted(plan_dir.rglob("*.md")):
        try:
            head = next((ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.startswith("# ")), "")
        except OSError:
            continue
        if head[2:].strip().lower().startswith("qa report"):
            found.append(p)
    return found


def main(argv=None) -> int:
    paths = (argv if argv is not None else sys.argv[1:])
    if not paths:
        print("usage: qa_report_effects.py <report.md>...")
        return 2
    rc = 0
    for raw in paths:
        try:
            text = Path(raw).read_text(encoding="utf-8")
        except OSError as exc:
            print("%s: unreadable: %s" % (raw, exc))
            return 2
        for f in findings(text):
            print("%s: %s" % (raw, f))
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
