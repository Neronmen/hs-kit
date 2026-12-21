"""codegraph.test.link_farm -- the installed dependencies a test run's COPY of the tree
reads, mirrored entry by entry so the run cannot write the real tree through them.

A language pack declares `copy: {manifest, link, keep_hidden}` in the bin's book
(`hs-code-languages.yaml`). Beside every listed `manifest` whose real `link` directory
exists, `farm` makes a REAL directory of that name in the copy and one symlink per entry:

    a symlink      its text resolved against the real directory holding it
                   (`os.path.normpath`, never followed further): a target inside the
                   tree -> a RELATIVE link to the same path in the copy (a workspace
                   package is then the copy's, mutated, source); outside -> absolute
    a real entry   an absolute link to it
    `@scope`       a real directory again, mirrored one level down
    hidden (`.x`)  only when `keep_hidden` names it, and a directory one is mirrored one
                   level down like `@scope` (a `.bin` entry into a workspace package then
                   runs the copy's source); every other hidden entry -- a tool's cache
                   (`.vite`, `.vitest`, `.cache`, ...) -- starts EMPTY in the copy and is
                   written there, never into the real tree

A `link` directory that is itself a symlink (a shared install dir, a volume) is mirrored
the same way from the directory it resolves to, its links read against that physical
place: linked whole, a runner's cache would be written into it.

Plug'n'Play (`.pnp.cjs` at a package dir or above) keeps no `node_modules` to farm: the
copy builds, and a run of a Node runner in it is refused on the REAL root
(`copy_runner.run_tests`) -- a Python verb's copy of the same repo is not.

The guard (`reach_state`) is scoped to what the copy can write through: every link the
farm made whose target lies OUTSIDE the copy -- the target's sorted listing and
`st_mtime_ns`, plus a recursive `(size, st_mtime_ns)` manifest of the target when its
name is hidden and of each hidden child of it (no link followed, at most
`GUARD_MAX_FILES` entries per root; over it, the root is watched at entry level and
`over_cap` names it).

WHAT IT CANNOT SEE
    * A write deeper than a target's listing and its hidden children
      (`node_modules/vitest/dist/x`), a write that climbs out of a target (`<entry>/..`),
      and a hidden root over `GUARD_MAX_FILES` below its own listing (the verbs print
      such roots as `guard_entry_level`).
    * A link two levels into a kept hidden directory (`.pnpm/<pkg>/node_modules/<dep>`)
      is the real one: a third-party package that resolves a workspace package through
      the store reaches the real, unmutated source.
    * A package installed outside every `link` directory beside a listed manifest
      (`NODE_PATH`), and caches a tool keeps under `$HOME`.
    * A real path no link reaches: a concurrent process writing it is not this run's
      write, by design (an in-place `test run` may write the real `.vite` meanwhile).
"""
from __future__ import annotations

import json
import os
import posixpath
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from codegraph._core.lang.base import CopySpec

GUARD_MAX_FILES = 5000
_OVER_CAP = "#over-cap"


@dataclass(frozen=True)
class FarmReport:
    """`links`: (link in the copy, real target outside the copy) for every link the
    run could write through. `workspace`: (package name, its directory in the copy) for
    every link into the tree -- a workspace package the copy's tests import."""

    links: "tuple[tuple[Path, Path], ...]" = ()
    workspace: "tuple[tuple[str, Path], ...]" = ()


def farm(real: Path, copy: Path, spec: CopySpec, listed: "Sequence[str]") -> FarmReport:
    """Mirror each real `spec.link` directory beside a listed `spec.manifest` into
    `copy` (which already holds the listed files). Plug'n'Play keeps no such directory:
    nothing is farmed, and a run of a Node runner refuses it (`copy_runner.run_tests`)."""
    real, copy = Path(os.path.realpath(real)), Path(copy)   # links resolve physically
    homes = sorted({posixpath.dirname(r) or "." for r in listed
                    if posixpath.basename(r) == spec.manifest})
    links: "list[tuple[Path, Path]]" = []
    workspace: "list[tuple[str, Path]]" = []
    for home in homes:
        src = real / home / spec.link
        if not os.path.lexists(src):
            continue
        dst = copy / home / spec.link
        if src.is_dir():
            _farm_dir(real, copy, Path(os.path.realpath(src)), dst, spec, links, workspace, scope="")
        else:
            _mirror(real, copy, src, dst, src.parent, spec, links, workspace, name=spec.link)
    return FarmReport(tuple(links), tuple(workspace))


def _farm_dir(real: Path, copy: Path, src_dir: Path, dst_dir: Path, spec: CopySpec,
              links: list, workspace: list, scope: str) -> None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    for e in sorted(os.scandir(src_dir), key=lambda e: e.name):
        if e.name.startswith(".") and (scope or e.name not in spec.keep_hidden):
            continue
        src, dst = Path(e.path), dst_dir / e.name
        if not scope and e.name.startswith(("@", ".")) and e.is_dir(follow_symlinks=False):
            _farm_dir(real, copy, src, dst, spec, links, workspace, scope=e.name)
            continue
        _mirror(real, copy, src, dst, src_dir, spec, links, workspace,
                name="%s/%s" % (scope, e.name) if scope else e.name)


def _mirror(real: Path, copy: Path, src: Path, dst: Path, src_dir: Path, spec: CopySpec,
            links: list, workspace: list, name: str) -> None:
    if not src.is_symlink():
        os.symlink(src, dst)                                  # a real entry: absolute
        links.append((dst, src))
        return
    target = Path(os.path.normpath(os.path.join(src_dir, os.readlink(src))))
    try:
        inside = target.relative_to(real)
    except ValueError:
        os.symlink(target, dst)                               # out of the tree: absolute
        links.append((dst, target))
        return
    os.symlink(os.path.relpath(copy / inside, dst.parent), dst)  # in the tree: the COPY's
    if not name.startswith(".") and spec.link not in inside.parts:   # not a store entry (`.pnpm/...`)
        workspace.append((name, copy / inside))


def _manifest(base: Path, out: dict) -> None:
    rows: "dict[str, Any]" = {}
    for here, dirs, files in os.walk(base, followlinks=False):
        dirs.sort()
        for n in sorted(dirs + files):
            p = os.path.join(here, n)
            st = os.lstat(p)
            rows[p] = [0 if os.path.isdir(p) and not os.path.islink(p) else st.st_size, st.st_mtime_ns]
            if len(rows) > GUARD_MAX_FILES:
                out[str(base) + _OVER_CAP] = True
                out[str(base)] = [sorted(os.listdir(base)), os.stat(base).st_mtime_ns]
                return
    out.update(rows)


def reach_state(report: FarmReport) -> "dict[str, Any]":
    """What the copy can write through, read now: compare two with `reach_changes`."""
    out: "dict[str, Any]" = {}
    for _, target in report.links:
        key = str(target)
        if key in out:
            continue
        if not target.exists():
            out[key] = None
            continue
        st = target.stat()
        if not target.is_dir():
            out[key] = [st.st_size, st.st_mtime_ns]
            continue
        names = sorted(os.listdir(target))
        out[key] = [names, st.st_mtime_ns]
        deep = ([target] if target.name.startswith(".") else []) + [
            target / n for n in names if n.startswith(".")]
        for d in deep:
            if d.is_dir() and not d.is_symlink():
                _manifest(d, out)
    return out


def reach_changes(before: "dict[str, Any]", after: "dict[str, Any]") -> "list[str]":
    """Paths added, removed or changed between two `reach_state` reads."""
    return sorted(k for k in before.keys() | after.keys()
                  if not k.endswith(_OVER_CAP) and before.get(k) != after.get(k))


def over_cap(state: "dict[str, Any]") -> "list[str]":
    """The hidden roots `reach_state` watched at entry level only."""
    return sorted(k[:-len(_OVER_CAP)] for k in state if k.endswith(_OVER_CAP))


def _entry_points(doc: Any) -> "list[str]":
    out = [doc[k] for k in ("main", "module") if isinstance(doc.get(k), str)]
    stack = [doc.get("exports")]
    while stack:
        v = stack.pop(0)
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
    return out


def missing_entry_points(report: FarmReport, manifest: str = "package.json") -> "list[str]":
    """Per workspace link the farm made, the target package's entry points (`main`,
    `module`, string values of `exports`) absent from the copy -- a package consumed
    through a gitignored build output (`dist/`) the copy does not hold."""
    out = []
    for name, pkg in report.workspace:
        try:
            doc = json.loads((pkg / manifest).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        gone = []
        for ep in _entry_points(doc):
            rel = posixpath.normpath(ep)
            if "*" not in rel and rel not in gone and not (pkg / rel).exists():
                gone.append(rel)
        if gone:
            out.append("%s: %s" % (name, ", ".join(gone)))
    return out
