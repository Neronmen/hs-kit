"""`hs-code refactor rename` on TypeScript: one declaration renamed through the compiler.

    hs-code refactor rename --old NAME --new NAME [--in FILE] [--line N] [--keep-public-name]

The pinned TypeScript LanguageService (`languageservice.Session`) finds the declaration
(`--in`/`--line` pick one when the name is declared more than once), renames it with every
reference the compiler resolves -- repo-wide, the public name included unless
`--keep-public-name` keeps it through an alias -- and the result is held to the safety
net before anything is written:

    * a name the compiler cannot rename there, or a position resolving to another name: exit 3;
    * two different edits at one span, overlapping edits, or the new name already bound at
      module scope in a file the rename edits: refused;
    * an error key `(project, code, message)` the rename adds to any project's own program
      (`languageservice.new_errors`, every code counted): refused.

All or nothing, `hs-code.refactor.rename/1`: a refusal writes nothing; `--apply` writes
only when every edited file decodes as UTF-8. What the compiler's references do not
reach is listed as `blind_spots` (`residuals`, and what `Session.blind_spots` names for
the edited files), never rewritten.

WHAT IT CANNOT SEE
    * Strings and comments: unchanged (a `{@link}` is listed).
    * A reference through a third-party type that does not resolve (an `untyped-member`
      residual lists the any-typed ones).
    * A file git does not list; `declare module`, enum members, `#private`, overloads and
      `export =` unmeasured.
    * A new error identical in project, code and message to one the same rename removed
      elsewhere (they cancel); an old error whose message names the renamed symbol reads
      as new (refused, the safe side).
"""
from __future__ import annotations

import argparse
import difflib
import json
from pathlib import Path
from typing import Any, Dict, List

import hs_family

from . import oldrefs, safe_write
from codegraph._core.lang.errors import AdapterRefused
from codegraph._core.lang.typescript.node import languageservice

_LIST = 20


def _decl(s: languageservice.Session, args: argparse.Namespace) -> "dict | None":
    decls = s.declarations(args.old, args.in_file, args.line)
    if not decls:
        return None
    if len(decls) > 1:
        raise hs_family.RefusedError(
            "%s is declared %d times: %s%s -- name one with --in FILE [--line N]"
            % (args.old, len(decls), "; ".join("%s:%d %s" % (d["file"], d["line"], d["kind"]) for d in decls[:_LIST]),
               " ... (%d in all)" % len(decls) if len(decls) > _LIST else ""))
    return decls[0]


def _check_names(s: languageservice.Session, old: str, new: str) -> None:
    if old == new:
        raise hs_family.UsageError("--old and --new are both %r" % old)
    got = s.check_name(new)
    if not got["identifier"]:
        raise hs_family.UsageError("%r is not a TypeScript identifier" % new)
    if got["reserved"]:
        raise hs_family.UsageError("%r is a reserved word" % new)


def _utf8(repo: Path, paths: "List[str]") -> "List[Dict[str, str]]":
    bad = []
    for rel in paths:
        try:
            (repo / rel).read_bytes().decode("utf-8")
        except UnicodeDecodeError as e:
            bad.append({"path": rel, "why": "not UTF-8 (byte %d): nothing is written" % e.start})
    return bad


def _plan(s: languageservice.Session, repo: Path, args: argparse.Namespace) -> "Dict[str, Any]":
    """Everything but the write: the edits, the refusals, the residuals."""
    _check_names(s, args.old, args.new)
    decl = _decl(s, args)
    if decl is None:
        return {"decl": None, "files": [], "refused": [], "blind_spots": [], "scanned": 0}
    before = s.diagnostics()
    try:
        got = s.rename(decl["file"], decl["line"], args.old, args.new, keep_public=args.keep_public_name)
        if got.get("refused"):
            return {"decl": decl, "files": [], "refused": got["refused"], "blind_spots": [], "scanned": 0}
        refused = [{"path": r["file"], "why": "TS%d %s" % (r["code"], r["message"])}
                   for r in languageservice.new_errors(before, s.diagnostics())]
        spots = s.residuals(decl["file"], args.old) + s.blind_spots([f["path"] for f in got["files"]], names=[args.old])
    finally:
        s.reset()
    return {"decl": decl, "files": got["files"], "refused": refused, "blind_spots": spots,
            "scanned": got["scanned"]}


def _diff(repo: Path, files: "List[dict]") -> str:
    out: List[str] = []
    for f in files:
        old = (repo / f["path"]).read_bytes().decode("utf-8", "replace")
        out += difflib.unified_diff(old.splitlines(keepends=True), f["text"].splitlines(keepends=True),
                                    f["path"], f["path"])
    return "".join(out)


def run(args: argparse.Namespace) -> int:
    root, opts = args.ctx.root, args.opts
    repo = Path(root).resolve()
    if args.path:
        raise hs_family.UsageError("a TypeScript rename follows the compiler's references repo-wide; "
                                   "pick the declaration with --in FILE")
    apply = bool(getattr(opts, "apply", False))
    try:
        with languageservice.Session(repo) as s:
            plan = _plan(s, repo, args)
    except AdapterRefused as e:
        raise hs_family.RefusedError("refactor rename: %s" % e) from None
    files, refused = plan["files"], list(plan["refused"])
    tokens = sum(f["renamed"] for f in files)
    if not refused and tokens:
        refused = _utf8(repo, [f["path"] for f in files]) or safe_write.blocked(repo, [f["path"] for f in files])
    rc = 1 if refused or not tokens else 0
    written: List[str] = []
    if apply and rc == 0:
        written = safe_write.write_all(repo, {f["path"]: f["text"] for f in files})
    history, relative_roots = oldrefs.declared(repo)
    pack = languageservice.pack()
    data: Dict[str, Any] = {
        "schema": "hs-code.refactor.rename/1", "old": args.old, "new": args.new, "scanned": plan["scanned"],
        "applied": bool(written), "renamed_tokens": 0 if refused else tokens, "written": written,
        "files": [] if refused else [{"path": f["path"], "renamed": f["renamed"]} for f in files],
        "refused": refused, "blind_spots": plan["blind_spots"],
        "old_mentions": oldrefs.as_rows(args.old, oldrefs.old_mentions(
            repo, args.old, args.new, kinds=("md", "yaml-json", "other"), history=history,
            relative_roots=relative_roots, code=pack.owns)),
    }
    if getattr(opts, "json", False):
        print(json.dumps(data, sort_keys=True, ensure_ascii=False))
        return rc
    print("hs-code refactor rename %s -> %s: scanned %d file(s), %d token(s)"
          % (args.old, args.new, plan["scanned"], data["renamed_tokens"]))
    print("  TypeScript: %s" % ("kept the public name (--keep-public-name)" if args.keep_public_name
                                else "renamed the public name repo-wide"))
    for r in refused:
        print("  REFUSED %s: %s" % (r["path"], r["why"]))
    for f in data["files"]:
        print("  ok      %s  (%d token(s))" % (f["path"], f["renamed"]))
    oldrefs.print_report(data["old_mentions"])
    if data["blind_spots"]:
        print("  blind spots (fix by hand):")
        for b in data["blind_spots"]:
            print("    %s:%d  %-19s %s" % (b["path"], b["line"], b["kind"], b["detail"]))
    if refused:
        print("hs-code refactor rename: REFUSED -- all or nothing, nothing written")
    elif plan["decl"] is None:
        print("hs-code refactor rename: %r occurs nowhere as a declaration the compiler sees -- "
              "nothing written" % args.old)
    elif written:
        print("hs-code refactor rename: applied -- %d file(s) written" % len(written))
    else:
        print(_diff(repo, files), end="")
        print("hs-code refactor rename: dry-run -- pass --apply to write")
    return rc


RENAME = run
