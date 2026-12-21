"""The TypeScript LanguageService session the harness's semantic TypeScript verbs read.

`Session(repo)` opens the pinned compiler's service in its own bridge process
(`ts_bridge.cjs` -> `ts_ls.cjs`) over the tree git lists: every listed file (configs and
manifests are read through it), the workspace packages by name, the projects governing the
files of the pack whose engine row is this bridge's (`tsconfig.Configs`), and those files no
project governs. It runs on the `typescript` engine row whatever engine reads the snapshot:
a machine without that engine's tools refuses with its install line.

The service refuses (`AdapterRefused`, exit 3 at the verb) rather than answer from half a
tree: a tree outside a git checkout opened without `walk_outside_git` (it would read no
file), projects disagreeing on an option that decides resolution, an import of the tree
-- relative, or of a workspace package -- resolving nowhere, or a question about a file
the service does not hold or cannot read. A file git lists but the disk no longer holds
is absent. An import of a subpath a package publishes with nothing of the tree behind it yet
(`ls_open`'s `unbuilt`: a bundle not built) reads a build of that package's sources the
service cannot see: an edit (`rename`, `file_rename`, `move_symbol`, `overlay`) of a file of
that package refuses, and so do `references` to -- and a `rename` of -- a declaration the
import may read through it. A statement of its module is read by name: an export of a module
of that package under a name the import binds (any, for a namespace import), re-exports
followed into whatever package declares it (`export * from "other"`). Any other declaration
-- a member, a property, reached through the type of what the import binds -- is read by its
package: that package, one declaring an export of it, or one declaring a type a value the
import binds carries (return, parameter, property and type arguments, re-exports resolved). A reference count would come back
short, a rename leave the import naming the old one. A declaration no such import reads
misses nothing of it.

WHAT IT CANNOT SEE
    * A file git does not list (generated, ignored): absent from the service. A tree outside
      a checkout, opened with `walk_outside_git`, has no ignore rules: only the walk's
      skipped directories and `build/`/`dist/` stay out.
    * What `ts_ls.cjs` lists under its own WHAT IT CANNOT SEE.
"""
from __future__ import annotations

import contextlib
import fnmatch
import re
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

from .... import regex_bound
from ...errors import AdapterRefused
from ... import registry
from ....git import GitError, ignored_paths, ignored_tracked
from ....walk import skipped
from .. import commands, tsconfig, workspace
from . import engine

_BACKEND = "the TypeScript LanguageService backend, whatever engine reads the snapshot"


def _keyed(doc: Any, dotted: str) -> bool:
    """`doc` holds the dotted key path `dotted`, each segment a glob of the keys at its level."""
    level = [doc]
    for seg in dotted.split("."):
        level = [v for d in level if isinstance(d, dict) for k, v in d.items() if fnmatch.fnmatchcase(str(k), seg)]
    return bool(level)


def _orchestrated(path: Path, keys: "Sequence[str]") -> bool:
    """The orchestrator file at `path` declares a build under one of `keys`; one that does not
    parse counts (the safe side: its package's files may be a build's)."""
    import yaml_io
    try:
        text = path.read_text(encoding="utf-8")
        doc = tsconfig.read_jsonc(text) if path.suffix == ".json" else yaml_io.safe_load(text)
    except (OSError, ValueError, yaml_io.YAMLError):
        return True
    return any(_keyed(doc, k) for k in keys)


def _config_builds(path: Path, patterns: "Sequence[str]") -> bool:
    """The config at `path` declares a build (one of `patterns` matches its text); one that
    cannot be read, or a pattern that runs out of time on it, may (the safe side)."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return True
    budget = regex_bound.ScanBudget()
    try:
        return any(regex_bound.bounded_search(regex_bound.compile_bounded(p), text, budget) for p in patterns)
    except (TimeoutError, regex_bound.PatternBudgetExceeded, regex_bound.regex.error):
        return True


def signals(repo: Path, pkg: Any, files: "Sequence[str]", packages: "Sequence[Any]" = (),
            into: "dict[str, dict[str, str]] | None" = None) -> "dict[str, str]":
    """The rows of the pack's `languageservice.build_signals` table `pkg` matches by itself
    (`scripts:<glob>`, `configs:<glob>`, `manifest_keys:<key>`, `orchestrators:<file>`), each
    to what it writes: `own` (its own package) or `below` (a package under it too). A script
    is read by its command (`commands.reach`: one writing nothing is no row); what it runs in
    another package (`turbo run build`, `pnpm -C packages/kit build`) is that package's, added
    to `into[dir]` as `run:<dir>:<glob>`. A config with `builds_when` is read by its text (one
    declaring no build is no row); a row in `own_only` writes `own` at most."""
    book = pack().languageservice["build_signals"]
    own_only, when = set(book["own_only"]), book["builds_when"]
    pre = "" if pkg.dir == "." else pkg.dir + "/"
    top = {f[len(pre):] for f in files if f.startswith(pre) and "/" not in f[len(pre):]}
    out: "dict[str, str]" = {}
    for g in book["scripts"]:
        level = "none"
        for k in (k for k in pkg.scripts if fnmatch.fnmatchcase(k, g)):
            got, elsewhere = commands.reach(pkg, k, book["commands"], packages)
            level = max(level, got, key=commands.LEVELS.index)
            for d, lv in elsewhere.items():
                if into is not None:
                    rows = into.setdefault(d, {})
                    row = "run:%s:%s" % (pkg.dir, g)
                    rows[row] = max(rows.get(row, "none"), lv, key=commands.LEVELS.index)
        if level != "none":
            out["scripts:" + g] = level
    for g in book["configs"]:
        hit = [f for f in sorted(top) if fnmatch.fnmatchcase(f, g)]
        if hit and ("configs:" + g not in when or any(_config_builds(repo / (pre + f), when["configs:" + g])
                                                       for f in hit)):
            out["configs:" + g] = "below"
    out.update(("manifest_keys:" + k, "below") for k in book["manifest_keys"] if _keyed(pkg.raw, k))
    out.update(("orchestrators:" + f, "below") for f, row in book["orchestrators"].items()
               if f in top and _orchestrated(repo / (pre + f), row["keys"]))
    return {r: "own" if r in own_only else v for r, v in out.items()}


def builds(repo: Path, packages: "Sequence[Any]", files: "Sequence[str]") -> "list[str]":
    """The directories of `packages` that build: one matching a row of the build-signal table
    -- by itself, or by a script of another package run in it (a root `turbo run build` reads
    each package's own `build`: one running `vite build` builds) -- or lying under one
    matching a row that writes below it, up to the workspace root (a root `build: rollup -c`
    builds every package below it; a root `prepare: husky` or a vitest-only vite config builds
    none). A tsconfig is none: `tsc` writes only its own outputs, into its
    `outDir`/`declarationDir` or beside its sources."""
    into: "dict[str, dict[str, str]]" = {}
    rows = {p.dir: signals(repo, p, files, packages, into) for p in packages}
    for d, extra in into.items():
        if d in rows:
            rows[d].update(extra)
    passes = {d for d, r in rows.items() if "below" in r.values()}
    below = lambda d, a: a == "." or d.startswith(a + "/")  # noqa: E731
    return sorted(d for d, r in rows.items() if r or any(below(d, a) for a in passes if a != d))


def pack() -> Any:
    """The pack whose engine row is this bridge's."""
    row = engine._engine_row()
    return next(p for p in registry.packs() if row in p.engines)


class Session:
    """One service over `repo`; use as a context manager. `opened` is `ls_open`'s answer."""

    def __init__(self, repo: Path, timeout: float = engine.TIMEOUT, *, walk_outside_git: bool = False):
        self.repo, self.timeout, self.walk_outside_git = Path(repo), timeout, walk_outside_git
        self._stack = contextlib.ExitStack()
        self._bridge: "engine.Bridge | None" = None
        self.opened: "dict[str, Any]" = {}
        self.files: "list[str]" = []
        #: the tree is no git checkout and was walked (`walk_outside_git`)
        self.walked = False
        #: the listed files the service's program reads (`ls_open`'s `held`)
        self.held: "set[str]" = set()
        #: the workspace packages' directories
        self.packages: "list[str]" = []

    def _listed(self) -> "list[str]":
        """What git lists and the disk holds; outside a checkout, with `walk_outside_git`,
        every file but the walk's skipped directories and the pack's `output_dirs`."""
        from ....walk import git_listed, walk_files
        listed = git_listed(self.repo)
        if listed is not None:
            return [f for f in listed if (self.repo / f).is_file()]
        if not self.walk_outside_git:
            raise AdapterRefused("%s is not a git checkout (or git cannot list it): the TypeScript service "
                                 "reads the files git lists, and would read none" % self.repo)
        self.walked = True
        rels = (p.relative_to(self.repo).as_posix() for p in walk_files(self.repo, ["*"]))
        out = set(pack().languageservice.get("output_dirs", ()))
        return [r for r in rels if not out & set(r.split("/")[:-1])]

    def request(self) -> "dict[str, Any]":
        """The `ls_open` request for the tree as it stands."""
        owner = pack()
        files = sorted(f for f in self._listed() if not skipped(PurePosixPath(f).parts[:-1]))
        self.files = files
        ws = workspace.discover(self.repo)
        self.packages = sorted(p.dir for p in ws.packages)
        configs = tsconfig.Configs(self.repo, [ws], engine="tree-sitter")
        projects: "dict[str, None]" = {}
        loose = []
        for f in (f for f in files if owner.owns(f)):
            gov = configs.governing(f)
            projects.update((c.path, None) for c in gov)
            if not gov:
                loose.append(f)
        ls = owner.languageservice
        return {"op": "ls_open", "root": str(self.repo.resolve()), "files": files,
                "workspaces": {name: p.dir for name, p in ws.by_name().items()},
                "package_exports": {name: p.exports for name, p in ws.by_name().items() if p.exports is not None},
                "ignored": ignored_tracked(self.repo),
                "builds": builds(self.repo, ws.packages, files),
                "projects": sorted(projects), "loose": loose,
                "group_options": list(ls.get("group_options", ())),
                "jsx_options": list(ls.get("jsx_options", ())), "jsx_files": list(ls.get("jsx_files", ())),
                "mock_calls": list(ls.get("mock_calls", ())), "packages": self.packages,
                "code_suffixes": list(owner.suffixes())}

    def __enter__(self) -> "Session":
        req = self.request()
        try:
            self._bridge = self._stack.enter_context(engine.open_bridge(self.repo, timeout=self.timeout))
            ans = self._bridge.call(req, "ls_open")
        except AdapterRefused as e:
            self._stack.close()
            raise AdapterRefused("%s (%s)" % (e, _BACKEND)) from None
        except BaseException:
            self._stack.close()
            raise
        if ans.get("refused"):
            self._stack.close()
            raise AdapterRefused("the TypeScript service cannot read this tree: %s" % ans["refused"]["reason"])
        if ans.get("outside"):
            self._stack.close()
            raise AdapterRefused("the TypeScript service leaves out files this tree lists, so a refactor would "
                                 "not see them: %s" % ", ".join(ans["outside"][:10]))
        if ans.get("unresolved"):
            self._stack.close()
            raise AdapterRefused(
                "the TypeScript service cannot read this tree whole -- these imports of the tree resolve "
                "nowhere: %s" % "; ".join("%s:%d %s" % (u["file"], u["line"], u["spec"]) for u in ans["unresolved"]))
        self.opened = ans
        self.held = set(ans.get("held") or ())
        return self

    @property
    def resolutions(self) -> "list[str]":
        """The module resolutions the projects' programs run under, as the compiler derives
        each (a mode it defaults when none is declared): `bundler`, `node10`, ..."""
        return list(self.opened.get("resolutions") or ())

    def blind_spots(self, sources: "Sequence[str]", names: "Sequence[str] | None" = None) -> "list[dict]":
        """`{path, line, kind, detail}` an edit of `sources` (files or directories) cannot keep
        right: a build output git tracks, or a declaration file beside its source, built from
        one of them -- `built-output`; in one of them, an import no listed file answers --
        `loose-import`; and a code file whose suffix is in another case whose text mentions
        one of `names`, what the edit changes (the renamed or moved symbol, the moved file's
        name without its suffix; None: each of `sources`' names): no compiler reads it, so
        whether it still names the old one is unknown -- `unread-code`."""
        a = self.opened
        hit = _under(sources)
        stems = set(names) if names is not None else {stem(p) for p in sources}
        stems -= {""}
        out = [{"path": b["path"], "line": 0, "kind": "built-output",
                "detail": "built from %s: left as it was" % b["source"]}
               for b in a.get("built", ()) if hit(b["source"]) and not hit(b["path"])]
        out += [{"path": u["file"], "line": u["line"], "kind": "loose-import",
                 "detail": "%s resolves nowhere" % u["spec"]} for u in a.get("loose_unresolved", ()) if hit(u["file"])]
        out += [{"path": f, "line": 0, "kind": "unread-code", "detail": "no compiler reads this suffix"}
                for f in a.get("unread", ()) if _mentions(self.repo / f, stems)]
        return out

    def __exit__(self, *exc: Any) -> None:
        self._stack.close()

    def _unbuilt(self, paths: "Sequence[str]", what: str) -> None:
        """Refuses `what` on `paths` when one is in a package an `unbuilt` import reads."""
        hit = {_package_of(self.packages, p) for p in paths}
        rows = [u for u in self.opened.get("unbuilt", ()) if u["package"] in hit]
        if rows:
            raise AdapterRefused(
                "%s a package these imports read through a build the TypeScript service does not read (a "
                "published subpath with no file of the tree behind it): %s"
                % (what, "; ".join("%s:%d %s" % (u["file"], u["line"], u["spec"]) for u in rows)))

    def _edits(self, paths: "Sequence[str]") -> None:
        self._unbuilt(paths, "the edit changes")

    def _read_unbuilt(self, file: str, line: int, name: str, what: str, *, end: "int | None" = None,
                      col: "int | None" = None) -> None:
        """Refuses `what` when an `unbuilt` import may read the declaration of `name` there."""
        if not self.opened.get("unbuilt"):
            return
        ans = self._ask({"op": "unbuilt_of", "file": file, "line": line, "end": end or line, "col": col, "name": name},
                        "unbuilt_of %s:%d %s" % (file, line, name))
        if "refused" in ans:
            raise AdapterRefused("the TypeScript service: %s" % ans["refused"])
        if ans["rows"]:
            raise AdapterRefused(
                "%s %s, which these imports may read through a build the TypeScript service does not read (a "
                "published subpath with no file of the tree behind it): %s"
                % (what, name, "; ".join("%s:%d %s" % (u["file"], u["line"], u["spec"]) for u in ans["rows"])))

    def _ask(self, req: dict, what: str) -> dict:
        assert self._bridge is not None, "Session used outside its `with`"
        ans = self._bridge.call(req, what)
        self._stats = ans.get("stats") or {}
        return ans

    def references(self, file: str, line: int, name: str, end: "int | None" = None) -> "list[dict]":
        """Every reference to the declaration of `name` on `file:line` (or, given `end`, the
        first naming it within `line..end` -- a decorated or wrapped declaration)."""
        self._read_unbuilt(file, line, name, "the references would miss every one through an import of", end=end)
        ans = self._ask({"op": "references", "file": file, "line": line, "end": end or line, "name": name},
                        "references %s:%d %s" % (file, line, name))
        if "refused" in ans:
            raise AdapterRefused("the TypeScript service: %s" % ans["refused"])
        return ans["refs"]

    def classify(self, file: str, offsets: "Sequence[int]") -> "list[dict]":
        """{kind, enclosing} at each UTF-8 byte offset of `file`."""
        return self._ask({"op": "classify", "file": file, "offsets": list(offsets)}, "classify %s" % file)["hits"]

    def check_name(self, name: str) -> "dict[str, bool]":
        """`{identifier, reserved}`: whether the compiler reads `name` as an identifier, and as
        a reserved word."""
        return self._ask({"op": "check_name", "name": name}, "check_name %s" % name)

    def declarations(self, name: str, in_file: "str | None" = None, line: "int | None" = None) -> "list[dict]":
        """`{file, line, kind, container}` of every declaration named `name` the compiler sees."""
        return self._ask({"op": "declarations", "name": name, "in": in_file, "line": line},
                         "declarations %s" % name)["decls"]

    def rename(self, file: str, line: int, name: str, new: str, *, keep_public: bool = False,
               col: "int | None" = None) -> "dict[str, Any]":
        """The rename of `name` declared on `file:line` (or at `col`) to `new`, applied onto the
        session's overlay: `{files: [{path, renamed, text}], scanned}` or `{refused: [...]}`;
        a position the compiler cannot rename raises `AdapterRefused`."""
        self._read_unbuilt(file, line, name, "the rename would leave the old name in every import of", col=col)
        ans = self._ask({"op": "rename", "file": file, "line": line, "name": name, "new": new,
                         "keep_public": keep_public, "col": col}, "rename %s:%d %s" % (file, line, name))
        if "cannot" in ans:
            raise AdapterRefused("the TypeScript service cannot rename %s at %s:%d: %s"
                                 % (name, file, line, ans["cannot"]))
        self._edits([f["path"] for f in ans.get("files") or ()])
        return ans

    def diagnostics(self) -> "list[dict]":
        """`{project, file, code, message}` of every error, each project read by its own program."""
        return self._ask({"op": "diagnostics"}, "diagnostics")["diagnostics"]

    def residuals(self, decl_file: str, name: str) -> "list[dict]":
        """`{path, line, kind, detail}` the rename of `name` declared in `decl_file` left behind."""
        return self._ask({"op": "residuals", "decl_file": decl_file, "name": name}, "residuals %s" % name)["residuals"]

    def file_rename(self, pairs: "Sequence[tuple[str, str]]") -> "dict[str, Any]":
        """Each `(src, dst)` (a file or a directory) moved with the compiler's edits, applied onto
        the overlay: `{files: [{path, edits, text}], moved, residuals, scanned}` or `{refused}`."""
        ans = self._ask({"op": "file_rename", "pairs": [list(p) for p in pairs]}, "file_rename")
        self._edits([f["path"] for f in ans.get("files") or ()] + [x for p in pairs for x in p])
        return ans

    def move_symbol(self, src: str, name: str, dst: str) -> "dict[str, Any]":
        """The compiler's move of `name`'s top-level statement from `src` to `dst`, re-exported
        from `src`, applied onto the overlay: `{files: [{path, new, text}], bridged, notes,
        residuals}` or `{refused}`; a statement the compiler will not move raises
        `AdapterRefused`."""
        ans = self._ask({"op": "move_symbol", "src": src, "name": name, "dst": dst}, "move_symbol %s" % name)
        if "cannot" in ans:
            raise AdapterRefused("the TypeScript service cannot move %s from %s: %s" % (name, src, ans["cannot"]))
        self._edits([src, dst] + [f["path"] for f in ans.get("files") or ()])
        return ans

    def exports_of(self, file: str) -> "list[str]":
        """The names `file` exports, re-exports followed."""
        return self._ask({"op": "exports_of", "file": file}, "exports_of %s" % file)["names"]

    def blocks(self, file: str) -> "dict[str, list[dict]]":
        """`{blocks, imports}` of `file`: its top-level statements (lines, names, the file's
        names each reads) and its imports (where each lands, what it binds)."""
        ans = self._ask({"op": "blocks", "file": file}, "blocks %s" % file)
        return {"blocks": ans["blocks"], "imports": ans["imports"]}

    def export_surface(self, entries: "Sequence[dict]") -> "list[dict]":
        """Per `{key, leaves}`: `{key, file, symbols}` -- the exports of the first leaf the tree
        holds or a project builds that is a module, a script (a CDN's UMD bundle) skipped (`file`
        None: none)."""
        return self._ask({"op": "export_surface", "entries": list(entries)}, "export_surface")["entries"]

    def sources_of(self, leaves: "Sequence[str]") -> "list[list[str] | None]":
        """The files a move must leave in place for each package leaf: the source a build
        config builds it from (`dist/x.js` -> `src/x.ts`, committed or not; a `*` leaf, every
        source whose output it matches), else the leaf a project owns, its `.ts` twin, or a
        listed file no build writes (hand-written); [] for one naming no code (an asset, a
        directory, no suffix) or a code file the tree lacks that nothing would write; None for
        a code leaf whose source is unknown -- where a build writes: under an `outDir`,
        matched by an ignore rule of the repo, mirroring a source under another directory of
        its package (`lib/x.js` for `src/x.ts`), or, in a package that `builds`, anywhere
        outside the directories holding its project sources."""
        try:
            ignored = ignored_paths(self.repo, leaves)
        except GitError as e:
            raise AdapterRefused("which package entries an ignore rule matches is unknown: %s" % e) from None
        return self._ask({"op": "sources_of", "leaves": list(leaves), "ignored": ignored}, "sources_of")["sources"]

    def overlay(self, files: "dict[str, str | None]") -> None:
        """Texts the service reads in place of the tree's (None: the file is gone)."""
        self._edits(list(files))
        self._ask({"op": "overlay", "files": files}, "overlay")

    def reset(self) -> None:
        """Drop the overlay: the service reads the tree as it stands again."""
        self._ask({"op": "reset"}, "reset")

    def stats(self) -> "dict[str, int]":
        return dict(getattr(self, "_stats", None) or self.opened.get("stats") or {})


def _mentions(path: Path, stems: "set[str]") -> bool:
    """`path`'s text holds one of `stems`; a file that cannot be read may hold any."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return bool(stems)
    return any(s in text for s in stems)


def stem(path: str) -> str:
    """The file or directory name of `path` without its code suffix."""
    return _CODE_SUFFIX.sub("", PurePosixPath(path.rstrip("/")).name)


def _package_of(packages: "Sequence[str]", rel: str) -> str:
    """The workspace package directory holding `rel` (the longest; "." the root)."""
    return max((d for d in packages if d == "." or rel == d or rel.startswith(d + "/")), key=len, default=".")


def _under(paths: "Sequence[str]") -> "Any":
    roots = [p.rstrip("/") for p in paths]
    return lambda f: any(f == r or f.startswith(r + "/") for r in roots)


_CODE_SUFFIX = re.compile(r"\.(d\.ts|tsx?|mts|cts|jsx?|mjs|cjs)$")


def _at_path(text: str, old: str, new: str) -> str:
    """`old` replaced where it is a whole path or a directory of one: `src/a` is no part of
    `src/alpha`, `src/a.test.ts` or `x/src/a`."""
    return re.sub(r"(?<![\w./-])%s(?![\w-]|\.\w)" % re.escape(old), lambda _: new, text)


def _moved(text: str, moves: "Sequence[tuple[str, str]]") -> str:
    for old, new in moves:
        text = _at_path(text, old, new)
        o, n = _CODE_SUFFIX.sub("", old), _CODE_SUFFIX.sub("", new)
        if o != old:
            text = _at_path(text, o, n)
    return text


def new_errors(before: "Sequence[dict]", after: "Sequence[dict]",
               moves: "Sequence[tuple[str, str]]" = ()) -> "list[dict]":
    """The errors `after` holds more of than `before`, keyed `(project, code, message)` as a
    multiset -- every code counted, none skipped. The paths `moves` relocates (old -> new,
    and each without its code suffix) are rewritten on the BEFORE side first, so an error a
    moved file already had moves with it. Each new key is reported once per extra count,
    as the first `after` row holding it.

    WHAT IT CANNOT SEE: a new error identical in (project, code, message) to an old one that
    the same edit removed elsewhere -- the two cancel. A changed `file` alone is no new key."""
    def key(r: dict, mv: "Sequence[tuple[str, str]]") -> "tuple[str, int, str]":
        return (_moved(r["project"], mv), int(r["code"]), _moved(r["message"], mv))
    was = Counter(key(r, moves) for r in before)
    now = Counter(key(r, ()) for r in after)
    first: "dict[tuple[str, int, str], dict]" = {}
    for r in after:
        first.setdefault(key(r, ()), r)
    return [first[k] for k in sorted(now) for _ in range(now[k] - was.get(k, 0)) if now[k] > was.get(k, 0)]
