"""codegraph.test.mutation_reports -- a mutation tool's report read back as mutants.

`stryker-json` (the mutation-testing-elements schema Stryker writes, `schemaVersion` 1.x/2.x):
`files.<path>.mutants[]` with `mutatorName`, `replacement`, `status`, `location` (line and
column counted from 1, end exclusive), `killedBy` (test ids, named through
`testFiles.<path>.tests[]`). A mutant is keyed by WHERE it is -- file, mutator, start, end,
replacement -- never by its `id`, which the tool renumbers run to run.

Status:  Killed, Timeout -> killed · Survived -> survived · NoCoverage -> survived, flagged
`no_coverage` (no test reached it) · CompileError, RuntimeError -> invalid · Ignored, Pending
-> excluded (outside the denominator, counted) · anything else -> error, named.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

FORMATS = ("stryker-json",)
_MAJORS = ("1", "2")
STATUS = {"Killed": "killed", "Timeout": "killed", "Survived": "survived",
          "NoCoverage": "survived", "CompileError": "invalid", "RuntimeError": "invalid",
          "Ignored": "excluded", "Pending": "excluded"}


class ReportError(ValueError):
    """A report this reader cannot take: the key it lacks, or the version it does not know."""


@dataclass(frozen=True)
class ToolMutant:
    file: str
    mutator: str
    start: "tuple[int, int]"
    end: "tuple[int, int]"
    replacement: str
    tool_status: str
    original: str = ""
    killed_by: "tuple[str, ...]" = ()
    reason: str = ""

    @property
    def key(self) -> "tuple[str, str, tuple[int, int], tuple[int, int], str]":
        return (self.file, self.mutator, self.start, self.end, self.replacement)

    @property
    def status(self) -> str:
        return STATUS.get(self.tool_status, "error")

    @property
    def no_coverage(self) -> bool:
        return self.tool_status == "NoCoverage"


def _point(loc: Any, key: str, at: str) -> "tuple[int, int]":
    p = loc.get(key) if isinstance(loc, dict) else None
    if not (isinstance(p, dict) and isinstance(p.get("line"), int) and isinstance(p.get("column"), int)):
        raise ReportError("%s: `location.%s` needs `line` and `column`" % (at, key))
    return p["line"], p["column"]


def cut(source: str, start: "tuple[int, int]", end: "tuple[int, int]") -> str:
    """The text between two 1-based (line, column) points, end exclusive."""
    lines = source.split("\n")
    (l1, c1), (l2, c2) = start, end
    if not (1 <= l1 <= l2 <= len(lines)):
        return ""
    if l1 == l2:
        return lines[l1 - 1][c1 - 1:c2 - 1]
    return "\n".join([lines[l1 - 1][c1 - 1:]] + lines[l1:l2 - 1] + [lines[l2 - 1][:c2 - 1]])


def _tests(doc: dict) -> "dict[str, str]":
    out: "dict[str, str]" = {}
    for path, f in (doc.get("testFiles") or {}).items():
        for t in (f.get("tests") or []) if isinstance(f, dict) else []:
            if isinstance(t, dict) and "id" in t:
                out[str(t["id"])] = "%s::%s" % (path, t.get("name", t["id"])) if path else str(t.get("name"))
    return out


def read(doc: Any, fmt: str = "stryker-json") -> "list[ToolMutant]":
    """Every mutant of the report, sorted by key. `ReportError` on a shape it cannot read."""
    if fmt not in FORMATS:
        raise ReportError("report format %r is not read here; known: %s" % (fmt, ", ".join(FORMATS)))
    if not isinstance(doc, dict):
        raise ReportError("the report is not a JSON object")
    version = str(doc.get("schemaVersion", ""))
    if version.split(".", 1)[0] not in _MAJORS:
        raise ReportError("`schemaVersion` %r: this reader knows %s.x" % (version, ".x and ".join(_MAJORS)))
    files = doc.get("files")
    if not isinstance(files, dict):
        raise ReportError("the report has no `files` object")
    names = _tests(doc)
    out: "list[ToolMutant]" = []
    for path, f in files.items():
        at = "files.%s" % path
        if not isinstance(f, dict) or not isinstance(f.get("mutants"), list):
            raise ReportError("%s: needs a `mutants` list" % at)
        raw = f.get("source")
        source = raw if isinstance(raw, str) else ""
        for i, m in enumerate(f["mutants"]):
            mat = "%s.mutants[%d]" % (at, i)
            if not isinstance(m, dict):
                raise ReportError("%s is not an object" % mat)
            for key in ("mutatorName", "status", "location"):
                if key not in m:
                    raise ReportError("%s: no `%s`" % (mat, key))
            start, end = _point(m["location"], "start", mat), _point(m["location"], "end", mat)
            out.append(ToolMutant(
                str(path), str(m["mutatorName"]), start, end, str(m.get("replacement", "")),
                str(m["status"]), cut(source, start, end),
                tuple(names.get(str(t), str(t)) for t in m.get("killedBy") or ()),
                str(m.get("statusReason", ""))))
    return sorted(out, key=lambda t: t.key)
