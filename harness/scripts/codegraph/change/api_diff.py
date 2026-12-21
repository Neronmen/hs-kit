"""`hs-code change api-diff` — API surface diff by NAME **and SIGNATURE**.

Ported from ob-tools' `devkit.analysis.apidiff` (pinned commit `60075cb`);
the engine is unchanged, `API_DIFF` is the hs-code adapter.

WHY SIGNATURES AND NOT JUST NAMES
    Comparing public names says "unchanged" when a parameter was added, dropped,
    or reordered — every caller of that function breaks and the tool reports
    green. This module reads the signature.

WHERE THE SIGNATURE COMES FROM (and why the snapshot cannot supply it)
    The kernel snapshot records `name`/`kind`/`lines`/`sha` — a normalized body
    hash, no signature. So a snapshot-only diff CANNOT see a signature change,
    and pretending otherwise would be a green light wired to nothing. Two modes:

      * `--old-src` / `--new-src` (two trees): full diff, names AND signatures.
      * snapshot-only: names-only diff, and the report says in words that
        signatures were NOT checked. Blind, never silently clean.

ONE SURFACE PER LANGUAGE
    The surface of a tree is the union of the surfaces of the packs it is measured in
    (`codemap.yaml` `languages:`, Python where none is declared) that serve the verb:
    Python's below, keyed by name; a pack naming its own reader under
    `verbs.change.api-diff` (TypeScript: `api_diff_ts`, keyed `<package><subpath>::<name>`).
    A name is judged by its language's `api_diff:` rules in the language book: whether a
    parameter's name binds (Python) or its type does (TypeScript). A snapshot of a language
    whose `snapshot_surface` is false is not compared -- listed in `blind`, and refused when
    nothing else is left.

WHAT IT CANNOT SEE
    * Keyword-only vs positional-only nuance beyond what `ast` records; `*args`
      and `**kwargs` are compared as written, not as they behave.
    * Decorators that rewrite a signature at runtime (`functools.wraps` chains,
      `@overload` sets collapse to the last definition).
    * Type annotations are compared only if they are plain names — a complex
      annotation is normalized to its unparsed text, so `list[int]` and
      `List[int]` read as different.
    * Anything re-exported from a third-party package: `__all__` names with no
      local definition are listed as public but have no signature to compare.
    * Runtime-created attributes (metaclasses, `__getattr__`) do not exist here.

USAGE
    hs-code change api-diff --old-src OLD_TREE --new-src NEW_TREE [--check-bump]
    hs-code change api-diff --old-snap A --new-snap B [--check-bump]

Exit codes
    0  ran; nothing breaking
    1  breaking change found while `--check-bump` asked to gate on it
    2  cannot check honestly (missing tree, unparseable file)
    3  a snapshot pair of a tree whose every language records no surface in a snapshot
"""
from __future__ import annotations

import argparse
import ast
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from codegraph._core.lang.base import API_DIFF_DEFAULT
from codegraph._core.lang.errors import AdapterRefused
from codegraph._core.query.engine import walk_symbols
from codegraph._core.snapshot.store import SnapshotMissing, load_dir
from codegraph._core.verdict import Verdict
from hs_family.cli import Command


class ApiDiffError(Exception):
    """Cannot check honestly — bad tree, unparseable file."""


# ── signature extraction ─────────────────────────────────────────────────────

def _annotation(node: "ast.AST | None") -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:                                   # noqa: BLE001
        return "?"


@dataclass(frozen=True)
class Param:
    """One parameter as the call sees it: `rest` takes the rest (`*args`, `**kw`, the bare
    `*` marker, a TypeScript `...rest`)."""

    name: str
    optional: bool = False
    rest: bool = False
    type: str = ""


@dataclass(frozen=True)
class Member:
    """One member of an interface or object type."""

    name: str
    optional: bool
    type: str


def _parts(fn: "ast.FunctionDef | ast.AsyncFunctionDef") -> "list[tuple[Param, str]]":
    """Each parameter of `fn` and its text in the signature, the `/` and `*` markers included."""
    a = fn.args
    parts: "list[tuple[Param, str]]" = []
    posonly = list(getattr(a, "posonlyargs", []) or [])
    positional = posonly + list(a.args)
    defaults: "list[ast.AST | None]" = [None] * (len(positional) - len(a.defaults)) \
        + list(a.defaults)
    for i, (arg, default) in enumerate(zip(positional, defaults)):
        piece = arg.arg if default is None else f"{arg.arg}={_annotation(default)}"
        parts.append((Param(arg.arg, default is not None, False, _annotation(arg.annotation)), piece))
        if posonly and i == len(posonly) - 1:
            parts.append((Param("/"), "/"))
    if a.vararg:
        parts.append((Param(f"*{a.vararg.arg}", rest=True), f"*{a.vararg.arg}"))
    elif a.kwonlyargs:
        parts.append((Param("*", rest=True), "*"))
    for arg, kw_default in zip(a.kwonlyargs, a.kw_defaults):
        piece = arg.arg if kw_default is None else f"{arg.arg}={_annotation(kw_default)}"
        parts.append((Param(arg.arg, kw_default is not None, False, _annotation(arg.annotation)), piece))
    if a.kwarg:
        parts.append((Param(f"**{a.kwarg.arg}", rest=True), f"**{a.kwarg.arg}"))
    return parts


def _signature(fn: "ast.FunctionDef | ast.AsyncFunctionDef") -> str:
    """`name(a, b=1, *args, c, **kw)` — the callable contract, as written."""
    ret = f" -> {_annotation(fn.returns)}" if fn.returns is not None else ""
    return f"{fn.name}({', '.join(text for _p, text in _parts(fn))}){ret}"


@dataclass(frozen=True)
class PublicSymbol:
    """One public name, its kind, and (when known) its signature -- as text, and as the
    parameters, return and members it is compared by."""

    name: str
    kind: str
    signature: "str | None" = None       # None = not known (snapshot-only mode)
    path: "str | None" = None
    params: "tuple[Param, ...] | None" = None
    ret: "str | None" = None
    members: "tuple[Member, ...] | None" = None
    language: str = "python"


@dataclass(frozen=True)
class Surface:
    """One language's surface of a tree, with what reading it noted and could not compare."""

    symbols: "dict[str, PublicSymbol]"
    notes: "tuple[str, ...]" = ()
    blind: "tuple[str, ...]" = ()


@dataclass
class ApiChange:
    """One difference between two surfaces."""

    name: str
    kind: str                            # added | removed | signature | body
    before: "str | None" = None
    after: "str | None" = None
    breaking: bool = False
    why: str = ""


def _is_public(name: str) -> bool:
    return not name.startswith("_") or name == "__init__"


def _all_names(tree: ast.Module) -> "list[str] | None":
    """The declared `__all__`, or None when the module does not declare one."""
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for tgt in node.targets:
            if isinstance(tgt, ast.Name) and tgt.id == "__all__":
                try:
                    value = ast.literal_eval(node.value)
                except (ValueError, SyntaxError):
                    return None
                if isinstance(value, (list, tuple)):
                    return [str(v) for v in value]
    return None


def api_surface_from_tree(root: Path) -> "dict[str, PublicSymbol]":
    """Public names + signatures by parsing the tree.

    `__all__` wins where a module declares it — that is the module's own
    statement of its public surface. Without `__all__`, names not starting with
    an underscore are public.
    """
    out: dict[str, PublicSymbol] = {}
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if any(part in {"__pycache__", ".venv", "build", "dist"} for part in rel.parts):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError) as e:
            raise ApiDiffError(f"{rel}: cannot parse ({e})") from e
        declared = _all_names(tree)
        for node in tree.body:
            names: "list[tuple[str, str, ast.FunctionDef | ast.AsyncFunctionDef | None]]"
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names = [(node.name, "func", node)]
            elif isinstance(node, ast.ClassDef):
                names = [(node.name, "class", None)]
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if _is_public(sub.name):
                            names.append((f"{node.name}.{sub.name}", "method", sub))
            else:
                continue
            for name, kind, fn in names:
                if declared is not None and name not in declared and "." not in name:
                    continue
                if not _is_public(name):
                    continue
                out[name] = PublicSymbol(name=name, kind=kind, signature=_signature(fn) if fn else None,
                                         path=rel.as_posix(),
                                         params=tuple(p for p, _t in _parts(fn)) if fn else None)
    return out


def _all_names_from_index(mod: dict) -> "list[str] | None":
    """`__all__` as the snapshot recorded it (a const symbol), else None.

    The snapshot does not carry a parsed `__all__`, but it does carry the
    assignment as a symbol — reading it back keeps the public/private line
    identical between snapshot mode and tree mode, so the two modes cannot
    disagree about which names are even in scope.
    """
    for sym in mod.get("symbols", ()):
        if sym.get("name") != "__all__":
            continue
        for unit_val in (sym.get("value"), sym.get("repr")):
            if isinstance(unit_val, str):
                try:
                    value = ast.literal_eval(unit_val)
                except (ValueError, SyntaxError):
                    return None
                if isinstance(value, (list, tuple)):
                    return [str(v) for v in value]
        return None
    return None


def api_surface_from_index(idx: dict, owns: "Callable[[str], bool] | None" = None) -> "dict[str, PublicSymbol]":
    """Names-only surface from a snapshot — signatures are NOT available.

    `__all__` is honoured where the snapshot recorded it, which keeps the
    public/private line the same as the tree mode. `owns(path)` keeps the modules of one
    language (a snapshot of a tree measured in several).
    """
    out: dict[str, PublicSymbol] = {}
    for _unit, mod, sym, _parent in walk_symbols(idx):
        if owns is not None and not owns(str(mod.get("path") or "")):
            continue
        declared = _all_names_from_index(mod)
        name = sym["name"]
        if declared is not None and name not in declared and "." not in name:
            continue
        if not _is_public(name):
            continue
        out[name] = PublicSymbol(name=name, kind=sym.get("kind", "?"),
                                 signature=None, path=mod.get("path"))
    return out


# ── comparison ───────────────────────────────────────────────────────────────

def _rules(language: str) -> "Mapping[str, bool]":
    """How `language`'s pack judges a signature (`api_diff:` in the language book)."""
    from codegraph._core.lang import registry
    pack = next((p for p in registry.packs() if p.id == language), None)
    return pack.api_diff if pack is not None else API_DIFF_DEFAULT


def _param_change(o: PublicSymbol, n: PublicSymbol, rules: "Mapping[str, bool]") -> str:
    pb, pa = o.params or (), n.params or ()
    rb = [p for p in pb if not (p.optional or p.rest)]
    ra = [p for p in pa if not (p.optional or p.rest)]
    if len(ra) > len(rb):
        return "new REQUIRED parameter — every existing call site breaks"
    if len(pa) < len(pb):
        return "parameter removed — callers passing it break"
    if rules["names_bind"] and [p.name for p in pa[:len(pb)]] != [p.name for p in pb]:
        return "parameter order changed — positional callers break"
    if rules["types_bind"] and any(x.type != y.type for x, y in zip(pb, pa)):
        return "parameter type changed — callers may not type-check (break)"
    if rules["types_bind"] and o.ret != n.ret:
        return "return type changed — callers may not type-check (break)"
    if len(pa) == len(pb):
        return "same parameters, none newly required — compatible"
    # old params are an unchanged PREFIX of the new list: anything added
    # sits after them, so every existing call still binds correctly.
    return "parameter(s) appended, all defaulted — compatible"


def _member_change(o: PublicSymbol, n: PublicSymbol) -> str:
    mb = {m.name: m for m in o.members or ()}
    ma = {m.name: m for m in n.members or ()}
    for name in sorted(mb):
        if name not in ma:
            return "member %s removed — users reading it break" % name
        if mb[name].optional and not ma[name].optional:
            return "member %s now required — users building the type break" % name
        if mb[name].type != ma[name].type:
            return "member %s type changed — users may not type-check (break)" % name
    added = [ma[x] for x in sorted(set(ma) - set(mb))]
    if any(not m.optional for m in added):
        return "new REQUIRED member — users building the type break"
    return "member(s) added, all optional — compatible"


def classify_change(name: str, o: "PublicSymbol | None", n: "PublicSymbol | None") -> ApiChange:
    """One name's change: added, removed, signature, or body-only -- the signature judged
    by the rules of the language the name belongs to (`api_diff:` in the language book).

    Body-only means the normalized body hash moved but the signature did not —
    an implementation change, which is compatible.
    """
    before, after = (o.kind if o else None), (n.kind if n else None)
    if o is None and n is not None:
        return ApiChange(name, "added", None, after, breaking=False,
                         why="new public name")
    if o is not None and n is None:
        return ApiChange(name, "removed", before, None, breaking=True,
                         why="public name gone — every importer breaks")
    assert o is not None and n is not None
    if o.signature is not None and n.signature is not None and o.signature != n.signature:
        rules = _rules(n.language)
        if o.params is not None or n.params is not None:
            why = _param_change(o, n, rules)
        elif o.members is not None or n.members is not None:
            why = _member_change(o, n)
        elif rules["types_bind"]:
            why = "type changed — users may not type-check (break)"
        else:
            why = "signature changed; no parameter to compare — compatible"
        return ApiChange(name, "signature", o.signature, n.signature,
                         breaking="break" in why, why=why)
    if before != after:
        return ApiChange(name, "body", before, after, breaking=False,
                         why="body changed; signature intact")
    return ApiChange(name, "same", before, after, breaking=False)


def compare_surfaces(old: "dict[str, PublicSymbol]",
                     new: "dict[str, PublicSymbol]") -> "list[ApiChange]":
    """Every difference, sorted by name; identical entries are dropped.

    When signatures are unavailable on EITHER side (snapshot-only mode), a name
    present in both is reported as `body` — the shas differ or they do not, and
    that is all this mode can honestly say.
    """
    changes: list[ApiChange] = []
    for name in sorted(set(old) | set(new)):
        o, n = old.get(name), new.get(name)
        if o is not None and n is not None and o.signature is None and n.signature is None:
            if o.kind != n.kind:
                changes.append(ApiChange(name, "body", o.kind, n.kind,
                                         breaking=False, why="kind changed"))
            continue
        c = classify_change(name, o, n)
        if c.kind != "same":
            changes.append(c)
    return changes


def suggested_bump(changes: "list[ApiChange]") -> "str | None":
    """major / minor / patch / None — what the semver bump should be."""
    if any(c.breaking for c in changes):
        return "major"
    if any(c.kind == "added" for c in changes):
        return "minor"
    if changes:
        return "patch"
    return None


# ── CLI ──────────────────────────────────────────────────────────────────────

def add_arguments(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--old-src", metavar="DIR", default=None,
                    help="old source tree (enables SIGNATURE comparison)")
    sp.add_argument("--new-src", metavar="DIR", default=None,
                    help="new source tree (enables SIGNATURE comparison)")
    sp.add_argument("--old-snap", metavar="DIR", default=None,
                    help="old snapshot dir (names only — no signatures)")
    sp.add_argument("--new-snap", metavar="DIR", default=None,
                    help="new snapshot dir (names only — no signatures)")
    sp.add_argument("--check-bump", action="store_true",
                    help="exit 1 when a breaking change is found (CI gate)")


_SNAPSHOT_BLIND = ("signatures NOT checked — snapshots carry no signature; "
                   "pass --old-src/--new-src for a full diff")


def run(args: argparse.Namespace, as_json: bool) -> Verdict:
    try:
        old, new, mode = _surfaces(args)
    except ApiDiffError as e:
        return Verdict.broken(f"api-diff: {e}")
    except (RefusedSurface, AdapterRefused) as e:
        return Verdict.refused(f"api-diff: {e}")
    if old is None or new is None:
        return Verdict.broken("api-diff: give either --old-src/--new-src (signatures) or "
                           "--old-snap/--new-snap (names only)")

    changes = compare_surfaces(old.symbols, new.symbols)
    breaking = [c for c in changes if c.breaking]
    payload: dict[str, Any] = {
        "mode": mode,
        "signatures_checked": mode == "src",
        "old_public": len(old.symbols), "new_public": len(new.symbols),
        "suggested_bump": suggested_bump(changes),
        "breaking": len(breaking),
        "changes": [{"name": c.name, "kind": c.kind, "before": c.before,
                     "after": c.after, "breaking": c.breaking, "why": c.why}
                    for c in changes],
    }
    blind = list(dict.fromkeys(old.blind + new.blind))
    if mode != "src":
        blind.insert(0, _SNAPSHOT_BLIND)
    if blind:
        payload["blind"] = "; ".join(blind)
    notes = list(dict.fromkeys(old.notes + new.notes))
    if notes:
        payload["notes"] = notes

    if as_json:
        print(json.dumps(payload, sort_keys=True, ensure_ascii=False))
    else:
        _print_report(payload, changes)
    if args.check_bump and breaking:
        return Verdict(1, payload)
    return Verdict(0, payload)


class RefusedSurface(Exception):
    """No language the tree is measured in can be compared this way."""


def _merge(parts: "list[Surface]") -> Surface:
    out: "dict[str, PublicSymbol]" = {}
    for part in parts:
        out.update(part.symbols)
    return Surface(out, tuple(x for p in parts for x in p.notes), tuple(x for p in parts for x in p.blind))


def _languages(args: argparse.Namespace) -> "list[tuple[str, Any]]":
    """(language, its surface reader -- None: this module's) for each enabled pack serving
    the verb; Python where the tree declares no language."""
    from codegraph._core.lang import dispatch, registry
    repo = Path(getattr(getattr(args, "ctx", None), "root", None) or ".")
    return [(lid, dispatch.implementation(lid, "change.api-diff", repo=repo))
            for lid in dispatch.serving_enabled(repo, "change.api-diff") or [registry.DEFAULT_ID]]


def _surfaces(args: argparse.Namespace) -> "tuple[Surface | None, Surface | None, str]":
    if args.old_src and args.new_src:
        langs = _languages(args)

        def tree_surface(tree: Path) -> Surface:
            return _merge([reader(tree) if reader is not None else Surface(api_surface_from_tree(tree))
                           for _lid, reader in langs])
        return tree_surface(Path(args.old_src)), tree_surface(Path(args.new_src)), "src"
    if args.old_snap and args.new_snap:
        from codegraph._core.lang import registry
        packs = {p.id: p for p in registry.packs()}
        lids = [lid for lid, _r in _languages(args)]
        kept = [lid for lid in lids if _rules(lid)["snapshot_surface"]]
        left = [lid for lid in lids if lid not in kept]
        why = ("%s surface not compared: a %s snapshot records no export flag or signature -- pass "
               "--old-src/--new-src" % (" and ".join(left), " or ".join(left))) if left else ""
        if not kept:
            raise RefusedSurface(why)
        owns = (lambda path: any(packs[lid].owns(path) for lid in kept)) if left else None

        def snap_surface(snap: Path) -> Surface:
            try:
                return Surface(api_surface_from_index(load_dir(snap), owns), (), (why,) if why else ())
            except SnapshotMissing as e:
                raise ApiDiffError(str(e)) from e
        return snap_surface(Path(args.old_snap)), snap_surface(Path(args.new_snap)), "snapshot"
    return None, None, ""


def _print_report(payload: dict, changes: "list[ApiChange]") -> None:
    print(f"api surface: {payload['old_public']} -> {payload['new_public']} public name(s)")
    if payload.get("blind"):
        print(f"  BLIND: {payload['blind']}")
    if not changes:
        print("  no API change")
        return
    for c in changes:
        mark = "BREAKING" if c.breaking else "ok"
        if c.kind == "signature":
            print(f"  [{mark}] {c.name}: {c.before}  ->  {c.after}   ({c.why})")
        elif c.kind == "added":
            print(f"  [{mark}] + {c.name}")
        elif c.kind == "removed":
            print(f"  [{mark}] - {c.name}   ({c.why})")
        else:
            print(f"  [{mark}] ~ {c.name}   ({c.why})")
    print(f"  suggested bump: {payload['suggested_bump']}")


def _api_diff(args: argparse.Namespace) -> int:
    """`api-diff (--old-src A --new-src B | --old-snap A --new-snap B)
    [--check-bump]` — the hs-code verb. Reads only; the project root is unused
    (both sides are named explicitly)."""
    return run(args, args.opts.json).exit


API_DIFF = Command(add_args=add_arguments, run=_api_diff)
