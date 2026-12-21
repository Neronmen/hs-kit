"""The TypeScript half of `hs-code scaffold new-module|new-dist` with no declared template:
the new file or package read off the tree.

    new-module packages/kit/src/i18n/plural.ts   one file beside its directory's own files: a
                                                 comment line (the pack's `comments`) and
                                                 `export {};`
    new-dist @scope/name                         a workspace package beside its exemplar --
                                                 the package sharing the most leading `-`
                                                 tokens with the name, then by name

The new package carries the exemplar's `type` and `private`, the `version` every package of
the workspace holds (else 0.1.0), the shape of its `exports` (else `main`/`types`) with each
leaf at `./src/index.ts`, no dependency, its `tsconfig.json` when nothing in it names the
exemplar, and `src/index.ts`; what it does not carry, and the root configs to extend by hand,
are warnings.

WHAT IT CANNOT SEE
    * The root `tsconfig.json` and the workspace globs are never edited (a warning names the
      line to add); nothing is installed and no lockfile is touched.
    * A package name is checked by its npm shape only, not against a registry.
    * `.tsx` only when the name says so.
"""
from __future__ import annotations

import json
import posixpath
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

from codegraph._core.lang import registry
from codegraph._core.lang.typescript import globs, tsconfig, workspace
from codegraph._core.walk import skipped

from .errors import ScaffoldError

LANGUAGE = "typescript"
_NPM_NAME = re.compile(r"^(@[a-z0-9-~][a-z0-9-._~]*/)?[a-z0-9-~][a-z0-9-._~]*$")
_PY_ONLY = (("tier", "--tier"), ("module", "--module"), ("assign", "--set"))
_CARRIED = ("type", "private")
_INDEX = "./src/index.ts"


def _pack() -> Any:
    return registry.pack(LANGUAGE)


def _source(question: str) -> str:
    lead = (_pack().comments.get("line") or ("//",))[0]
    return "%s %s\nexport {};\n" % (lead, question or "TODO: the one question this module answers.")


def infer_module(repo: Path, descriptor: Any, name: str, *, question: str = "") -> "Tuple[List[Tuple[str, str]], List[str]]":
    """`(files, warnings)` -- `name` (a repo-relative file of the pack) beside its directory's own files."""
    repo, owns = Path(repo), _pack().owns
    rel = posixpath.normpath(name)
    if rel.startswith("..") or posixpath.isabs(rel) or not owns(rel):
        raise ScaffoldError("%r: a TypeScript module is named by its repo-relative path and suffix "
                            "(packages/x/src/leaf.ts)" % name)
    where = posixpath.dirname(rel) or "."
    d = repo / where
    if not d.is_dir() or skipped(Path(where).parts) or not any(owns(p.name) for p in d.iterdir() if p.is_file()):
        raise ScaffoldError("%s holds no TypeScript file to put %s beside -- declare codemap.yaml "
                            "scaffold.templates.<key> (kind: module)" % (where, posixpath.basename(rel)))
    return [(rel, _source(question))], ["no scaffold.templates declared: one file in %s" % where]


def _raw(repo: Path, rel: str) -> Dict[str, Any]:
    try:
        doc = json.loads((repo / rel).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _leaf(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _leaf(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_leaf(v) for v in node]
    return _INDEX


def _entry(exports: Any) -> Any:
    """The exemplar's `exports` reduced to its `.` subpath, each leaf at `./src/index.ts`."""
    if isinstance(exports, dict) and any(str(k).startswith(".") for k in exports):
        return {".": _leaf(exports.get(".", _INDEX))}
    return _leaf(exports)


def _strings(doc: Any) -> "List[str]":
    if isinstance(doc, str):
        return [doc]
    if isinstance(doc, dict):
        return [x for v in doc.values() for x in _strings(v)]
    if isinstance(doc, list):
        return [x for v in doc for x in _strings(v)]
    return []


def _kin(name: str, tokens: "List[str]") -> int:
    n = 0
    for a, b in zip(name.split("/")[-1].split("-"), tokens):
        if a != b:
            break
        n += 1
    return n


def infer_dist_plan(repo: Path, descriptor: Any, name: str, *, tier: str = "", question: str = "",
                    module: "str | None" = None, assign: "Dict[str, Any] | None" = None) -> "Dict[str, Any]":
    """The planned package as `new-dist` reads it: `files`, `warnings`, `exemplar`, `carried`,
    `dist_dir`, `module` (None: a package has no dotted import path), `prose`."""
    given = {"tier": tier, "module": module, "assign": assign}
    for key, flag in _PY_ONLY:
        if given[key]:
            raise ScaffoldError("%s reads a pyproject's [tool.<namespace>] table; a package.json has none" % flag)
    if not _NPM_NAME.match(name):
        raise ScaffoldError("%r is not an npm package name" % name)
    repo = Path(repo)
    ws = workspace.discover(repo)
    pool = [p for p in ws.packages if p.dir != ws.root and p.name]
    if not pool:
        raise ScaffoldError("no workspace package to read one off -- declare codemap.yaml "
                            "scaffold.templates.<key> (kind: dist)")
    bare = name.split("/")[-1]
    tokens = bare.split("-")
    ex = sorted(pool, key=lambda p: (-_kin(p.name, tokens), p.name))[0]
    warnings = ["no scaffold.templates declared: template read off %s (the %d package(s) ranked by shared "
                "leading name tokens, then name)" % (ex.dir, len(pool))]
    full = name
    if "/" not in name and ex.name.startswith("@"):
        full = ex.name.split("/")[0] + "/" + name
        warnings.append("no scope given: %s takes %s's" % (full, ex.name))
    d = posixpath.join(posixpath.dirname(ex.dir), bare)
    raw = _raw(repo, posixpath.join(ex.dir, "package.json"))
    doc: Dict[str, Any] = {"name": full}
    carried: Dict[str, Any] = {k: raw[k] for k in _CARRIED if k in raw}
    doc.update(carried)
    versions = {str(_raw(repo, posixpath.join(p.dir, "package.json")).get("version")) for p in pool}
    if len(versions) == 1 and "None" not in versions:
        doc["version"] = carried["version"] = versions.pop()
    else:
        doc["version"] = "0.1.0"
        warnings.append("the workspace packages hold no one version: 0.1.0 written")
    for key in ("exports", "main", "types"):
        if key in raw:
            doc[key] = carried[key] = _entry(raw[key]) if key == "exports" else _INDEX
    doc["dependencies"] = {}
    warnings.append("dependencies: {} -- add what src/index.ts imports")
    left = sorted(k for k in raw if k not in doc)
    if left:
        warnings.append("not carried from %s: %s" % (ex.name, ", ".join(left)))
    files: List[Tuple[str, str]] = [(posixpath.join(d, "package.json"), json.dumps(doc, indent=2) + "\n")]
    ts_rel = posixpath.join(ex.dir, "tsconfig.json")
    if (repo / ts_rel).is_file():
        text = (repo / ts_rel).read_text(encoding="utf-8")
        try:
            strings = _strings(tsconfig.read_jsonc(text))
        except ValueError:
            strings = [text]
        if any(ex.dir in s or ex.name in s for s in strings):
            warnings.append("%s names %s: not copied" % (ts_rel, ex.name))
        else:
            files.append((posixpath.join(d, "tsconfig.json"), text))
    files.append((posixpath.join(d, "src/index.ts"), _source(question)))
    refs = _raw(repo, posixpath.join(ws.root, "tsconfig.json")).get("references")
    if isinstance(refs, list) and not any(isinstance(r, dict) and posixpath.normpath(str(r.get("path"))) == d
                                          for r in refs):
        warnings.append('tsconfig.json lists its projects under references: add {"path": "%s"}' % d)
    pats = workspace.workspace_globs(repo, ws.root)
    if pats is not None and not globs.selected(posixpath.relpath(d, ws.root), pats):
        warnings.append("the workspace globs (%s) do not cover %s: add it" % (", ".join(pats) or "none", d))
    prose = sorted(n for n in ("README.md", "AGENTS.md", "CLAUDE.md") if (repo / ex.dir / n).is_file())
    return {"files": files, "warnings": warnings, "exemplar": ex.dir, "carried": carried, "dist_dir": d,
            "module": None, "prose": prose}


INFER_MODULE = infer_module
INFER_DIST = infer_dist_plan
