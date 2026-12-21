"""Which languages a command serves, against which languages a tree is measured with.

A verb serves a language on two declarations: its registry row's `languages:` and that
language's pack listing it under `verbs:` in hs-code-languages.yaml. A row leaving a
language out for good says why (`language_reason:`), and a refusal carries that reason
as permanent; without one the language is not served yet. In a tree whose `codemap.yaml`
enables another pack -- a bin one under `languages:`, or the project's own (an
`adapters:` row naming a `resolver:`) -- the shell asks `refusal_for` before the verb runs:

    * a row none of whose languages the tree is measured with is refused before any
      argument is read (a verb with no argument would otherwise search the wrong files);
    * an argument naming a file of a language outside the row's set is refused (exit 3)
      by name -- never a run that skips it; a FILE is judged by every bin pack's globs
      (a `.ts` file in a tree measured as Python is still TypeScript), a DIRECTORY by
      the packs the tree enables (`languages_of`);
    * an argument of a language the row names whose pack does not list the verb is
      refused on the pack's side;
    * an argument of a language the row names that the tree's `codemap.yaml` does not
      declare is refused: the tree is not measured in that language.

An argument is read as written and as each half of `--flag=value` and `OLD=NEW`, with a
`::symbol` tail dropped. `--apply` writes the tree, so under it every target-like argument
(a path, or a dotted name) must be one the row's languages own -- a `.py` path, or a
dotted name, which only a Python module carries -- and an `--apply` naming no target
at all is refused too.

Stdlib, `yaml_io` and the walk's skip set only: the shell asks this before any
measuring code is imported.

WHAT IT CANNOT SEE
    * A target the verb derives itself (a default root, a glob it expands) in a tree
      its languages share with others: the run goes ahead and the envelope carries
      `languages_not_considered`.
    * A dotted argument that is not a module: read as Python; the verb itself
      answers for a name the tree does not hold.
    * A directory argument is walked for the ENABLED packs only -- a stray `.cjs`
      asset in a Python tree does not refuse a directory move.
"""
from __future__ import annotations

import fnmatch
import functools
import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Sequence

import yaml_io

from ..walk import skipped

BOOK = Path(__file__).resolve().parents[4] / "data" / "hs-code-languages.yaml"
_DOTTED = re.compile(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)+")


def _book(book: Path) -> "list[dict]":
    """The book's `languages:` rows, parsed once per version of the file: the shell asks
    for every argument and every test function."""
    st = book.stat()
    return list(_parsed(str(book), st.st_mtime_ns, st.st_size, st.st_ino))


@functools.lru_cache(maxsize=8)
def _parsed(path: str, mtime_ns: int, size: int, ino: int) -> "tuple[dict, ...]":
    return tuple((yaml_io.yaml_load(Path(path).read_text(encoding="utf-8")) or {}).get("languages") or ())


def _globs_of(rows: "list[dict]") -> "dict[str, tuple[tuple[str, ...], tuple[str, ...]]]":
    out = {}
    for row in rows:
        files = row.get("files") or {}
        out[str(row["id"])] = (tuple(files.get("include") or ()), tuple(files.get("exclude") or ()))
    return out


def _globs(book: Path = BOOK) -> "dict[str, tuple[tuple[str, ...], tuple[str, ...]]]":
    return _globs_of(_book(book))


def serves(lid: str, command: "Sequence[str]", book: Path = BOOK) -> bool:
    """`lid`'s pack lists `command` under `verbs:` (a project's own language: never)."""
    key = ".".join(command)
    return any(str(r.get("id")) == lid and key in (r.get("verbs") or {}) for r in _book(book))


def _codemap(repo: Path) -> dict:
    try:
        doc = yaml_io.yaml_load((repo / "codemap.yaml").read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _project_globs(repo: Path) -> "dict[str, tuple[tuple[str, ...], tuple[str, ...]]]":
    """The project's own languages: each `adapters:` row naming a `resolver:`."""
    out: "dict[str, tuple[tuple[str, ...], tuple[str, ...]]]" = {}
    for row in _codemap(repo).get("adapters") or ():
        if isinstance(row, dict) and row.get("resolver") and isinstance(row.get("id"), str):
            out[row["id"]] = (tuple("*" + str(e) for e in row.get("extensions") or ()), ())
    return out


def enabled(repo: Path) -> "list[str]":
    """The pack ids `repo`'s `codemap.yaml` measures with (absent there: Python), then
    the project's own languages."""
    langs = _codemap(repo).get("languages")
    from . import registry
    bin_ids = sorted(langs) if isinstance(langs, dict) and langs else [registry.DEFAULT_ID]
    return bin_ids + sorted(set(_project_globs(repo)) - set(bin_ids))


def _owner(name: str, globs: "dict[str, tuple[tuple[str, ...], tuple[str, ...]]]") -> "str | None":
    base = PurePosixPath(name).name
    for lid, (inc, exc) in globs.items():
        if any(fnmatch.fnmatchcase(base, g) for g in inc) and not any(fnmatch.fnmatchcase(base, g)
                                                                       for g in exc):
            return lid
    return None


def languages_of_files(paths: "Iterable[str]") -> "dict[str, str | None]":
    """path -> the id of the pack whose globs own it (None: no pack does)."""
    globs = _globs()
    return {p: _owner(p, globs) for p in paths}


def tokens(args: "Iterable[str]") -> "list[str]":
    """Every argument a target may hide in: as written, each side of `--flag=value` and
    `OLD=NEW`, with a `::symbol` tail dropped; flag names themselves are not targets."""
    out: "list[str]" = []
    for a in args:
        parts = [a.split("=", 1)[1]] if a.startswith("-") and "=" in a else \
            ([] if a.startswith("-") else a.split("="))
        out.extend(p.split("::", 1)[0] for p in parts if p)
    return out


def _inside(repo: Path, d: Path) -> bool:
    """`d` is a directory of `repo` -- an argument naming one elsewhere is never walked."""
    try:
        d.resolve().relative_to(repo.resolve())
    except ValueError:
        return False
    return d.is_dir()


def _owners_in(d: Path, among: "dict[str, tuple[tuple[str, ...], tuple[str, ...]]]") -> "set[str]":
    """The packs of `among` owning a file under `d`; the walk stops once all are found."""
    out: "set[str]" = set()
    for here, dirs, files in os.walk(d):
        rel = Path(here).relative_to(d).parts
        dirs[:] = [x for x in dirs if not skipped(rel + (x,))]
        out.update(lid for lid in (_owner(f, among) for f in files) if lid)
        if out == set(among):
            break
    return out


def _languages_of(token: str, repo: Path, want: "set[str]",
                  globs: "dict[str, tuple[tuple[str, ...], tuple[str, ...]]]") -> "list[str]":
    lid = _owner(token, globs)
    if lid is not None:
        return [lid]
    if not want or not _inside(repo, repo / token):
        return []
    found = _owners_in(repo / token, {k: g for k, g in globs.items() if k in want})
    return [k for k in globs if k in found]


def languages_of(token: str, repo: Path, among: "Iterable[str] | None" = None,
                 book: Path = BOOK) -> "list[str]":
    """The languages an argument names: a file by the globs of every bin pack and the
    project's own, a directory of `repo` by the enabled packs (only those of `among`,
    when given) owning a file under it."""
    on = set(enabled(repo))
    return _languages_of(token, repo, on if among is None else set(among) & on,
                         {**_globs(book), **_project_globs(repo)})


def refusal_for(command: "Sequence[str]", languages: "Sequence[str] | None", args: "Sequence[str]",
                repo: Path, apply: bool = False, *, reason: "str | None" = None,
                book: Path = BOOK) -> "str | None":
    """Why `command` (a row reading `languages`, leaving the others out for `reason`) must
    not run on `args` in `repo`, or None."""
    if not languages:
        return None
    on = enabled(repo)
    cmd, reads, key = " ".join(command), ", ".join(languages), ".".join(command)
    why = ": " + reason if reason else ""

    def tail(lid: str) -> str:
        return "(permanent: reopening it is a new decision)" if reason else "(not served for %s yet)" % lid

    if not set(languages) & set(on):
        return "%s reads %s only%s; this tree is measured with %s %s" % (
            cmd, reads, why, ", ".join(on), tail(", ".join(on)))
    rows = _book(book)
    served = {str(r.get("id")): set(r.get("verbs") or {}) for r in rows}
    globs = {**_globs_of(rows), **_project_globs(repo)}
    foreign = [lid for lid in on if lid not in languages]
    toks = tokens(args)
    for t in toks:
        for lid in _languages_of(t, repo, set(foreign), globs):
            if lid in languages and lid not in on:
                return "%s: %s is %s; codemap.yaml declares no %s (measured as %s)" % (
                    cmd, t, lid, lid, ", ".join(on))
            if lid not in languages:
                undeclared = "" if lid in on else "; codemap.yaml declares no %s (measured as %s)" % (
                    lid, ", ".join(on))
                return "%s reads %s only%s; %s is %s%s %s" % (cmd, reads, why, t, lid, undeclared, tail(lid))
            if lid in served and key not in served[lid]:
                return "%s: pack %s does not serve %s (hs-code-languages.yaml verbs:)" % (cmd, lid, key)
    if apply and foreign:
        targets = [t for t in toks if "/" in t or _DOTTED.fullmatch(t) or _owner(t, globs)]
        unproven = [t for t in targets if not (_owner(t, globs) in languages
                                               or ("/" not in t and _DOTTED.fullmatch(t)))]
        if not targets or unproven:
            return ("%s reads %s only and --apply writes the tree; in a tree measured with %s "
                    "every target must be shown to be %s, and %s"
                    % (cmd, reads, ", ".join(sorted(foreign)), reads,
                       "%s is not" % ", ".join(unproven) if unproven else "no target is named"))
    return None


def not_considered(languages: "Sequence[str] | None", repo: Path,
                   snapshot: "Callable[[], Path | None]") -> "dict[str, int | None] | None":
    """{language: modules} the row's `languages` leave out of `repo`'s current snapshot
    (`snapshot()`, asked only when something is left out; None per language when no
    snapshot says), or None when nothing is left out."""
    if not languages:
        return None
    left = [lid for lid in enabled(repo) if lid not in languages]
    if not left:
        return None
    counts: "dict[str, int]" = {}
    snapshot_dir = snapshot()
    if snapshot_dir is not None:
        try:
            meta = json.loads((snapshot_dir / "_meta.json").read_text(encoding="utf-8"))
            counts = {k: int(v.get("modules", 0)) for k, v in (meta.get("languages") or {}).items()}
        except (OSError, ValueError, AttributeError):
            counts = {}
    return {lid: counts.get(lid) for lid in left}
