"""The door of a JavaScript workspace package, for `graph rules` kinds `pkg_door` and `landfall`.

A package is a directory the workspace selects (`workspace.discover`); the root's own
`package.json` is the workspace, not a package, unless it is the only one. Its DOOR is the
file its `package.json` makes public first: the first leaf of `exports["."]`, else the first
leaf of the first `exports` subpath, else its first entry field (the pack's
`languageservice.entry_fields`, in its order: `main`, `module`, ...), a declaration file
(`types`) only after every code file.

    door-doc            the door file opens with a comment saying what the package is for
    door-all            the package declares `exports` -- without it every file is public
    module-unimported   a module under the door's directory that no file imports (the
                        snapshot's edges, a type-only import included) and no `exports`
                        entry names; a module waiting for a user is declared in the
                        baseline with its reason (`{path: reason}`, two-way: a line whose
                        module gained a user or left the tree is `baseline-stale`)

A test or story file (the pack's convention), a `.d.ts` declaration file and a file whose
name starts with `_` are no public module. `landfall`'s `orphan` is `module-unimported` of
the package its `dist:` names (the package name or its directory).

WHAT IT CANNOT SEE
    * An import no resolver placed (`imports_unresolved`), and a dynamic `import()` of a
      computed specifier: such a module reads as unimported.
    * A port ledger: the port verbs refuse TypeScript, so no landed line covers a module.
    * Whether the door's comment says anything true.
"""
from __future__ import annotations

import posixpath
import re
from pathlib import Path
from typing import Any

from ...rules.base import RuleContext, RuleResult, RulesError, Violation
from ...rules.kinds.pkg_door import load_baseline
from . import tests as ts_tests
from .pkgjson import Pkg, entries as entries_of
from .rule_kinds import _options, parse
from .workspace import discover

_DECL = re.compile(r"\.d\.[cm]?ts$")


def _leaves(v: Any) -> "list[str]":
    if isinstance(v, str):
        return [v]
    if isinstance(v, list):
        return [x for e in v for x in _leaves(e)]
    if isinstance(v, dict):
        return [x for e in v.values() for x in _leaves(e)]
    return []


def entries(pkg: Pkg) -> "list[str]":
    """Repo-relative files the package's `exports` (else its entry fields, the pack's
    `languageservice.entry_fields`: `types`, `main`, `module`, ...) names, door first."""
    from .node import languageservice
    ex = pkg.exports
    keyed = isinstance(ex, dict) and any(str(k).startswith(".") for k in ex)
    ordered: "list[Any]" = []
    if keyed:
        ordered = ([ex["."]] if "." in ex else []) + [v for k, v in ex.items() if k != "."]
    elif ex is not None:
        ordered = [ex]
    fields = [v for _f, v in entries_of(pkg, languageservice.pack().languageservice["entry_fields"])]
    # a declaration file is a door only where no code file is one
    ordered += sorted(fields, key=lambda v: bool(_DECL.search(v)))
    out = []
    for leaf in (x for v in ordered for x in _leaves(v)):
        rel = posixpath.normpath(posixpath.join(pkg.dir, leaf))
        if not rel.startswith("..") and "*" not in rel and rel not in out:
            out.append(rel)
    return out


def packages(repo: Path) -> "list[Pkg]":
    ws = discover(repo)
    pkgs = list(ws.packages)
    return [p for p in pkgs if p.dir != ws.root] if len(pkgs) > 1 else pkgs


def _imported(idx: "dict | None") -> "set[str]":
    out: "set[str]" = set()
    recs = [m for ms in ((idx or {}).get("units") or {}).values() for m in ms] + list((idx or {}).get("test_modules") or ())
    for m in recs:
        for key in ("imports_module_level", "imports_function_local", "imports_type_only"):
            for t in m.get(key) or ():
                out.add(str(t).split("::", 1)[0])
    return out


def _opens_with_comment(path: Path) -> bool:
    root = parse(path)
    first = root.children[0] if root is not None and root.children else None
    return first is not None and first.type == "comment"


def _candidates(ctx: RuleContext, pkg: Pkg, door: "str | None") -> "list[str]":
    base = posixpath.dirname(door) if door else pkg.dir
    opts = _options(ctx)
    out = []
    for ms in ((ctx.idx or {}).get("units") or {}).values():
        for m in ms:
            rel = str(m.get("path") or "")
            if not rel or not (rel.startswith(base + "/") or base == "."):
                continue
            name = posixpath.basename(rel)
            if name.startswith("_") or name.endswith((".d.ts", ".d.mts", ".d.cts")) \
                    or ts_tests.role_of(rel, opts) is not None:
                continue
            out.append(rel)
    return sorted(out)


def check_pkg(ctx: RuleContext, pkg: Pkg, covered: "set[str]",
              baseline: "dict[str, str]") -> "tuple[list[tuple[str, str, dict]], set[str]]":
    """((cause, label, detail) per missing declaration, the candidate modules)."""
    name = pkg.name or pkg.dir
    out: "list[tuple[str, str, dict]]" = []
    names = entries(pkg)
    door = next((e for e in names if (ctx.repo / e).is_file()), None)
    if door is None:
        out.append(("no-door", f"{name}: its package.json names no entry file in the tree "
                               f"(`exports`, or an entry field: `main`, `module`, ...) -- nobody can say what its API is",
                    {"package": name}))
    elif not _opens_with_comment(ctx.repo / door):
        out.append(("door-doc", f"{name}: `{door}` does not open with a comment -- a door that does "
                                f"not state why the package exists", {"package": name, "door": door}))
    if pkg.exports is None:
        out.append(("door-all", f"{name}: package.json declares no `exports` -- its API is 'whatever "
                                f"happens to be there'", {"package": name}))
    cands = _candidates(ctx, pkg, door)
    for rel in cands:
        if rel in covered or rel in names or rel in baseline:
            continue
        out.append(("module-unimported",
                    f"{name}: `{rel}` is a PUBLIC module nothing imports and no `exports` entry names. "
                    f"If it is API for a user that has not landed yet, declare it in the pkg-door "
                    f"baseline with that user; otherwise remove it",
                    {"package": name, "module": rel}))
    return out, set(cands)


def _baseline(check: Any, ctx: RuleContext) -> "dict[str, str]":
    p = check._in_repo(ctx.repo, check.baseline_path)
    return load_baseline(p) if p else {}


def _ledger_note(check: Any) -> "list[str]":
    return (["ledger ancestry not read for typescript: the port verbs refuse it, so no landed line "
             "covers a module"] if check.ledger is not None else [])


def pkg_door(check: Any, params: "dict[str, Any]", ctx: RuleContext) -> RuleResult:
    pkgs = packages(ctx.repo)
    if not pkgs:
        return RuleResult(check.rule_id, "error", (), (
            "no workspace package (no package.json) -- the three door laws have NO SUBJECT here",))
    covered = _imported(ctx.idx)
    baseline = _baseline(check, ctx)
    v: "list[Violation]" = []
    present: "set[str]" = set()
    for pkg in pkgs:
        found, cands = check_pkg(ctx, pkg, covered, baseline)
        present |= cands
        v += [Violation(check.rule_id, c, lab, d) for c, lab, d in found]
    for m in sorted(x for x in baseline if x in covered or x not in present):
        why = "it now has a real user" if m in covered else "the module is no longer in the tree"
        v.append(Violation(check.rule_id, "baseline-stale",
                           f"pkg-door baseline holds `{m}` but {why} — delete the line in the SAME commit",
                           {"module": m, "why": why}))
    return RuleResult(check.rule_id, "error", tuple(v), tuple(_ledger_note(check)))


def landfall(check: Any, params: "dict[str, Any]", ctx: RuleContext) -> RuleResult:
    pkgs = packages(ctx.repo)
    target = next((p for p in pkgs if check.dist in (p.name, p.dir, posixpath.basename(p.dir))), None)
    if target is None:
        raise RulesError(f"rule {check.rule_id!r}: no workspace package named {check.dist!r} — known: "
                         f"{', '.join(sorted(p.name or p.dir for p in pkgs)) or '(none)'}")
    found, _c = check_pkg(ctx, target, _imported(ctx.idx), _baseline(check, ctx))
    v = [Violation(check.rule_id, "orphan", lab, d) for c, lab, d in found if c == "module-unimported"]
    return RuleResult(check.rule_id, "error", tuple(v), tuple(_ledger_note(check)))


ENTRIES = {"pkg_door": pkg_door, "landfall": landfall}
