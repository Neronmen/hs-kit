"""`hs-code refactor name-repair` on TypeScript: an imported name moved to the module that exports it.

    import { StatusBadge, labelFor } from "../components/StatusBadge";
        ->  import { StatusBadge } from "../components/StatusBadge";
            import { labelFor } from "../i18n/labels";

The scanned files are the pack's test files (`tests.role_of`) under each `--tests DIR` (default:
every one of the tree). A named import binding whose module the compiler resolves in the tree
but does not export (`exports_of`, re-exports followed) is looked up in the compiler's
navigate-to index: an exported module-level declaration of that exact name, outside the
scanned files (`declarations`). Exactly one home is written: a relative specifier inside the
importer's workspace package, the home package's name when that package's entry exports it
and the importer's package.json depends on it; any other home in another package is listed
`cross-package`. Two homes are `ambiguous`, none `absent`; `--pins FILE` (YAML
`{"<spec>.<name>" | "*.<name>": <home file>}`) is the owner's ruling. Nothing is written
unless the edits add no error key to any project (`languageservice.new_errors`).

Same payload and exits as the Python verb (`namerepair.report`).

WHAT IT CANNOT SEE
    * `vi.mock`/`jest.mock` factories, `require(...)` and `import()` of a name: only static
      named import bindings are read; a default or namespace import is never moved.
    * A comment inside an import statement that loses a name is dropped with the statement's
      rewrite; an import sharing its line with other code is left alone (listed `shared-line`).
    * A home bound only by a re-export is no home (the navigate-to index holds declarations).
"""
from __future__ import annotations

import argparse
import json
import posixpath
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import hs_family
import test_runners

from codegraph._core.lang.errors import AdapterRefused
from codegraph._core.lang.typescript import pkgjson, workspace
from codegraph._core.lang.typescript.node import languageservice
from codegraph._core.lang.typescript.tests import role_of

from . import namerepair, safe_write
from .errors import RefactorError

_CODE_SUFFIX = re.compile(r"\.(d\.ts|tsx?|mts|cts|jsx?|mjs|cjs)$")
_QUOTE = re.compile(r"""from\s*(['"])""")
_RUNTIME = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")


def _roots(repo: Path, given: List[str]) -> List[str]:
    missing = [g for g in given if not (repo / g).is_dir()]
    if missing:
        raise hs_family.UsageError("--tests %s: not a directory under %s" % (", ".join(missing), repo))
    return [posixpath.normpath(g) for g in given] or ["."]


def _under(rel: str, roots: List[str]) -> bool:
    return any(r == "." or rel == r or rel.startswith(r + "/") for r in roots)


def _spec_between(src: str, home: str) -> str:
    spec = posixpath.relpath(_CODE_SUFFIX.sub("", home), posixpath.dirname(src) or ".")
    return spec if spec.startswith(".") else "./" + spec


def _entry_leaves(p: Any) -> List[str]:
    node = p.exports.get(".") if isinstance(p.exports, dict) and "." in p.exports else p.exports
    out: List[str] = []

    def walk(n: Any) -> None:
        if isinstance(n, str):
            out.append(posixpath.normpath(posixpath.join(p.dir, n)))
        elif isinstance(n, dict):
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
    walk(node)
    out += [posixpath.normpath(posixpath.join(p.dir, x))
            for _f, x in pkgjson.entries(p, languageservice.pack().languageservice["entry_fields"])]
    return out


def _depends(repo: Path, importer: Any, home: str) -> bool:
    try:
        doc = json.loads((repo / pkgjson.manifest(importer.dir)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return any(isinstance(doc.get(f), dict) and home in doc[f] for f in _RUNTIME)


class _Homes:
    """Where a name lives, answered once per name over one service."""

    def __init__(self, s: languageservice.Session, repo: Path, ws: workspace.WorkspaceMap, scanned: "set[str]"):
        self.s, self.repo, self.ws, self.scanned = s, repo, ws, scanned
        self._exports: Dict[str, "set[str]"] = {}
        self._decls: Dict[str, List[str]] = {}
        self._entry: Dict[str, "set[str]"] = {}

    def exports(self, rel: str) -> "set[str]":
        if rel not in self._exports:
            self._exports[rel] = set(self.s.exports_of(rel))
        return self._exports[rel]

    def of(self, name: str) -> List[str]:
        if name not in self._decls:
            self._decls[name] = sorted({d["file"] for d in self.s.declarations(name)
                                        if d["exported"] and not d["container"] and d["file"] not in self.scanned})
        return self._decls[name]

    def entry_exports(self, p: Any) -> "set[str]":
        if p.dir not in self._entry:
            got = self.s.export_surface([{"key": ".", "leaves": _entry_leaves(p)}])[0]["file"]
            self._entry[p.dir] = self.exports(got) if got else set()
        return self._entry[p.dir]

    def spec(self, src: str, home: str, name: str) -> "Optional[str]":
        """The specifier `src` imports `name` by from `home`, or None (another package's
        module its entry does not export, or one `src`'s package does not depend on)."""
        a, b = self.ws.owner(src), self.ws.owner(home)
        if (a.dir if a else ".") == (b.dir if b else "."):
            return _spec_between(src, home)
        if a is None or b is None or not b.name or name not in self.entry_exports(b) \
                or not _depends(self.repo, a, b.name):
            return None
        return b.name


def render_import(imp: dict, names: List[dict], spec: str, q: str, semi: str) -> str:
    def one(n: dict) -> str:
        return ("type " if n["type_only"] else "") + n["name"] + (" as %s" % n["alias"] if n["alias"] else "")
    head = [imp["default"]] if imp.get("default") else []
    if imp.get("namespace"):
        head.append("* as %s" % imp["namespace"])
    if names:
        head.append("{ %s }" % ", ".join(one(n) for n in names))
    return "import %s%s from %s%s%s%s" % ("type " if imp["type_only"] else "", ", ".join(head), q, spec, q, semi)


def rewrite_imports(text: str, plans: List[Tuple[dict, List[dict], Dict[str, List[dict]]]]
                    ) -> Tuple[Optional[str], List[dict]]:
    """`text` with each `(import, kept names, {spec: moved names})` rewritten in place: the
    import keeps its kept names (dropped when nothing is left), one import per new spec right
    after it, quote and semicolon as written. An import sharing its lines with other code is
    left alone and returned."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(nl)
    edits, shared = import_edits(lines, nl, plans)
    if not edits:
        return None, shared
    for s, e, out in sorted(edits, reverse=True):
        lines[s:e] = out
    return nl.join(lines), shared


def import_edits(lines: List[str], nl: str, plans: List[Tuple[dict, List[dict], Dict[str, List[dict]]]]
                 ) -> Tuple[List[Tuple[int, int, List[str]]], List[dict]]:
    """`rewrite_imports`'s edits as `(first line index, end, new lines)`, and the imports
    left alone."""
    edits: List[Tuple[int, int, List[str]]] = []
    shared: List[dict] = []
    for imp, keep, moved in plans:
        if nl.join(lines[imp["line"] - 1:imp["end_line"]]).strip() != imp["text"].strip():
            shared.append(imp)
            continue
        m = _QUOTE.search(imp["text"])
        q = m.group(1) if m else '"'
        semi = ";" if imp["text"].rstrip().endswith(";") else ""
        out = [render_import(imp, keep, imp["spec"], q, semi)] if keep or imp.get("default") or imp.get("namespace") else []
        out += [render_import({"type_only": imp["type_only"]}, moved[spec], spec, q, semi) for spec in sorted(moved)]
        edits.append((imp["line"] - 1, imp["end_line"], out))
    return edits, shared


def _repair(text: str, rel: str, imports: List[dict], homes: _Homes, pins: Dict[str, str]
            ) -> Tuple[Optional[str], List[dict], List[dict]]:
    rewrites: List[dict] = []
    unresolved: List[dict] = []
    plans: List[Tuple[dict, List[dict], Dict[str, List[dict]]]] = []
    for imp in imports:
        land = imp["landing"]
        if not land or posixpath.isabs(land) or not imp["names"]:
            continue
        exported = homes.exports(land)
        keep: List[dict] = []
        moved: Dict[str, List[dict]] = {}
        for n in imp["names"]:
            if n["name"] in exported:
                keep.append(n)
                continue
            rec = {"file": rel, "line": imp["line"], "from": imp["spec"], "name": n["name"]}
            pin = pins.get("%s.%s" % (imp["spec"], n["name"])) or pins.get("*.%s" % n["name"])
            hs = [pin] if pin else homes.of(n["name"])
            spec = homes.spec(rel, hs[0], n["name"]) if len(hs) == 1 else None
            if spec is None:
                why = "cross-package" if len(hs) == 1 else "ambiguous" if hs else "absent"
                unresolved.append(dict(rec, candidates=hs, why=why))
                keep.append(n)
                continue
            moved.setdefault(spec, []).append(n)
            rewrites.append(dict(rec, to=spec))
        if moved:
            plans.append((imp, keep, moved))
    new, shared = rewrite_imports(text, plans)
    for imp in shared:
        left = [r for r in rewrites if r["line"] == imp["line"]]
        rewrites = [r for r in rewrites if r["line"] != imp["line"]]
        unresolved += [{"file": rel, "line": imp["line"], "from": imp["spec"], "name": r["name"],
                        "candidates": [], "why": "shared-line"} for r in left]
    return new, rewrites, unresolved


def run(args: argparse.Namespace) -> int:
    repo = Path(args.ctx.root).resolve()
    opts = args.opts
    apply = bool(getattr(opts, "apply", False))
    roots = _roots(repo, args.tests)
    try:
        pins = namerepair._pins(args.pins)
    except RefactorError as e:
        raise hs_family.UsageError(str(e)) from e
    pack = languageservice.pack()
    options = test_runners._repo_languages(repo).get(pack.id)
    options = options if isinstance(options, dict) else {}
    texts: Dict[str, str] = {}
    rewrites: List[dict] = []
    unresolved: List[dict] = []
    try:
        with languageservice.Session(repo) as s:
            scanned = sorted(f for f in s.held if pack.owns(f) and role_of(f, options) == "test" and _under(f, roots))
            homes = _Homes(s, repo, workspace.discover(repo), set(scanned))
            fenced = {b["path"]: b["why"] for b in safe_write.blocked(repo, scanned)}
            for rel in scanned:
                if rel in fenced:
                    unresolved.append({"file": rel, "line": 0, "from": "", "name": "", "candidates": [],
                                       "why": fenced[rel]})
                    continue
                try:
                    text = (repo / rel).read_bytes().decode("utf-8")
                except UnicodeDecodeError as e:
                    unresolved.append({"file": rel, "line": 0, "from": "", "name": "", "candidates": [],
                                       "why": "not UTF-8 (byte %d)" % e.start})
                    continue
                new, rw, un = _repair(text, rel, s.blocks(rel)["imports"], homes, pins)
                rewrites += rw
                unresolved += un
                if new is not None:
                    texts[rel] = new
            if texts:
                before = s.diagnostics()
                s.overlay(dict(texts))
                try:
                    added = languageservice.new_errors(before, s.diagnostics())
                finally:
                    s.reset()
                if added:
                    unresolved += [{"file": r["file"], "line": 0, "from": "", "name": "", "candidates": [],
                                    "why": "new-error", "detail": "TS%d %s" % (r["code"], r["message"])} for r in added]
                    texts = {}
    except AdapterRefused as e:
        raise hs_family.RefusedError("refactor name-repair: %s" % e) from None
    written = bool(texts) and apply and not any(u["why"] == "new-error" for u in unresolved)
    if written:
        safe_write.write_all(repo, texts)
    return namerepair.report(opts, apply, written, rewrites, unresolved)


NAME_REPAIR = run
