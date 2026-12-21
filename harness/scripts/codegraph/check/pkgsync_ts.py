"""The TypeScript half of `hs-code check pkgsync`: each `package.json` of the workspace declares
exactly what its files import.

A package is a workspace `package.json` holding a `name` (the workspace root only when it
declares dependencies); it is known by that name, never its directory. `dependencies`,
`peerDependencies`, `optionalDependencies` are runtime; `devDependencies` dev. Its files are
the pack's files git lists under its directory and under no nested package; each is read by
the engine the codemap names (`symbol_uses.Reading`: a type-only import of an external
package the snapshot drops is read here). A test or story file (`role_of`) imports for tests.
A `.tsx`/`.jsx` file under a governing tsconfig with `jsx: react-jsx|react-jsxdev` imports
`<jsxImportSource or react>` (`pkgsync.implicit_jsx` of the book). The first word of each
command of `scripts` naming a declared dependency is an edge.

The laws keep the Python pack's wording (`codegraph.check.pkgsync.LAWS`); a third-party
import made for tests or for types only is satisfied by the package's own dev dependencies or
the workspace root's (they serve the whole workspace), `@types/x` by an import of `x`. The
laws a package.json gives no meaning are `pkgsync.not_applicable` of the book.

WHAT IT CANNOT SEE
    * `import()` of a computed string; conditional `exports`; pnpm or npm hoisting (the root
      dev rule is the convention, not the install).
    * A `scripts` binary named apart from its package (`tsc` for `typescript`): an unused-dev
      WARN that is not one.
    * A plugin's optional peers.
"""
from __future__ import annotations

import json
import posixpath
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import test_runners

from codegraph._core.lang import registry
from codegraph._core.lang.typescript import tsconfig, workspace
from codegraph._core.lang.typescript.symbol_uses import Reading
from codegraph._core.lang.typescript.tests import role_of
from codegraph._core.walk import git_listed, skipped

LANGUAGE = "typescript"
RUNTIME = ("dependencies", "peerDependencies", "optionalDependencies")
_JSX_RUNTIMES = ("react-jsx", "react-jsxdev")
_JSX_FILES = (".tsx", ".jsx")
_SCRIPT_SPLIT = re.compile(r"&&|\|\||;|\|")


class Package:
    def __init__(self, name: str, d: str, raw: Dict[str, Any]):
        self.name, self.dir = name, d
        self.runtime: Dict[str, str] = {}
        self.dev: Dict[str, str] = {}
        for f in RUNTIME:
            for k, v in (raw.get(f) or {}).items() if isinstance(raw.get(f), dict) else ():
                self.runtime.setdefault(str(k), str(v))
        for k, v in (raw.get("devDependencies") or {}).items() if isinstance(raw.get("devDependencies"), dict) else ():
            self.dev.setdefault(str(k), str(v))
        got = raw.get("scripts")
        scripts: "Dict[str, Any]" = got if isinstance(got, dict) else {}
        self.script_words = {cmd.split()[0] for s in scripts.values() if isinstance(s, str)
                             for cmd in _SCRIPT_SPLIT.split(s) if cmd.split()}
        self.code: Set[str] = set()
        self.types: Set[str] = set()
        self.tests: Set[str] = set()


def _pack() -> Any:
    return registry.pack(LANGUAGE)


def _raw(repo: Path, d: str) -> Dict[str, Any]:
    try:
        doc = json.loads((repo / d / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def owner_of(spec: str) -> str:
    parts = spec.split("/")
    return "/".join(parts[:2]) if spec.startswith("@") else parts[0]


def _packages(repo: Path, ws: Any) -> "List[Package]":
    out = []
    for p in ws.packages:
        raw = _raw(repo, p.dir)
        if not p.name or (p.dir == ws.root and not (raw.get("dependencies") or raw.get("devDependencies"))):
            continue
        out.append(Package(p.name, p.dir, raw))
    return out


def _owner(rel: str, pkgs: "List[Package]") -> "Optional[Package]":
    best = None
    for p in pkgs:
        if p.dir == "." or rel.startswith(p.dir + "/"):
            if best is None or best.dir == "." or (p.dir != "." and len(p.dir) > len(best.dir)):
                best = p
    return best


def _jsx_source(configs: Any, rel: str) -> "str | None":
    for cfg in configs.governing(rel):
        jsx = str(configs.compiler_option(cfg.path, "jsx") or "").lower()
        if jsx in _JSX_RUNTIMES:
            return str(configs.compiler_option(cfg.path, "jsxImportSource") or "react")
    return None


def read(repo: Path, descriptor: Any) -> "Tuple[List[Package], List[str]]":
    """(packages, notes): every package of the workspace with what its files import."""
    from codegraph._core.lang import registry as lang_registry
    from codegraph._core.lang.typescript import resolver
    pack, book = _pack(), _book()
    ws = workspace.discover(repo)
    pkgs = _packages(repo, ws)
    opts = test_runners._repo_languages(repo).get(LANGUAGE)
    opts = opts if isinstance(opts, dict) else {}
    configs = tsconfig.Configs(repo, [ws], engine="tree-sitter")
    builtins = set(book["builtins"])
    names = {p.name for p in pkgs}
    files = [f for f in (git_listed(repo) or []) if pack.owns(f) and not skipped(Path(f).parts[:-1])]
    notes: "List[str]" = []
    with Reading(lang_registry.engine_name(descriptor, resolver.ID), repo) as reading:
        for rel in sorted(files):
            p = _owner(rel, pkgs)
            if p is None:
                continue
            try:
                text = (repo / rel).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                notes.append("%s  %s is not read (%s)" % (p.name, rel, type(e).__name__))
                continue
            imports, _refs = reading.read(rel, text)
            test = role_of(rel, opts) is not None
            specs = [(i.spec, i.type_only) for i in imports if i.spec]
            if book["implicit_jsx"] and rel.endswith(_JSX_FILES):
                src = _jsx_source(configs, rel)
                if src:
                    specs.append((src, False))
            for spec, type_only in specs:
                if spec.startswith((".", "/", "node:", "#")):
                    continue
                name = owner_of(spec)
                if name in builtins and name not in names:
                    continue
                (p.tests if test else p.types if type_only else p.code).add(name)
    return pkgs, notes


def _book() -> "Dict[str, Any]":
    return dict(_pack().pkgsync)


def judge(pkgs: "List[Package]", only: "str | None" = None) -> "Tuple[Dict[str, List[str]], List[str]]":
    """{law: rows} and warnings; `only` (a package name) keeps that package's rows."""
    red: "Dict[str, List[str]]" = {}
    warn: "List[str]" = []
    names = {p.name for p in pkgs}
    root = next((p for p in pkgs if p.dir == "."), None)
    root_dev = set(root.dev) if root is not None else set()
    used_root_dev: "Set[str]" = set()

    def add(law: str, row: str) -> None:
        red.setdefault(law, []).append(row)

    specs: "Dict[str, List[Tuple[str, str]]]" = {}
    for p in sorted(pkgs, key=lambda x: x.name):
        for dep, spec in sorted(p.runtime.items()):
            if dep in names:
                specs.setdefault(dep, []).append((p.name, spec))
        dev_ok = set(p.dev) | root_dev
        used_root_dev |= {x for x in p.tests | p.types if x in root_dev and x not in p.dev}
        used_root_dev |= {_types_of(x) for x in p.tests | p.types | p.code} & root_dev
        if only is not None and p.name != only:
            continue
        ws_code = {x for x in p.code if x in names and x != p.name}
        ws_rest = {x for x in p.types | p.tests if x in names and x != p.name}
        for x in sorted(ws_code - set(p.runtime)):
            add("missing", "%s  imports `%s` but does not declare it" % (p.name, x))
        for x in sorted(x for x in p.runtime if x in names):
            if x in ws_code or x in p.types:
                continue
            if x in ws_rest:
                add("test_only", _test_only(p.name, x))
            else:
                add("stale", "%s  declares `%s`; no edge reaches it" % (p.name, x))
        third_code = {x for x in p.code if x not in names}
        third_rest = {x for x in p.types | p.tests if x not in names} - third_code
        for x in sorted(third_code):
            if x not in p.runtime:
                add("third_missing", "%s  imports `%s` without declaring it" % (p.name, x))
        for x in sorted(third_rest):
            if x not in p.runtime and x not in dev_ok and _types_of(x) not in dev_ok:
                add("third_missing", "%s  imports `%s` without declaring it (a dev dependency of the package "
                                     "or the workspace root would do)" % (p.name, x))
        imported = p.code | p.types | p.tests
        for x in sorted(x for x in p.runtime if x not in names):
            if x in p.code or x in p.script_words or x in p.types or _typed(x) in imported:
                continue
            if x in p.tests:
                add("test_only", _test_only(p.name, x))
            else:
                add("third_stale", "%s  declares `%s`; nothing imports it" % (p.name, x))
        for x in sorted(p.dev):
            if p is root and x in used_root_dev:
                continue
            if x not in imported and x not in p.script_words and _typed(x) not in imported:
                warn.append("%s  dev dependency `%s` unused" % (p.name, x))
    for dep, got in sorted(specs.items()):
        if only is not None and only != dep and only not in {n for n, _ in got}:
            continue
        if len({s for _n, s in got}) > 1:
            add("version_conflict", "`%s` declared with differing specs: %s"
                % (dep, ", ".join("%s:%r" % g for g in sorted(got))))
    return red, warn


def _types_of(name: str) -> str:
    """`@types/<x>` for the package `x` (`@s/x` -> `@types/s__x`)."""
    return "@types/" + name.lstrip("@").replace("/", "__")


def _typed(name: str) -> str:
    """The package `@types/<x>` types (`@types/s__x` -> `@s/x`); `name` itself otherwise."""
    if not name.startswith("@types/"):
        return name
    bare = name[len("@types/"):]
    return "@" + bare.replace("__", "/") if "__" in bare else bare


def _test_only(pkg: str, dep: str) -> str:
    return ("%s  declares `%s` as a runtime dependency; only its tests import it — move it "
            "to devDependencies" % (pkg, dep))


class Side:
    """The TypeScript packages of a tree, as `check pkgsync` composes languages."""

    language = LANGUAGE

    def __init__(self, repo: Path, descriptor: Any):
        self.pkgs, self.notes = read(Path(repo), descriptor)
        self.not_applicable = dict(_book()["not_applicable"])

    def names(self) -> "List[Tuple[str, str]]":
        return [(p.name, posixpath.basename(p.dir)) for p in self.pkgs]

    def answers(self, ask: str) -> "List[str]":
        return [p.name for p in self.pkgs if ask in (p.name, posixpath.basename(p.dir), p.dir)]

    def judge(self, only: "str | None") -> "Tuple[Dict[str, List[str]], List[str]]":
        red, warn = judge(self.pkgs, only)
        return red, warn + [n for n in self.notes if only is None or n.startswith(only + "  ")]


MEASURE = Side
