#!/usr/bin/env python3
"""text_lines.py — split a line-delimited file the way its writer delimited it.

A writer ends each line with "\\n" alone. str.splitlines() also breaks at U+2028,
U+2029, U+0085, \\x0b, \\x0c and \\x1c-\\x1e; json.dumps(..., ensure_ascii=False) leaves
the first three raw inside a string, so splitlines() tears that record in two and
both halves fail to parse.
"""

import json


def lines(text: str) -> list:
    """The lines of `text` cut at "\\n" only, a trailing "\\r" dropped, no final empty."""
    out = text.split("\n")
    if out and out[-1] == "":
        out.pop()
    return [ln[:-1] if ln.endswith("\r") else ln for ln in out]


def json_records(text: str):
    """Each line of JSONL `text` that parses to an object. A torn, non-object or
    too-deep line is skipped; its neighbours still read."""
    for line in lines(text):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(rec, dict):
            yield rec
