"""Which files a Playwright config selects, read off its JSON reporter's `config.projects`.

A spec that throws while Playwright loads it (an env var the run hands it, unset here) is
missing from `--list`, though the config names it: `testDir`, `testMatch`, `testIgnore`,
matched as Playwright 1.63 `collectFilesForProject` does -- a file under `testDir` (no
`node_modules` segment) with a test extension, `testMatch` and not `testIgnore`. A string
pattern is a minimatch glob over the absolute path (`**/` prefixed unless it starts so,
`nocase`, `dot`); a RegExp arrives as `/source/flags` and is searched.

WHAT IT CANNOT SEE
    * `.gitignore` files under `testDir` (`respectGitIgnore`): a target the repo ignores is
      no file a run asks for.
    * A glob it does not read (`!(…)`, a leading `!`) or a RegExp outside the shared subset
      (`aliases.translate_regex`): `Unreadable`, never a guess.
"""
from __future__ import annotations

import os
import re
from typing import Any, Callable

from .aliases import _Opaque, translate_regex

_EXTS = frozenset({".js", ".ts", ".mjs", ".mts", ".cjs", ".cts", ".jsx", ".tsx", ".mjsx", ".mtsx",
                   ".cjsx", ".ctsx"})
_REGEXP = re.compile(r"^/(.+)/([dgimsuyv]*)$", re.S)


class Unreadable(ValueError):
    pass


def _braces(p: str) -> "list[str]":
    depth, start = 0, -1
    for i, ch in enumerate(p):
        if ch == "\\":
            continue
        if ch == "{" and (i == 0 or p[i - 1] != "\\"):
            depth += 1
            start = i if depth == 1 else start
        elif ch == "}" and depth:
            depth -= 1
            if not depth:
                parts, d, last = [], 0, start + 1
                for j in range(start + 1, i):
                    d += {"{": 1, "}": -1}.get(p[j], 0)
                    if p[j] == "," and not d:
                        parts.append(p[last:j])
                        last = j + 1
                if not parts:
                    continue
                parts.append(p[last:i])
                return [x for part in parts for x in _braces(p[:start] + part + p[i + 1:])]
    return [p]


def _alts(s: str) -> "list[str]":
    out, d, last = [], 0, 0
    for j, ch in enumerate(s):
        d += {"(": 1, ")": -1}.get(ch, 0)
        if ch == "|" and not d:
            out.append(s[last:j])
            last = j + 1
    return out + [s[last:]]


def _segment(s: str) -> str:
    out, i = [], 0
    while i < len(s):
        ch = s[i]
        if ch in "@?+*!" and s[i + 1:i + 2] == "(":
            d, j = 1, i + 2
            while j < len(s) and d:
                d += {"(": 1, ")": -1}.get(s[j], 0)
                j += 1
            if d or ch == "!":
                raise Unreadable(s)
            body = "(?:%s)" % "|".join(_segment(a) for a in _alts(s[i + 2:j - 1]))
            out.append(body + {"@": "", "?": "?", "+": "+", "*": "*"}[ch])
            i = j
        elif ch == "*":
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = s.find("]", i + 2)
            if j < 0:
                out.append(re.escape(ch))
                i += 1
                continue
            body = s[i + 1:j]
            out.append("[%s]" % (("^" + body[1:]) if body[:1] == "!" else body).replace("\\", "\\\\"))
            i = j + 1
        elif ch == "\\" and i + 1 < len(s):
            out.append(re.escape(s[i + 1]))
            i += 2
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


def _glob(pattern: str) -> "Callable[[str], bool]":
    if pattern.startswith("!"):
        raise Unreadable(pattern)
    if not pattern.startswith("**/"):
        pattern = "**/" + pattern
    res = []
    for alt in _braces(pattern):
        segs = alt.split("/")
        parts = []
        for k, seg in enumerate(segs):
            last = k == len(segs) - 1
            if seg == "**":
                parts.append(".*" if last else "(?:[^/]*/)*")
            else:
                parts.append(_segment(seg) + ("" if last else "/"))
        res.append(re.compile("".join(parts), re.I))
    return lambda path: any(r.fullmatch(path) for r in res)


def _searches(rx: "re.Pattern[str]") -> "Callable[[str], bool]":
    return lambda path: bool(rx.search(path))


def _matcher(patterns: Any) -> "Callable[[str], bool]":
    tests: "list[Callable[[str], bool]]" = []
    for p in patterns if isinstance(patterns, list) else [patterns]:
        if not isinstance(p, str):
            raise Unreadable(repr(p))
        m = _REGEXP.match(p)
        if m:
            try:
                rx = translate_regex(m.group(1), m.group(2).replace("g", "").replace("y", "").replace("d", ""))
            except _Opaque:
                raise Unreadable(p) from None
            tests.append(_searches(rx))
        else:
            tests.append(_glob(p))
    return lambda path: any(t(path) for t in tests)


def selector(doc: Any) -> "Callable[[str], bool]":
    """A predicate over a real absolute path: some project of `doc` (the JSON reporter's
    output) selects it. Raises `Unreadable` naming a pattern it does not read, ValueError
    for a document carrying no projects."""
    projects = (doc.get("config") or {}).get("projects") if isinstance(doc, dict) else None
    if not isinstance(projects, list) or not projects:
        raise ValueError("no `config.projects`")
    picks = []
    for p in projects:
        test_dir = p.get("testDir")
        if not isinstance(test_dir, str):
            raise ValueError("a project without `testDir`")
        picks.append((test_dir, _matcher(p.get("testMatch") or []), _matcher(p.get("testIgnore") or [])))

    def selects(path: str) -> bool:
        for test_dir, match, ignore in picks:
            rel = os.path.relpath(path, os.path.realpath(test_dir))
            if rel.startswith("..") or "node_modules" in rel.split(os.sep):
                continue
            full = os.path.join(test_dir, rel)
            if os.path.splitext(path)[1] in _EXTS and match(full) and not ignore(full):
                return True
        return False
    return selects
