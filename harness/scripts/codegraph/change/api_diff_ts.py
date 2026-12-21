"""The TypeScript half of `hs-code change api-diff`: the export surface of a tree's packages.

Each workspace package of the tree (`workspace.discover`) is public through its entries: every
subpath of `exports` (its leaves in file order -- the first the tree holds, or whose output a
project builds, as an unbuilt `dist/` leaf), else its entry fields (`types`, `main`, `module`,
... -- the pack's `languageservice.entry_fields`); a package naming none
exposes every module it holds (noted) -- but a workspace root naming none is the monorepo's
container, not a package anyone imports (noted, skipped). A tree with no `package.json` is one unnamed package.
Each entry's exports are read by the pinned LanguageService (`export_surface`) with
STRUCTURED signatures, keyed `<package><subpath>::<name>`: a function's parameters
`{name, optional, rest, type}` and return, an interface's members `{name, optional, type}`,
a constant's or alias's type, a class's public methods as `Class.method`, an overload set
one key per signature (`name#k` past the first).

A tree outside a git checkout (an unpacked copy) is walked: every file of the pack's globs
but `build/` and `dist/` and the walk's skipped directories -- noted in `notes`.

WHAT IT CANNOT SEE
    * An inferred type that does not resolve (nothing installed: `react/jsx-runtime` -> `any`)
      is compared as written; narrowing or widening a type is a change of text (breaking).
    * `typesVersions`, an object `browser` (a replacement map), a wildcard `exports` subpath (listed in `blind`), `declare
      global` and module augmentation.
    * A package with no entry exposes every module: more surface than is public, never less.
    * A walked tree has no ignore rules: generated files beside the sources read as sources.
"""
from __future__ import annotations

import posixpath
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

from codegraph._core.lang.typescript import pkgjson, workspace
from codegraph._core.lang.typescript.node import languageservice
from codegraph.change.api_diff import Member, Param, PublicSymbol, Surface

LANGUAGE = "typescript"


def _leaves(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for v in node.values():
            yield from _leaves(v)
    elif isinstance(node, list):
        for v in node:
            yield from _leaves(v)


def _subpaths(exports: Any) -> List[Tuple[str, List[str]]]:
    if isinstance(exports, dict) and any(str(k).startswith(".") for k in exports):
        return [(str(k), list(_leaves(v))) for k, v in exports.items() if str(k).startswith(".")]
    return [(".", list(_leaves(exports)))] if exports is not None else []


def _entries(ws: workspace.WorkspaceMap, files: List[str], owns: Any,
             notes: List[str], blind: List[str]) -> List[Dict[str, Any]]:
    pkgs = list(ws.packages)
    if not pkgs:
        notes.append("no package.json: every module is read as public")
        pkgs = [None]
    dirs = [p.dir for p in pkgs if p is not None and p.dir != "."]
    fields = list(languageservice.pack().languageservice["entry_fields"])
    out = []
    for p in pkgs:
        name, d = (p.name or p.dir, p.dir) if p is not None else ("", ".")
        doors = _subpaths(p.exports) if p is not None else []
        named = [v for _f, v in pkgjson.entries(p, fields)] if p is not None else []
        if not doors and named:
            doors = [(".", named)]
        if not doors and p is not None and p.dir == ws.root and len(pkgs) > 1:
            notes.append("%s is the workspace root and declares no entry: not a package surface" % name)
            continue
        if doors:
            for sub, leaves in doors:
                key = name + (sub[1:] if sub != "." else "")
                if "*" in sub:
                    blind.append("%s: a wildcard subpath is not compared" % key)
                    continue
                out.append({"key": key, "leaves": [posixpath.normpath(posixpath.join(d, x)) for x in leaves]})
            continue
        pre = "" if d == "." else d + "/"
        mods = [f for f in files if owns(f) and f.startswith(pre) and not f.endswith(".d.ts")
                and not any(x != d and f.startswith(x + "/") for x in dirs)]
        if mods and p is not None:
            notes.append("%s declares no exports nor entry field: every module is read as public" % name)
        for f in mods:
            stem = f[len(pre):].rsplit(".", 1)[0]
            out.append({"key": "%s/%s" % (name, stem) if name else stem, "leaves": [f]})
    return out


def _signature(row: Dict[str, Any]) -> str:
    if row.get("params") is not None:
        args = ", ".join("%s%s%s: %s" % ("..." if p["rest"] else "", p["name"], "?" if p["optional"] else "", p["type"])
                         for p in row["params"])
        return "%s(%s): %s" % (row["name"].split("#")[0], args, row["ret"])
    if row.get("members"):
        return "{ %s }" % "; ".join("%s%s: %s" % (m["name"], "?" if m["optional"] else "", m["type"])
                                    for m in row["members"])
    return row.get("type") or row["kind"]


def surface(tree: Path) -> Surface:
    """The export surface of `tree`'s packages."""
    tree = Path(tree)
    notes: List[str] = []
    blind: List[str] = []
    out: Dict[str, PublicSymbol] = {}
    pack = languageservice.pack()
    with languageservice.Session(tree, walk_outside_git=True) as s:
        if s.walked:
            notes.append("%s is not a git checkout: walked" % tree)
        entries = _entries(workspace.discover(tree), s.files, pack.owns, notes, blind)
        for e in s.export_surface(entries):
            if e["file"] is None:
                if e.get("script"):
                    blind.append("%s: its entry is a script, no module: it exports nothing an import reads (%s)"
                                 % (e["key"], e["script"]))
                else:
                    blind.append("%s: no entry file the tree holds or builds (%s)" % (e["key"], ", ".join(
                        next(x["leaves"] for x in entries if x["key"] == e["key"]))))
                continue
            for row in e["symbols"]:
                key = "%s::%s" % (e["key"], row["name"])
                params = tuple(Param(p["name"], p["optional"], p["rest"], p["type"]) for p in row["params"]) \
                    if row.get("params") is not None else None
                members = tuple(Member(m["name"], m["optional"], m["type"]) for m in row["members"]) \
                    if row.get("members") is not None else None
                out[key] = PublicSymbol(name=key, kind=row["kind"], signature=_signature(row), path=row["decl_file"],
                                        params=params, ret=row.get("ret"), members=members, language=LANGUAGE)
    return Surface(out, tuple(notes), tuple(blind))


SURFACE = surface
