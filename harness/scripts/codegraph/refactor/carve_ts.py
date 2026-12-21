"""`hs-code refactor carve` on TypeScript: named top-level blocks cut into sibling modules.

    carve SRC --cut MODULE=NAME,NAME [--cut MODULE=A-B] [--share NAME] [--keep-import NAME]
              [--repoint DIR] [--why PHRASE]

MODULE is the sibling `<dir of SRC>/<MODULE><suffix of SRC>`. The blocks are the compiler's
(`blocks`: a statement with its leading comments, the names it binds, the file's names it
reads). Each cut module gets its blocks, the imports they read, an import from a sibling cut
for a name it took, and a first comment line naming where it came from (`--why`); a cut block
another module reads becomes exported. SRC keeps the rest in place, `export { ... } from
"./<MODULE>"` for every exported name cut (type-only blocks as `export type`), an import of a
cut name a kept block reads, and its imports pruned to what it still reads (`--keep-import`
keeps one). No importer of SRC changes but those under `--repoint DIR`, whose imports of a
cut name move to its module.

Refused, nothing written (exit 1): a cut block reading a name SRC keeps (a back-edge: SRC
imports the cut module, so it is a cycle) unless that name is `--share`d (a single-name
variable statement reading nothing SRC keeps, copied unexported: two copies can drift); an
unknown name; a block claimed twice; a default export; any compiler error the edits add
(`languageservice.new_errors`). Same payload and exits as the Python verb (`carve.report`);
`dotted` is None.

WHAT IT CANNOT SEE
    * A comment standing alone after the last block, or inside an import that loses a name,
      is dropped with it.
    * A name read through `globalThis`, `eval` or a string: a back-edge behind it is invisible.
    * A runtime cycle through a third module (cut -> x -> SRC) is no back-edge here.
    * `vi.mock`/`jest.mock` of SRC: an importer under `--repoint` now reading a cut module is
      not mocked by it.
"""
from __future__ import annotations

import argparse
import posixpath
import re
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

import hs_family

from codegraph._core.lang.errors import AdapterRefused
from codegraph._core.lang.typescript.node import languageservice

from . import carve as carve_py, safe_write
from .namerepair_ts import _spec_between, import_edits, render_import
from .slice_ts import _stem, header

_LINES = re.compile(r"^(\d+)-(\d+)$")
_MODULE = re.compile(r"^[A-Za-z_$][\w$.-]*$")
_VAR = "VariableStatement"
Edit = Tuple[int, int, List[str]]


def _cuts(specs: List[str], blocks: List[dict]) -> Tuple[Dict[str, List[int]], List[str]]:
    by_name = {n: i for i, b in enumerate(blocks) for n in b["names"]}
    out: Dict[str, List[int]] = {}
    errs: List[str] = []
    claimed: Dict[int, str] = {}
    for spec in specs:
        mod, _, what = spec.partition("=")
        mod = mod.strip()
        if not _MODULE.match(mod) or not what:
            errs.append("bad --cut %r: expected MODULE=NAME,NAME or MODULE=A-B" % spec)
            continue
        m = _LINES.match(what.strip())
        if m:
            picked = [i for i, b in enumerate(blocks) if int(m[1]) <= b["line"] and b["end_line"] <= int(m[2])]
        else:
            picked = []
            for n in (x.strip() for x in what.split(",") if x.strip()):
                if n not in by_name:
                    errs.append("--cut %s: no top-level declaration named %r" % (mod, n))
                else:
                    picked.append(by_name[n])
        for i in picked:
            b = blocks[i]
            if not b["names"] or b["default"]:
                errs.append("--cut %s: line %d (%s) %s" % (mod, b["line"], b["kind"],
                            "is a default export: it moves with no name to re-export" if b["default"]
                            else "binds no name"))
            elif i in claimed and claimed[i] != mod:
                errs.append("block %r claimed by both %r and %r" % (b["names"][0], claimed[i], mod))
            elif i not in claimed:
                claimed[i] = mod
                out.setdefault(mod, []).append(i)
    return {m: sorted(ix) for m, ix in out.items()}, errs


def _text(b: dict, lines: List[str], nl: str, export: bool = False, unexport: bool = False) -> str:
    seg = lines[b["line"] - 1:b["end_line"]]
    k, c = b["start_line"] - b["line"], b["start_col"]
    if export and not b["exported"]:
        seg[k] = seg[k][:c] + "export " + seg[k][c:]
    if unexport and b["exported"]:
        seg[k] = seg[k][:c] + re.sub(r"^export\s+", "", seg[k][c:])
    return nl.join(seg)


def _pruned(imports: List[dict], reads: Set[str], keep: Set[str]) -> Tuple[List[Edit], List[str]]:
    edits: List[Edit] = []
    pruned: List[str] = []
    for imp in imports:
        if not (imp["names"] or imp["default"] or imp["namespace"]):
            continue
        alive = reads | keep
        names = [n for n in imp["names"] if (n["alias"] or n["name"]) in alive]
        d = imp["default"] if imp["default"] in alive else None
        ns = imp["namespace"] if imp["namespace"] in alive else None
        gone = [n["alias"] or n["name"] for n in imp["names"] if n not in names] \
            + [x for x in (imp["default"], imp["namespace"]) if x and x not in (d, ns)]
        if not gone:
            continue
        pruned += gone
        q = '"' if '"' in imp["text"] else "'"
        semi = ";" if imp["text"].rstrip().endswith(";") else ""
        out = [render_import(dict(imp, default=d, namespace=ns), names, imp["spec"], q, semi)] if names or d or ns else []
        edits.append((imp["line"] - 1, imp["end_line"], out))
    return edits, pruned


def _apply(lines: List[str], edits: List[Edit], nl: str) -> str:
    for s, e, out in sorted(edits, key=lambda x: (x[0], x[1]), reverse=True):
        lines[s:e] = out
    return re.sub("(?:%s){3,}" % re.escape(nl), nl + nl, nl.join(lines)).strip(nl) + nl


def plan(s: languageservice.Session, src: str, text: str, args: argparse.Namespace
         ) -> Tuple[Dict[str, str], Dict[str, Any]]:
    """({file: text}, report): every file the carve writes, or report errors."""
    got = s.blocks(src)
    blocks, imports = got["blocks"], got["imports"]
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(nl)
    stem, ext = _stem(src)
    here = posixpath.dirname(src)
    rep: Dict[str, Any] = {"modules": {}, "shared": [], "pruned": [], "errors": [], "notes": [], "facade_lines": 0}
    groups, rep["errors"] = _cuts(args.cut, blocks)
    if not groups and not rep["errors"]:
        rep["errors"].append("no --cut given")
    if rep["errors"]:
        return {}, rep
    owner = {n: mod for mod, ix in groups.items() for i in ix for n in blocks[i]["names"]}
    cut = {i for ix in groups.values() for i in ix}
    kept = [i for i in range(len(blocks)) if i not in cut]
    kept_names = {n for i in kept for n in blocks[i]["names"]}
    kept_reads = {r for i in kept for r in blocks[i]["reads"]}
    read_elsewhere = {r for mod, ix in groups.items() for i in ix for r in blocks[i]["reads"]
                      if owner.get(r) not in (None, mod)} | (kept_reads & set(owner))
    shared_ok = set(args.share)
    by_name = {n: blocks[i] for i in kept for n in blocks[i]["names"]}
    comment = languageservice.pack().comments["line"][0]
    files: Dict[str, str] = {}
    for mod, ix in groups.items():
        reads = {r for i in ix for r in blocks[i]["reads"]}
        for nm in sorted((reads & kept_names) - shared_ok):
            rep["errors"].append("%s: block borrows %r which the facade keeps -- a back-edge (cycle); "
                                 "cut it too, or pass --share %s" % (mod, nm, nm))
        shared = []
        for nm in sorted(reads & kept_names & shared_ok):
            b = by_name[nm]
            if b["kind"] != _VAR or b["names"] != [nm] or set(b["reads"]) & kept_names:
                rep["errors"].append("--share %s: not a single-name variable statement reading only imports" % nm)
                continue
            shared.append(nl.join(_text(b, lines, nl, unexport=True).split(nl)[b["start_line"] - b["line"]:]))
            reads |= set(b["reads"])
            rep["shared"].append("%s:%s" % (mod, nm))
            rep["notes"].append("%s:%s is copied: two copies can drift" % (mod, nm))
        cross: "dict[str, list[str]]" = {}
        for r in sorted(reads):
            om = owner.get(r)
            if om and om != mod:
                cross.setdefault(om, []).append(r)
        for om, names in sorted(cross.items()):
            rep["notes"].append("%s imports from sibling cut %s: %s" % (mod, om, names))
        body = (nl + nl).join(_text(blocks[i], lines, nl, export=bool(set(blocks[i]["names"]) & read_elsewhere))
                              for i in ix)
        head = header(imports, reads - set(owner))
        head += ['import { %s } from "./%s";' % (", ".join(ns), om) for om, ns in sorted(cross.items())]
        parts = ["%s Carved out of `%s` (%s). The old import path re-exports every name here." % (comment, stem, args.why)]
        parts += [nl.join(head)] if head else []
        parts += [nl.join(shared)] if shared else []
        parts.append(body)
        path = posixpath.join(here, mod + ext)
        rep["errors"] += ["cut %s: %s %s" % (mod, b["path"], b["why"])
                          for b in safe_write.blocked(s.repo, [], new=[path])]
        files[path] = (nl + nl).join(parts) + nl
        rep["modules"][mod] = {"names": sorted(n for i in ix for n in blocks[i]["names"]),
                               "lines": files[path].count(nl)}
    if rep["errors"]:
        return {}, rep
    edits: List[Edit] = [(blocks[i]["line"] - 1, blocks[i]["end_line"], []) for i in cut]
    import_fix, rep["pruned"] = _pruned(imports, kept_reads, set(args.keep_import))
    edits += import_fix
    bridge = []
    for mod, ix in groups.items():
        use = sorted(r for r in kept_reads if owner.get(r) == mod)
        if use:
            bridge.append('import { %s } from "./%s";' % (", ".join(use), mod))
    for mod, ix in groups.items():
        for type_only in (False, True):
            names = sorted(n for i in ix if blocks[i]["exported"] and blocks[i]["type_only"] == type_only
                           for n in blocks[i]["names"])
            if names:
                bridge.append('export %s{ %s } from "./%s";' % ("type " if type_only else "", ", ".join(names), mod))
    at = max((imp["end_line"] for imp in imports), default=0)
    edits.append((at, at, ([""] if at else []) + bridge + [""]))
    facade = _apply(lines, edits, nl)
    files[src] = facade
    rep["facade_lines"] = facade.count(nl)
    return files, rep


def _repoint(s: languageservice.Session, repo: Path, src: str, dirs: List[str], skip: Set[str],
             owner: Dict[str, str], ext: str) -> Tuple[Dict[str, str], Dict[str, int], List[str]]:
    """(new texts, edits per file, importers it cannot read)."""
    pack = languageservice.pack()
    roots = [posixpath.normpath(d) for d in dirs]
    texts: Dict[str, str] = {}
    counts: Dict[str, int] = {}
    unread: List[str] = []
    here = posixpath.dirname(src)
    for f in sorted(s.held):
        if f in skip or not pack.owns(f) or not any(r == "." or f.startswith(r + "/") for r in roots):
            continue
        plans = []
        for imp in s.blocks(f)["imports"]:
            if imp["landing"] != src or not imp["names"]:
                continue
            keep = [n for n in imp["names"] if n["name"] not in owner]
            moved: Dict[str, List[dict]] = {}
            for n in imp["names"]:
                if n["name"] in owner:
                    moved.setdefault(_spec_between(f, posixpath.join(here, owner[n["name"]] + ext)), []).append(n)
            if moved:
                plans.append((imp, keep, moved))
        if not plans:
            continue
        try:
            text = (repo / f).read_bytes().decode("utf-8")
        except UnicodeDecodeError as e:
            unread.append("--repoint %s: not UTF-8 (byte %d): nothing is written" % (f, e.start))
            continue
        nl = "\r\n" if "\r\n" in text else "\n"
        lines = text.split(nl)
        edits, _shared = import_edits(lines, nl, plans)
        if edits:
            for a, b, out in sorted(edits, reverse=True):
                lines[a:b] = out
            texts[f] = nl.join(lines)
            counts[f] = len(edits)
    return texts, counts, unread


def run(args: argparse.Namespace) -> int:
    repo = Path(args.ctx.root).resolve()
    opts = args.opts
    apply = bool(getattr(opts, "apply", False))
    path = (repo / args.src).resolve()
    if not path.is_file():
        raise hs_family.UsageError("no such file: %s" % args.src)
    src = path.relative_to(repo).as_posix()
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as e:
        raise hs_family.UsageError("carve: %s is not UTF-8 (byte %d)" % (src, e.start)) from None
    for d in args.repoint:
        if not (repo / d).is_dir():
            raise hs_family.UsageError("--repoint %s: not a directory under %s" % (d, repo))
    data: Dict[str, Any] = {"schema": "hs-code.refactor.carve/1", "src": src, "dotted": None,
                            "dry_run": not apply, "repointed": {}, "written": []}
    try:
        with languageservice.Session(repo) as s:
            files, rep = plan(s, src, text, args)
            data.update(rep)
            data["notes"] = data.get("notes", []) + ["%s: %s" % (b["path"], b["detail"]) for b in s.blind_spots([src])]
            if files and args.repoint:
                owner = {n: mod for mod, m in rep["modules"].items() for n in m["names"]}
                more, data["repointed"], unread = _repoint(s, repo, src, args.repoint, set(files), owner,
                                                           _stem(src)[1])
                files.update(more)
                data["errors"] += unread
                data["errors"] += ["--repoint %s %s" % (b["path"], b["why"]) for b in safe_write.blocked(repo, more)]
            if files and not data["errors"]:
                before = s.diagnostics()
                s.overlay(dict(files))
                try:
                    added = languageservice.new_errors(before, s.diagnostics())
                finally:
                    s.reset()
                data["errors"] += ["%s: TS%d %s" % (r["file"], r["code"], r["message"]) for r in added]
    except AdapterRefused as e:
        raise hs_family.RefusedError("refactor carve: %s" % e) from None
    rc = 1 if data["errors"] else 0
    if apply and not rc:
        data["written"] = safe_write.write_all(repo, files)
    if rc:
        data["repointed"] = {}
    return carve_py.report(opts, data, apply, rc, suffix=_stem(src)[1])


CARVE = run
