"""`hs-code refactor clone-dedupe` on TypeScript: an identical top-level copy replaced by the home's.

The groups come from the snapshot taken now (`check.tree.measure`): a top-level `func`,
`class` or `const` symbol of a TypeScript file that is no test or story (`tests.role_of`),
its home the workspace package owning the file (`WorkspaceMap.owner`, the workspace root
excluded) else the file itself. A name held by two homes or more with ONE body hash (the
snapshot's normalized `sha`) is identical; any other group is not read. The home is
`--homes` (JSON `{name: home}`) else the one home every other already reaches through the
measured imports.

Each copy outside the home is edited, or listed with why:
    * `not-exported`: a package home whose entry (`package.json` `exports["."]`, else
      `types`/`main`) does not export the name;
    * `no-edge-or-cycle` between packages (the target does not reach the home, or the home
      reaches back), `cycle` for a module home the target is reached by;
    * `needs-dep`: the target's package.json does not declare the home package, unless
      `--add-deps` declares it (`workspace_protocol` of the workspace's manager; a manager
      with none: `no-protocol`);
    * `shared-statement` (the copy's statement binds other names too), `module-state: [..]`
      (a name the copy reads is bound differently beside the home's), `new-error` (the edits
      add a compiler error; nothing is written).
An edit deletes the copy with its leading comments and, after the file's imports, re-exports
the name from the home when the copy was exported and imports it when the file still reads it.

Same payload and exits as the Python verb; under `--apply`, an import of a deleted copy no
other block reads is listed in `unused_imports`.

WHAT IT CANNOT SEE
    * Types: the hash normalizes syntax, so two copies typed against different declarations
      of one name match (`module-state` compares how each name is bound, not its type).
    * `drifted`: a near copy is not measured on TypeScript.
    * A home reached only through `tsconfig` `paths` with no package.json dependency is
      `needs-dep`: the declared edge is what an install resolves.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import test_runners

from codegraph._core.lang.errors import AdapterRefused
from codegraph._core.lang.typescript import pkgjson, workspace
from codegraph._core.lang.typescript.node import languageservice
from codegraph._core.lang.typescript.tests import role_of

from .clone_dedupe import _reach
from . import safe_write
from .clones import COMMON
from .errors import RefactorError
from .namerepair_ts import _entry_leaves, _spec_between

_KINDS = ("func", "class", "const")
_RUNTIME = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")


def _groups(tree: Any, pack: Any, options: Dict[str, Any], home_of: Any) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = {}
    for m in sorted(tree.records(), key=lambda r: r.get("path") or ""):
        rel = m.get("path")
        if m.get("lang") != pack.id or not rel or role_of(rel, options) is not None:
            continue
        for s in m.get("symbols") or ():
            if s.get("kind") in _KINDS and "." not in s["name"] and s["name"] not in COMMON:
                out.setdefault(s["name"], []).append({"rel": rel, "home": home_of(rel), "sha": s.get("sha")})
    return out


def _binding(blocks: Dict[str, Any], name: str, text: List[str]) -> Optional[Tuple[str, ...]]:
    for imp in blocks["imports"]:
        for n in imp["names"]:
            if (n["alias"] or n["name"]) == name:
                return ("import", imp["landing"] or imp["spec"], n["name"])
        if name in (imp["default"], imp["namespace"]):
            return ("import", imp["landing"] or imp["spec"], "default" if name == imp["default"] else "*")
    for b in blocks["blocks"]:
        if name in b["names"]:
            return ("decl", "\n".join(text[b["start_line"] - 1:b["end_line"]]))
    return None


def _declares(repo: Path, d: str, name: str) -> bool:
    try:
        doc = json.loads((repo / pkgjson.manifest(d)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return any(isinstance(doc.get(f), dict) and name in doc[f] for f in _RUNTIME)


def add_dependency(text: str, name: str, spec: str) -> Optional[str]:
    """`text` (a package.json) with `"name": "spec"` last in `dependencies`, the file's own
    indentation and key order kept; None when it cannot be spliced honestly."""
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    if not isinstance(doc, dict) or name in (doc.get("dependencies") or {}):
        return None
    nl = "\r\n" if "\r\n" in text else "\n"
    m = re.search(r'^([ \t]*)"dependencies"\s*:\s*\{', text, re.M)
    if m is None:
        close = text.rstrip().rfind("}")
        ind = re.search(r'^([ \t]+)"', text, re.M)
        pad = ind.group(1) if ind else "  "
        head = text[:close].rstrip()
        return head + ("" if head.endswith("{") else ",") + nl + '%s"dependencies": {%s%s%s"%s": "%s"%s%s}%s' % (
            pad, nl, pad, pad, name, spec, nl, pad, nl) + text[close:]
    depth, i = 0, m.end() - 1
    for i in range(m.end() - 1, len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            break
    body = text[m.end():i]
    pad = m.group(1)
    inner = re.search(r'^([ \t]+)"', body, re.M)
    step = inner.group(1) if inner else pad + (pad[:1] * 2 if pad else "  ")
    entry = '%s"%s": "%s"' % (step, name, spec)
    if not body.strip():
        return text[:m.end()] + nl + entry + nl + pad + text[i:]
    last = body.rstrip()
    return text[:m.end()] + last + "," + nl + entry + body[len(last):] + text[i:]


class _Plan:
    def __init__(self, repo: Path, s: languageservice.Session, args: argparse.Namespace):
        self.repo, self.s, self.args = repo, s, args
        self.pack = languageservice.pack()
        options = test_runners._repo_languages(repo).get(self.pack.id)
        self.options = options if isinstance(options, dict) else {}
        self.ws = workspace.discover(repo)
        self._blocks: Dict[str, Dict[str, Any]] = {}
        self._entry: Dict[str, Set[str]] = {}

    def owner(self, rel: str) -> Any:
        p = self.ws.owner(rel)
        return p if p is not None and p.name and p.dir != self.ws.root else None

    def home_of(self, rel: str) -> str:
        p = self.owner(rel)
        return p.name if p is not None else rel

    def blocks(self, rel: str) -> Dict[str, Any]:
        if rel not in self._blocks:
            self._blocks[rel] = self.s.blocks(rel)
        return self._blocks[rel]

    def entry_exports(self, home: str) -> Set[str]:
        if home not in self._entry:
            p = self.ws.by_name()[home]
            got = self.s.export_surface([{"key": ".", "leaves": _entry_leaves(p)}])[0]["file"]
            self._entry[home] = set(self.s.exports_of(got)) if got else set()
        return self._entry[home]

    def text(self, rel: str) -> List[str]:
        return self.read(rel).splitlines()

    def read(self, rel: str) -> str:
        try:
            return (self.repo / rel).read_bytes().decode("utf-8")
        except UnicodeDecodeError as e:
            raise _Unreadable("not UTF-8 (byte %d)" % e.start) from None


class _Unreadable(Exception):
    """A file the plan reads is not UTF-8: the copy is listed, never rewritten."""


def _graph(tree: Any, home_of: Any) -> Dict[str, Set[str]]:
    from codegraph.check.tree import module_graph
    home = {m["module"]: home_of(m["path"]) for m in tree.records() if m.get("path")}
    out: Dict[str, Set[str]] = {h: set() for h in home.values()}
    for mod, targets in module_graph(tree.records()).items():
        for t in targets:
            if home.get(t) and home[t] != home.get(mod):
                out[home[mod]].add(home[t])
    return out


def plan(pl: _Plan, tree: Any, ruling: Dict[str, str], only: Optional[Set[str]],
         ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    graph = _graph(tree, pl.home_of)
    packages = set(pl.ws.by_name())
    edits: List[Dict[str, Any]] = []
    listed: List[Dict[str, Any]] = []
    for name, bodies in sorted(_groups(tree, pl.pack, pl.options, pl.home_of).items()):
        homes = sorted({b["home"] for b in bodies})
        if len(homes) < 2 or len({b["sha"] for b in bodies}) != 1 or (only and name not in only):
            continue
        if name.startswith("_") and not pl.args.allow_private:
            listed.append({"name": name, "why": "private-name (pass --allow-private)"})
            continue
        home = ruling.get(name)
        if home is None:
            cand = [h for h in homes if all(o == h or h in _reach(graph, o) for o in homes)]
            home = cand[0] if len(cand) == 1 else None
        if home is None or home not in homes:
            listed.append({"name": name, "why": "undecided", "homes": homes})
            continue
        sites = [b for b in bodies if b["home"] == home]
        if len(sites) != 1:
            listed.append({"name": name, "why": "same-home", "homes": [home]})
            continue
        home_rel = sites[0]["rel"]
        for b in bodies:
            target = b["home"]
            if target == home:
                continue
            row = {"name": name, "target": target, "home": home}
            direct = True
            if home in packages:
                if name not in pl.entry_exports(home):
                    listed.append(dict(row, why="not-exported"))
                    continue
                if target in packages and (home not in _reach(graph, target) or target in _reach(graph, home)):
                    listed.append(dict(row, why="no-edge-or-cycle"))
                    continue
                if target in packages:
                    direct = _declares(pl.repo, pl.ws.by_name()[target].dir, home)
                    if not direct and not pl.args.add_deps:
                        listed.append(dict(row, why="needs-dep"))
                        continue
                    if not direct and not pl.pack.workspace_protocol.get(pl.ws.manager):
                        listed.append(dict(row, why="no-protocol (%s)" % pl.ws.manager))
                        continue
                spec = home
            elif target in _reach(graph, home):
                listed.append(dict(row, why="cycle"))
                continue
            else:
                spec = _spec_between(b["rel"], home_rel)
            fenced = safe_write.blocked(pl.repo, [b["rel"]])
            try:
                why = fenced[0]["why"] if fenced else _state(pl, b["rel"], home_rel, name)
            except _Unreadable as e:
                why = str(e)
            if why:
                listed.append(dict(row, why=why))
                continue
            edits.append({"name": name, "file": b["rel"], "home": home, "home_mod": spec,
                          "target": target, "direct": direct})
    return edits, listed


def _state(pl: _Plan, rel: str, home_rel: str, name: str) -> Optional[str]:
    mine = [b for b in pl.blocks(rel)["blocks"] if name in b["names"]]
    if len(mine) != 1:
        return "duplicate-in-file" if mine else "not-found"
    if mine[0]["names"] != [name]:
        return "shared-statement"
    t, h = pl.text(rel), pl.text(home_rel)
    diff = sorted(r for r in mine[0]["reads"]
                  if _binding(pl.blocks(rel), r, t) != _binding(pl.blocks(home_rel), r, h))
    return "module-state: %s" % diff if diff else None


def _rewrite(pl: _Plan, rel: str, names: List[Tuple[str, str]]) -> str:
    """`rel` with each `(name, spec)` copy deleted and bound from its home instead."""
    text = pl.read(rel)
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(nl)
    got = pl.blocks(rel)
    gone = {n for n, _ in names}
    edits: List[Tuple[int, int, List[str]]] = []
    still = {r for b in got["blocks"] if not (set(b["names"]) & gone) for r in b["reads"]}
    q = '"' if '"' in "".join(i["text"] for i in got["imports"]) or not got["imports"] else "'"
    add: List[str] = []
    for name, spec in sorted(names, key=lambda x: (x[1], x[0])):
        b = next(b for b in got["blocks"] if b["names"] == [name])
        edits.append((b["line"] - 1, b["end_line"], []))
        if b["exported"]:
            add.append("export { %s } from %s%s%s;" % (name, q, spec, q))
        if name in still:
            add.append("import { %s } from %s%s%s;" % (name, q, spec, q))
    at = max((i["end_line"] for i in got["imports"]), default=0)
    edits.append((at, at, add))
    for s, e, out in sorted(edits, key=lambda x: (x[0], x[1]), reverse=True):
        lines[s:e] = out
    return re.sub("(?:%s){3,}" % re.escape(nl), nl + nl, nl.join(lines)).strip(nl) + nl


def run(repo: Path, args: argparse.Namespace, apply: bool) -> Dict[str, Any]:
    """The Python verb's result for this pack's groups: `{applied, edits, listed,
    deps_added, unused_imports, ok}`."""
    from codegraph.check.tree import CheckError, measure
    repo = Path(repo).resolve()
    try:
        ruling = json.loads(Path(args.homes).read_text(encoding="utf-8")) if args.homes else {}
    except (OSError, ValueError) as e:
        raise RefactorError("clone-dedupe: cannot read --homes %s: %s" % (args.homes, e)) from None
    try:
        tree = measure(repo)
    except CheckError as e:
        raise RefactorError("clone-dedupe: %s" % e) from None
    unused: List[str] = []
    added: List[str] = []
    try:
        with languageservice.Session(repo) as s:
            pl = _Plan(repo, s, args)
            edits, listed = plan(pl, tree, ruling, set(args.name) if args.name else None)
            files: Dict[str, str] = {}
            by_file: Dict[str, List[Tuple[str, str]]] = {}
            for ed in edits:
                by_file.setdefault(ed["file"], []).append((ed["name"], ed["home_mod"]))
            for rel, names in by_file.items():
                files[rel] = _rewrite(pl, rel, names)
            byname = pl.ws.by_name()
            unread: List[Dict[str, Any]] = []
            for ed in edits:
                if ed["direct"]:
                    continue
                d = pkgjson.manifest(byname[ed["target"]].dir)
                try:
                    cur = files.get(d) or pl.read(d)
                except (_Unreadable, OSError) as e:
                    unread.append({"name": ed["name"], "why": "%s %s" % (d, e), "target": ed["target"]})
                    continue
                new = add_dependency(cur, ed["home"], pl.pack.workspace_protocol[pl.ws.manager])
                if new is not None:
                    files[d] = new
                    added.append("%s->%s" % (ed["target"], ed["home"]))
            # what --apply would write, fenced in the plan: a dry run lists what a write refuses
            fenced = [{"name": "", "why": b["why"], "target": b["path"]}
                      for b in safe_write.blocked(repo, files)] + unread
            if fenced:
                listed += fenced
                edits, files, added = [], {}, []
            if files:
                before = s.diagnostics()
                s.overlay(dict(files))
                try:
                    errs = languageservice.new_errors(before, s.diagnostics())
                    for rel in by_file:
                        got = s.blocks(rel)
                        reads = {r for b in got["blocks"] for r in b["reads"]}
                        for imp in got["imports"]:
                            for n in imp["names"]:
                                if (n["alias"] or n["name"]) not in reads:
                                    unused.append("%s:%d %s" % (rel, imp["line"], n["alias"] or n["name"]))
                finally:
                    s.reset()
                if errs:
                    listed += [{"name": "", "why": "new-error", "target": r["file"],
                                "detail": "TS%d %s" % (r["code"], r["message"])} for r in errs]
                    edits, files, added, unused = [], {}, [], []
    except AdapterRefused as e:
        raise RefactorError("clone-dedupe: %s" % e) from None
    if apply:
        try:
            safe_write.write_all(repo, files)
        except safe_write.WriteRefused as e:
            raise RefactorError("clone-dedupe: %s" % e) from None
    unused = unused if apply else []
    return {"applied": apply, "edits": edits, "listed": listed, "deps_added": sorted(set(added)) if apply else [],
            "unused_imports": unused, "ok": not listed and not unused and (apply or not edits)}


DEDUPE = run
