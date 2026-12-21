"""`hs-code refactor slice` on TypeScript: one module's top-level blocks split into keep/drop halves.

    slice SRC --keep NAMES [--out DIR | --out-keep FILE [--out-drop FILE]]

The blocks are the compiler's (`blocks`: each top-level statement, its leading comments, the
names it binds, the file's names it reads). A block binding a name in NAMES is kept; a
`const`/`let`/`var` statement nobody named follows the kept blocks that read it
(transitively), else it drops; every other block drops. Each half takes the imports whose
bindings its blocks read (a side-effect import goes to both). Default paths sit beside SRC
(`<stem>_keep<ext>`, `<stem>_drop<ext>`). Nothing is written unless both halves add no
compiler error (`languageservice.new_errors`), so a half reading a name the other took is
refused on the compiler's own `TS2304`. SRC is never changed.

`--shape` is refused (shapes are Python package planners); `--no-f821` and
`--header-mode docstring` are usage errors (the compiler checks every name, and a TS module
has no docstring). Same payload and exits as the Python verb (`slice.report`).

WHAT IT CANNOT SEE
    * A comment standing alone between blocks belongs to the block after it; one after the
      last block is dropped.
    * A top-level statement binding no name (`export default <expr>`, `export { x }`, a bare
      call) has no owner: listed, the split refused.
    * A name read through `globalThis`, `eval` or a string is no read.
"""
from __future__ import annotations

import argparse
import posixpath
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import hs_family

from codegraph._core.lang.errors import AdapterRefused
from codegraph._core.lang.typescript.node import languageservice

from . import safe_write, slice as slice_py
from .namerepair_ts import render_import

_SUFFIX = (".d.ts", ".tsx", ".mts", ".cts", ".ts", ".jsx", ".mjs", ".cjs", ".js")
_CONST = "VariableStatement"


def _stem(rel: str) -> Tuple[str, str]:
    base = posixpath.basename(rel)
    ext = next((x for x in _SUFFIX if base.endswith(x)), posixpath.splitext(base)[1])
    return base[:len(base) - len(ext)], ext


def _paths(src: str, args: argparse.Namespace) -> Tuple[str, Optional[str]]:
    stem, ext = _stem(src)
    if args.out_keep:
        return posixpath.normpath(args.out_keep), posixpath.normpath(args.out_drop) if args.out_drop else None
    d = posixpath.normpath(args.out) if args.out else posixpath.dirname(src)
    return posixpath.join(d, stem + "_keep" + ext), posixpath.join(d, stem + "_drop" + ext)


def split(blocks: List[dict], keep: Set[str]) -> Tuple[List[int], List[int]]:
    """(keep, drop) block indexes: named blocks fixed, an unnamed variable statement kept
    when a kept block reads it (transitively)."""
    fixed = [i for i, b in enumerate(blocks) if keep & set(b["names"])]
    floating = [i for i, b in enumerate(blocks) if b["kind"] == _CONST and i not in fixed]
    read: Set[str] = {r for i in fixed for r in blocks[i]["reads"]}
    kept = set(fixed)
    grew = True
    while grew:
        grew = False
        for i in floating:
            if i not in kept and read & set(blocks[i]["names"]):
                kept.add(i)
                read |= set(blocks[i]["reads"])
                grew = True
    return sorted(kept), [i for i in range(len(blocks)) if i not in kept]


def header(imports: List[dict], reads: Set[str]) -> List[str]:
    out = []
    for imp in imports:
        if not (imp["names"] or imp["default"] or imp["namespace"]):
            out.append(imp["text"])
            continue
        names = [n for n in imp["names"] if (n["alias"] or n["name"]) in reads]
        default = imp["default"] if imp["default"] in reads else None
        namespace = imp["namespace"] if imp["namespace"] in reads else None
        if not (names or default or namespace):
            continue
        if len(names) == len(imp["names"]) and default == imp["default"] and namespace == imp["namespace"]:
            out.append(imp["text"])
            continue
        q = '"' if '"' in imp["text"] else "'"
        semi = ";" if imp["text"].rstrip().endswith(";") else ""
        out.append(render_import(dict(imp, default=default, namespace=namespace), names, imp["spec"], q, semi))
    return out


def text_of(idx: List[int], blocks: List[dict], imports: List[dict], lines: List[str], nl: str) -> str:
    reads = {r for i in idx for r in blocks[i]["reads"]}
    body = (nl + nl).join(nl.join(lines[blocks[i]["line"] - 1:blocks[i]["end_line"]]) for i in idx)
    head = header(imports, reads)
    return (nl.join(head) + nl + nl if head else "") + body + nl


def run(args: argparse.Namespace) -> int:
    repo = Path(args.ctx.root).resolve()
    opts = args.opts
    apply = bool(getattr(opts, "apply", False))
    if args.shape:
        raise hs_family.RefusedError("refactor slice --shape: shapes are Python package planners; "
                                     "split a TypeScript module with --keep")
    if args.no_f821:
        raise hs_family.UsageError("refactor slice --no-f821: on TypeScript the compiler checks every name; "
                                   "there is no check to skip")
    if args.header_mode == "docstring":
        raise hs_family.UsageError("refactor slice --header-mode docstring: a TypeScript module has no docstring")
    keep = {n.strip() for n in (args.keep or "").split(",") if n.strip()}
    if not keep:
        raise hs_family.UsageError("slice: --keep is empty")
    path = Path(args.src) if Path(args.src).is_absolute() else repo / args.src
    if not path.is_file():
        raise hs_family.UsageError("slice: no such file: %s" % path)
    src = path.resolve().relative_to(repo).as_posix()
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as e:
        raise hs_family.UsageError("slice: %s is not UTF-8 (byte %d)" % (src, e.start)) from None
    keep_path, drop_path = _paths(src, args)
    if drop_path is not None and keep_path.casefold() == drop_path.casefold():
        raise hs_family.UsageError("slice: --out-keep and --out-drop name one file: %s" % keep_path)
    bad = safe_write.blocked(repo, [], new=[p for p in (keep_path, drop_path) if p])
    if bad:
        raise hs_family.UsageError("slice: " + "; ".join("%s %s" % (b["path"], b["why"]) for b in bad))
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(nl)
    problems: List[str] = []
    try:
        with languageservice.Session(repo) as s:
            got = s.blocks(src)
            blocks, imports = got["blocks"], got["imports"]
            problems += ["unowned: line %d (%s) binds no name -- neither half can take it" % (b["line"], b["kind"])
                         for b in blocks if not b["names"]]
            ki, di = split(blocks, keep)
            halves: Dict[str, str] = {keep_path: text_of(ki, blocks, imports, lines, nl)}
            if drop_path:
                halves[drop_path] = text_of(di, blocks, imports, lines, nl)
            if not problems:
                before = s.diagnostics()
                s.overlay(dict(halves))
                try:
                    added = languageservice.new_errors(before, s.diagnostics())
                finally:
                    s.reset()
                problems += ["%s: TS%d %s" % (r["file"], r["code"], r["message"]) for r in added]
    except AdapterRefused as e:
        raise hs_family.RefusedError("refactor slice: %s" % e) from None

    def names(idx: List[int]) -> List[str]:
        return sorted(n for i in idx for n in blocks[i]["names"])
    data: Dict[str, Any] = {
        "mode": "halves", "dry_run": not apply,
        "unknown": sorted(keep - {n for b in blocks for n in b["names"]}),
        "keep": {"path": keep_path, "blocks": names(ki)},
        "drop": {"path": drop_path, "blocks": names(di)} if drop_path else None,
        "problems": problems, "written": []}
    if apply and not problems:
        data["written"] = [p for p in (keep_path, drop_path) if p]
        safe_write.write_all(repo, halves)
    return slice_py.report(opts, data)


SLICE = run
