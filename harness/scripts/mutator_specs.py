"""Mutators as data on a language pack -- what `hs-code test mutation` mutates with.

The bin's `harness/data/hs-code-languages.yaml` carries `mutators:` on a pack row, a list:

    {id, kind: builtin, operators: [...],         the harness's own operators for the
     summary_schema?}                             language (`BUILTIN`), applied to a copy;
                                                  `summary_schema: 1` keeps the summary's
                                                  first keys (default 2: every key)
    {id, kind: tool, bin, argv, detect: {files},  a project's tool (Stryker), run from the
     report: {format, path}, timeout_s?}          nearest dir above the target holding one
                                                  of `detect.files`; it picks what to mutate
                                                  by its own config, so `argv` names no
                                                  `{targets}`; its report is read back

A repo sets fields under `languages.<id>.mutators` in its `codemap.yaml` (`{<mutator id>:
{<fields>}}`). Unlike runners (`test_runners.merge`, repo first) the bin rows keep their
order: a repo field over a bin row of the same id replaces that field IN PLACE, a repo-only
row is appended, and the default (no `--mutator`) stays the language's first bin row --
a `timeout_s` set on `stryker` must not make Stryker the default.

Stdlib + `yaml_io` only: the language registry checks rows through here without the
mutation engine.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Mapping, Optional, TypeGuard

BOOK = Path(__file__).resolve().parents[1] / "data" / "hs-code-languages.yaml"
KINDS = ("builtin", "tool")
#: the operators each language's builtin mutator implements (`codegraph.test.mutation`,
#: `codegraph.test.mutation_ts`); a row naming another is refused
BUILTIN: "dict[str, tuple[str, ...]]" = {
    "python": ("compare_swap", "arith_swap", "const_bump", "return_none"),
    "typescript": ("compare_swap", "logic_swap", "bool_flip", "not_drop", "arith_swap",
                   "return_none", "const_bump"),
}
REPORT_FORMATS = ("stryker-json",)
DEFAULT_TIMEOUT_S = 3600
_BUILTIN_KEYS = frozenset({"id", "kind", "operators", "summary_schema"})
SUMMARY_SCHEMAS = (1, 2)
_TOOL_KEYS = frozenset({"id", "kind", "bin", "argv", "detect", "report", "timeout_s"})
_DETECT_KEYS = frozenset({"files"})
_REPORT_KEYS = frozenset({"format", "path"})


class MutatorError(ValueError):
    """A mutator row that does not satisfy this module's contract."""


@dataclass(frozen=True)
class MutatorSpec:
    id: str
    kind: str
    operators: "tuple[str, ...]" = ()
    bin: str = ""
    argv: "tuple[str, ...]" = ()
    detect_files: "tuple[str, ...]" = ()
    report_format: str = ""
    report_path: str = ""
    timeout_s: int = DEFAULT_TIMEOUT_S
    #: 1: the summary keeps its first keys (no language, mutator, per-reason counts); 2: all
    summary_schema: int = 2


def _strs(v: Any) -> TypeGuard[List[str]]:
    return isinstance(v, list) and bool(v) and all(isinstance(x, str) and x for x in v)


def _sub(row: Mapping, key: str, keys: frozenset, at: str) -> dict:
    v = row.get(key)
    if not isinstance(v, dict):
        raise MutatorError("%s: `%s:` must be a mapping {%s}" % (at, key, ", ".join(sorted(keys))))
    unknown = sorted(set(v) - keys)
    if unknown:
        raise MutatorError("%s: `%s:` unknown key(s) %s; valid: %s"
                           % (at, key, ", ".join(unknown), ", ".join(sorted(keys))))
    return v


def parse_row(row: Any, at: str, language: str) -> MutatorSpec:
    if not isinstance(row, dict):
        raise MutatorError("%s must be a mapping" % at)
    mid, kind = row.get("id"), row.get("kind")
    if not isinstance(mid, str) or not mid:
        raise MutatorError("%s: `id:` must be a non-empty string" % at)
    if kind not in KINDS:
        raise MutatorError("%s: `kind:` must be one of %s, not %r" % (at, ", ".join(KINDS), kind))
    keys = _BUILTIN_KEYS if kind == "builtin" else _TOOL_KEYS
    unknown = sorted(set(row) - keys)
    if unknown:
        raise MutatorError("%s: unknown key(s) %s for a %s mutator; valid: %s"
                           % (at, ", ".join(unknown), kind, ", ".join(sorted(keys))))
    if kind == "builtin":
        known = BUILTIN.get(language, ())
        ops = row.get("operators")
        if not _strs(ops):
            raise MutatorError("%s: `operators:` must be a non-empty list of operator names" % at)
        bad = [o for o in ops if o not in known]
        if bad:
            raise MutatorError("%s: operator(s) %s not implemented for %s; known: %s"
                               % (at, ", ".join(bad), language, ", ".join(known) or "(none)"))
        schema = row.get("summary_schema", 2)
        if schema not in SUMMARY_SCHEMAS or isinstance(schema, bool):
            raise MutatorError("%s: `summary_schema:` must be one of %s" % (at, ", ".join(map(str, SUMMARY_SCHEMAS))))
        return MutatorSpec(mid, kind, operators=tuple(ops), summary_schema=schema)
    b, argv = row.get("bin"), row.get("argv")
    if not isinstance(b, str) or not b or "/" in b:
        raise MutatorError("%s: `bin:` must be the tool's name under node_modules/.bin" % at)
    if not isinstance(argv, list) or not all(isinstance(a, str) and a for a in argv):
        raise MutatorError("%s: `argv:` must be a list of strings" % at)
    if any("{targets}" in a for a in argv):
        raise MutatorError("%s: `argv:` holds `{targets}`: a tool mutates what its own config "
                           "names, the harness passes it no targets" % at)
    detect = _sub(row, "detect", _DETECT_KEYS, at)
    if not _strs(detect.get("files")):
        raise MutatorError("%s: `detect.files:` must be a non-empty list of config file names" % at)
    report = _sub(row, "report", _REPORT_KEYS, at)
    if report.get("format") not in REPORT_FORMATS:
        raise MutatorError("%s: `report.format:` must be one of %s" % (at, ", ".join(REPORT_FORMATS)))
    path = report.get("path")
    if not isinstance(path, str) or not path or path.startswith("/") or ".." in path.split("/"):
        raise MutatorError("%s: `report.path:` must be a path relative to the tool's directory" % at)
    secs = row.get("timeout_s", DEFAULT_TIMEOUT_S)
    if not isinstance(secs, int) or isinstance(secs, bool) or secs < 1:
        raise MutatorError("%s: `timeout_s:` must be a whole number of seconds, 1 or more" % at)
    return MutatorSpec(mid, kind, bin=b, argv=tuple(argv), detect_files=tuple(detect["files"]),
                       report_format=report["format"], report_path=path, timeout_s=secs)


def parse_rows(raw: Any, at: str, language: str) -> "tuple[MutatorSpec, ...]":
    """A pack row's `mutators:` (None: none)."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise MutatorError("%s: `mutators:` must be a list of mutator rows" % at)
    specs = tuple(parse_row(r, "%s mutators[%d]" % (at, i), language) for i, r in enumerate(raw, 1))
    ids = [s.id for s in specs]
    if len(set(ids)) != len(ids):
        raise MutatorError("%s: `mutators:` declares a mutator id twice" % at)
    return specs


def _yaml(path: Path) -> Any:
    import yaml_io
    return yaml_io.safe_load(path.read_text(encoding="utf-8"))


def _bin_rows(language: str) -> "list[dict]":
    for row in (_yaml(BOOK) or {}).get("languages") or []:
        if isinstance(row, dict) and row.get("id") == language:
            return [r for r in row.get("mutators") or [] if isinstance(r, dict)]
    return []


def merge(language: str, block: Any) -> "tuple[MutatorSpec, ...]":
    """`language`'s mutators with a repo's `languages.<language>.mutators` block (None: the
    bin's alone): bin rows in their order, a repo field replacing that field in place, then
    the repo-only rows; every merged row checked (`MutatorError`)."""
    repo: "dict[str, dict]" = {}
    if block is not None:
        if not isinstance(block, dict):
            raise MutatorError("codemap.yaml languages.%s.mutators: must be a mapping "
                               "{<mutator id>: {<fields>}}" % language)
        for mid, fields in block.items():
            if not isinstance(fields, dict) or "id" in fields:
                raise MutatorError("codemap.yaml languages.%s.mutators.%s: must be a mapping of "
                                   "fields (the key is the id)" % (language, mid))
            repo[str(mid)] = dict(fields)
    bin_rows = _bin_rows(language)
    ids = {r.get("id") for r in bin_rows}
    rows = [dict(r, **repo.get(str(r.get("id")), {})) for r in bin_rows]
    rows += [dict(fields, id=mid) for mid, fields in repo.items() if mid not in ids]
    at = "languages.%s" % language
    specs = tuple(parse_row(r, "%s mutators.%s" % (at, r.get("id")), language) for r in rows)
    return specs


def legacy_summary(language: str, mutator_id: str) -> bool:
    """The bin's row `mutator_id` of `language` keeps the first summary keys
    (`summary_schema: 1`): a repo cannot change the shape a reader of the bin relies on."""
    return any(r.get("id") == mutator_id and r.get("summary_schema") == 1 for r in _bin_rows(language))


def load(root: Optional[Path], language: str) -> "tuple[MutatorSpec, ...]":
    """`language`'s mutators for the repo at `root` (None: the bin's alone)."""
    import test_runners
    block = (test_runners._repo_languages(root).get(language) or {}).get("mutators")
    return merge(language, block)


def pick(root: Optional[Path], language: str, mutator_id: Optional[str] = None) -> MutatorSpec:
    """The mutator `mutator_id` names, or the default: the first bin row (`MutatorError`
    when `language` has none, or no row has that id)."""
    specs = load(root, language)
    if not specs:
        raise MutatorError("%s declares no mutator (`mutators:` in the language book)" % language)
    if mutator_id is None:
        return specs[0]
    for s in specs:
        if s.id == mutator_id:
            return s
    raise MutatorError("%s has no mutator %r; declared: %s"
                       % (language, mutator_id, ", ".join(s.id for s in specs)))
