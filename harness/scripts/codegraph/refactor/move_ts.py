"""`hs-code refactor move` on TypeScript: files and top-level declarations moved through the compiler.

    hs-code refactor move --flat --move SRC=DST [--move SRC=DST ...]   a file or a directory
    hs-code refactor move --symbol --name NAME --from FILE --to FILE

The pinned TypeScript LanguageService (`languageservice.Session`) computes the edits on the
tree as it stands; nothing is written unless the whole move clears the safety net:

    * refused before the compiler is asked (exit 3, reasons from the book's
      `languageservice.move_refusals`): a move across workspace packages (`cross_package`);
      SRC, or a file under it, named by a package's `exports`/`typesVersions`/`bin`, or an entry field (`languageservice.entry_fields`: `module`, `browser`, ...) -- a
      leaf naming build output (`./dist/x.js`) read as the source a project builds it
      from (`exports_target`) or by a non-wildcard tsconfig `paths` target (`paths_target`)
      -- the move would change a public import that no edit here can keep; any move in a
      package one of whose entries has no known source (`exports_unmapped`);
    * as for Python: SRC == DST, SRC git does not track, DST already there -- refused (rc 1);
      a JavaScript file's declaration file beside it (`x.js` + `x.d.ts`) moves with it, as
      one more pair, when DST is JavaScript too; when DST is TypeScript the declaration
      stays and is listed (`stale-declaration`): the source now types itself;
    * file moves: an edit turning a non-relative specifier into another (`public_specifier`);
      an import of an edited, moved or importing file landing anywhere but where it landed,
      moved along; an error key `(project, code, message)` the move adds to a project's own
      program, the moved paths relocated on the old side -- refused (rc 1);
    * symbol moves: the compiler's "Move to file" of the declaration's top-level statement,
      only where the compiler offers it (else exit 3; a default export too), DST must not
      already bind the name, and the exported names it declares stay importable from SRC
      through a re-export left there (`export type` for a type-only declaration) -- recorded
      as debt for `refactor shim-debt`; any new error key refuses.

Same payload keys as the Python `--flat`/`--symbol`, plus `blind_spots`: what the compiler's
edits do not reach (`mock-path`: a mock call still naming a moved path; `bridge-cycle`: DST
importing SRC back through the re-export; `Session.blind_spots` of the moved and edited files).

WHAT IT CANNOT SEE
    * `exports`/`paths` are never edited (refused instead); a wildcard `exports` subpath
      matching SRC, as written or through the outputs a project builds, refuses too.
    * Which file a bundler builds an entry from. What is read: the build-signal table
      (`harness/data/hs-code-languages.yaml`, `languageservice.build_signals`: `scripts`
      keys, config file names at a package's root, manifest keys, an orchestrator's file and
      the key declaring a build in it), its tsconfigs' outputs and `outDir`/`declarationDir`,
      and the tree's `.gitignore` files (never the machine's excludes or the clone's
      `.git/info/exclude`; an uncommitted one is read, as `git status` reads it). A script row
      is read by its command (`build_signals.commands`, `commands.reach`), word by word as
      the shell splits it: `none` or `own` only where every word is accounted for. `husky`
      writes nothing; `storybook build`, `tsc` write into their own package; any tool the
      table does not name (`node scripts/build-all.mjs`, `vite build`), a command the reader
      cannot follow (`$(...)`, a here-document), a write outside the package may write
      anywhere below it. A runner or a manager's `cwd`/`each`/`select` flag (`turbo run
      build`, `pnpm -r build`, `pnpm -C packages/kit build`) runs each package's own script:
      what that writes is that package's (`pre`/`post` scripts read with it). A vite config is
      a build only where its text declares one (`build:`, `lib:`, `outDir`, `rollupOptions`,
      quoted or not), merges another (`mergeConfig`) or imports a file of the tree (vitest
      reads the same file). A package
      BUILDS when it matches a row, or a package above it up to the workspace root matches a
      row writing below it: a root `build: rollup -c` or a root `prepare: node build-all.mjs`
      builds every package; a root `prepare: husky`, a vitest-only vite config, a root turbo
      pipeline or Nx target build none below. A code entry no build config maps back has an unknown source,
      and freezes its package, where a build writes or would: under an `outDir`/
      `declarationDir`, matched by an ignore rule, mirroring a project source of the package
      under another directory (`dist/x.js`, `lib/x.js` or `dist/src/x.js` for `src/x.ts`,
      `index.js` at the top for `src/index.ts`), or -- in a package that builds -- at its top
      level, in a directory holding no project source (`dist/`, `config/`), or not in the
      tree at all. Any other is its own source, listed or not: `config/preset.js` or
      `bin/cli.js` where nothing in the package's ancestry builds, `"main": "index.js"` left
      by `npm init` with no file and no build (nothing to keep).
      The costs, both on the safe side: a hand-written file mirroring a source freezes its
      package (`lib/x.js` beside `src/x.ts`; `eslint/index.js` in a package holding
      `src/index.ts`); so does every hand-written file at the top of, or in a source-less
      directory of, a package whose ancestry builds (a monorepo whose root has a `build`).
      A tool the command table does not name reads as one writing below: a root
      `build-storybook: storybook-x build` freezes every package (add its `tools` row).
      Not seen: a build tool with no row in the table -- its output reads as hand-written,
      so a move of what it builds from goes through; adding its row is the extension point.
      A build behind a `scripts` key no row names (`gen`, `dist`) is not seen either, nor
      `files: ["dist"]` (what a package publishes, not what builds it), nor a path a
      command builds at run time (`$DIR`), nor what a command-table tool's own config file
      tells it to write. A `*`
      entry matching nothing yet under an `outDir`, or in a directory the tree holds,
      freezes nothing.
    * `vi.mock`/`jest.mock` paths stay as written (listed); `import()` by a computed string,
      `L["name"]` and `export *` rely on the re-export.
    * The load order of the re-export cycle (TDZ) is not simulated; indent, line ending and
      quote are read off SRC, never `.editorconfig` or a formatter config.
    * The error-key limits of `languageservice.new_errors`.
"""
from __future__ import annotations

import argparse
import contextlib
import fnmatch
import json
import posixpath
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Tuple

import hs_family

from . import moveflat, owners_converge, safe_write, shim_debt
from codegraph._core.git import GitError, run_git
from codegraph._core.lang.errors import AdapterRefused
from codegraph._core.lang.typescript import pkgjson, tsconfig, workspace
from codegraph._core.lang.typescript.node import languageservice

#: the declaration file an importer of a JavaScript file reads its types from
_TYPED_BY = {".js": ".d.ts", ".jsx": ".d.ts", ".mjs": ".d.mts", ".cjs": ".d.cts"}
#: the suffixes of a source that carries its own types
_TYPES_ITSELF = (".ts", ".tsx", ".mts", ".cts")

_PY_ONLY = (("package", "--package"), ("root", "--root"), ("tests", "--tests"), ("converge", "--converge"),
            ("allow_dangling", "--allow-dangling"))


def _flags(args: argparse.Namespace) -> None:
    if args.module:
        raise hs_family.UsageError("--module moves a module inside a dotted Python package; a TypeScript file "
                                   "moves with --flat")
    given = [flag for attr, flag in _PY_ONLY if getattr(args, attr)]
    if args.max_rounds != owners_converge.DEFAULT_MAX_ROUNDS:
        given.append("--max-rounds")
    if given:
        raise hs_family.UsageError("%s: not read on a TypeScript move" % ", ".join(given))


def _leaves(node: Any, key: str) -> Iterator[Tuple[str, str]]:
    if isinstance(node, str):
        yield key, node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _leaves(v, k if k.startswith(".") else key)
    elif isinstance(node, list):
        for v in node:
            yield from _leaves(v, key)


#: the module resolutions that read `typesVersions` of a package whose `exports` they read
#: too -- none: `bundler`/`node16`/`nodenext` read `exports` alone, `classic` neither
_TV_BESIDE_EXPORTS = ("node10",)


def _types_versions(p: Any) -> "List[Tuple[str, str, str]]":
    """(`typesVersions`, subpath, target) of every range's every target."""
    tv = p.typesVersions
    out = []
    for table in tv.values() if isinstance(tv, dict) else ():
        for key, targets in table.items() if isinstance(table, dict) else ():
            for t in targets if isinstance(targets, list) else [targets]:
                if isinstance(t, str):
                    out.append(("typesVersions", "./" + key, t))
    return out


def _covers(src: str, target: str, suffixes: "Tuple[str, ...]") -> bool:
    """`target` (a path, a `*` pattern, a path written without its suffix) is SRC or a file under it."""
    if "*" in target:
        return fnmatch.fnmatchcase(src, target) or target.startswith(src + "/")
    return target == src or target.startswith(src + "/") or any(target + x == src for x in suffixes)


def _public(repo: Path, ws: workspace.WorkspaceMap,
            session: "Callable[[], languageservice.Session]") -> Iterator[Tuple[str, str, str]]:
    """(`exports_target`|`exports_unmapped`|`paths_target`, where, target) for every public
    door of the tree, the ones read as written first, so a move they refuse opens no service.
    Then each package leaf as the sources a project builds it from -- `./dist/x.js` built and
    committed, ignored, or not built at all; a `*` leaf, every source whose output it matches.
    A code leaf whose source is unknown (`Session.sources_of` None) names its package's dir as
    `exports_unmapped` unless another leaf of the same entry (`types` beside `import`/`require`;
    `main`/`types` are the `.` entry) maps back. A `typesVersions` target is a door of the
    subpath it is keyed by, in every version range -- of a package with `exports`, only where
    a project's program resolves by a mode that reads both (`node10`): the compiler reads
    `exports` alone under `bundler`/`node16`/`nodenext`, so there it publishes nothing."""
    fields = list(languageservice.pack().languageservice["entry_fields"])

    def door(p: Any, where: str, entry: str, leaf: str) -> "Tuple[str, str, str, str]":
        return ("%s `%s`" % (pkgjson.manifest(p.dir), where), posixpath.normpath(posixpath.join(p.dir, leaf)), p.dir,
                entry)
    doors = [door(p, where, entry, leaf)
             for p in ws.packages
             for where, entry, leaf in [(key, key, leaf) for key, leaf in _leaves(p.exports, ".")]
             + [(k, ".", v) for k, v in pkgjson.entries(p, fields)]
             + [("bin" if len(p.bin) == 1 and isinstance(p.raw.get("bin"), str) else "bin.%s" % cmd,
                 "bin:" + cmd, v) for cmd, v in p.bin]
             + (_types_versions(p) if p.exports is None else [])]
    for where, target, _home, _entry in doors:
        yield "exports_target", where, target
    beside = [door(p, *tv) for p in ws.packages if p.exports is not None for tv in _types_versions(p)]
    if beside and set(session().resolutions) & set(_TV_BESIDE_EXPORTS):
        for where, target, _home, _entry in beside:
            yield "exports_target", where, target
        doors += beside
    for rel in tsconfig.Configs(repo, [ws], engine="tree-sitter").inputs():
        try:
            options = tsconfig.read_jsonc((repo / rel).read_text(encoding="utf-8")).get("compilerOptions") or {}
        except (OSError, ValueError, AttributeError):
            continue
        base = posixpath.normpath(posixpath.join(posixpath.dirname(rel), options.get("baseUrl") or "."))
        for alias, targets in (options.get("paths") or {}).items():
            for t in targets if isinstance(targets, list) else ():
                if isinstance(t, str) and "*" not in t:
                    yield "paths_target", "%s `%s`" % (rel, alias), posixpath.normpath(posixpath.join(base, t))
    leaves = sorted({t for _, t, _h, _e in doors})
    if not leaves:
        return
    source = dict(zip(leaves, session().sources_of(leaves)))
    mapped = {(h, e) for _, t, h, e in doors if source[t]}
    for where, target, home, entry in doors:
        if source[target] is None and (home, entry) not in mapped:
            yield "exports_unmapped", "%s (%s)" % (where, target), home
        for src in source[target] or ():
            if src != target:
                yield "exports_target", where, src


def _refusal(repo: Path, ws: workspace.WorkspaceMap, reasons: Dict[str, str], src: str, dst: str,
             flat: bool, session: "Callable[[], languageservice.Session]") -> "str | None":
    a, b = ws.owner(src), ws.owner(dst)
    if (a.dir if a else ".") != (b.dir if b else "."):
        name = lambda p: (p.name or p.dir) if p else "the repo root"  # noqa: E731
        return "%s: %s -> %s" % (reasons["cross_package"], name(a), name(b))
    if flat:
        for key, where, target in _public(repo, ws, session):
            if key == "exports_unmapped" and (a.dir if a else ".") == target:
                return "%s: %s" % (reasons[key], where)
            if key != "exports_unmapped" and _covers(src, target, languageservice.pack().suffixes()):
                return "%s: %s names %s" % (reasons[key], where, target)
    return None


def _utf8(repo: Path, paths: List[str]) -> List[Dict[str, str]]:
    bad = []
    for rel in paths:
        try:
            (repo / rel).read_bytes().decode("utf-8")
        except UnicodeDecodeError as e:
            bad.append({"path": rel, "why": "not UTF-8 (byte %d): nothing is written" % e.start})
        except FileNotFoundError:
            pass
    return bad


def _why(rows: List[dict], reasons: Dict[str, str]) -> List[str]:
    return ["%s: %s" % (r["path"], "%s: %s" % (reasons[r["key"]], r["why"]) if r.get("key") else r["why"])
            for r in rows]


def _delta(s: languageservice.Session, before: List[dict], moves: "List[Tuple[str, str]]") -> List[str]:
    return ["%s: TS%d %s" % (r["file"], r["code"], r["message"])
            for r in languageservice.new_errors(before, s.diagnostics(), moves)]


def _flat_moves(repo: Path, args: argparse.Namespace, ws: workspace.WorkspaceMap,
                reasons: Dict[str, str], session: "Callable[[], languageservice.Session]",
                ) -> "Tuple[List[moveflat.FlatMove], List[dict]]":
    """The moves, each refused by the Python rules or not, and the `stale-declaration` blind
    spots they leave; a request refusal raises."""
    from .move import _parse_pairs
    from .errors import RefactorError
    try:
        pairs = {moveflat._rel(repo, k): moveflat._rel(repo, v) for k, v in _parse_pairs(args.move, "=", "SRC=DST").items()}
        tracked = set(moveflat.tracked(repo))
    except RefactorError as e:
        raise hs_family.UsageError(str(e)) from e
    if not pairs:
        raise hs_family.UsageError("--flat needs at least one --move SRC=DST")
    stale = []
    for src, dst in list(pairs.items()):
        a, b = posixpath.splitext(src), posixpath.splitext(dst)
        typed = a[0] + _TYPED_BY.get(a[1], "\0")
        if typed not in tracked or typed in pairs:
            continue
        if b[1] in _TYPED_BY:
            pairs[typed] = b[0] + _TYPED_BY[b[1]]
        elif b[1] in _TYPES_ITSELF:
            stale.append({"path": typed, "line": 0, "kind": "stale-declaration",
                          "detail": "typed %s, now %s, which types itself: left as it was" % (src, dst)})
    moves = [moveflat.FlatMove(src, dst) for src, dst in pairs.items()]
    for m in moves:
        if m.src == m.dst:
            m.status, m.reason = "refused", "source and destination are the same path"
        elif m.src not in tracked and not any(t.startswith(m.src + "/") for t in tracked):
            m.status, m.reason = "refused", "git does not track the source"
        elif (repo / m.dst).exists() or m.dst in tracked:
            m.status, m.reason = "refused", "%s already exists" % m.dst
    if any(m.status == "refused" for m in moves):
        return moves, stale
    for m in moves:
        why = _refusal(repo, ws, reasons, m.src, m.dst, flat=True, session=session)
        if why:
            raise hs_family.RefusedError("refactor move: %s -> %s: %s" % (m.src, m.dst, why))
    return moves, stale


def _flat(s: "languageservice.Session | None", repo: Path, apply: bool, moves: List[moveflat.FlatMove],
          reasons: Dict[str, str], stale: "List[dict]") -> Dict[str, Any]:
    from .move import _old_mentions
    got: Dict[str, Any] = {"files": [], "moved": [], "residuals": []}
    if s is not None:
        before = s.diagnostics()
        try:
            got = s.file_rename([(m.src, m.dst) for m in moves])
            why = _why(got["refused"], reasons) if got.get("refused") else \
                _delta(s, before, [tuple(x) for x in got["moved"]])
        finally:
            s.reset()
        if not why:
            moved = dict(got["moved"])
            why = ["%s: %s" % (r["path"], r["why"]) for r in _utf8(repo, [f["path"] for f in got["files"]])
                   or safe_write.blocked(repo, [f["path"] for f in got["files"]]
                                         + [moved.get(f["path"], f["path"]) for f in got["files"]]
                                         + [m.dst for m in moves])]
        if why:
            got = {"files": [], "moved": [], "residuals": []}
            for m in moves:
                m.status, m.reason = "refused", "; ".join(why)
    texts = {f["path"]: f["text"] for f in got["files"]}
    if s is not None and got["files"] + got["moved"]:
        got["residuals"] = got["residuals"] + s.blind_spots(sorted(texts) + [m.src for m in moves],
                                                              names=[languageservice.stem(m.src) for m in moves]) + stale
    data: Dict[str, Any] = {
        "size": "flat", "dry_run": not apply, "moves": [{"src": m.src, "dst": m.dst, "status": m.status,
                                                         "reason": m.reason} for m in moves],
        "edited": sorted(texts), "changes": sum(f["edits"] for f in got["files"]),
    }
    data["refused"] = [m for m in data["moves"] if m["status"] == "refused"]
    data["old_mentions"] = _old_mentions(repo, moves, texts)
    data["blind_spots"] = got["residuals"]
    if not data["refused"] and apply:
        data["written"] = _apply_flat(repo, moves, dict(got["moved"]), texts)
    return data


def _undo(repo: Path, done: List[moveflat.FlatMove]) -> int:
    """`git mv` each of `done` back, newest first; how many went back before one failed."""
    undone = 0
    for d in reversed(done):
        try:
            run_git(repo, "mv", d.dst, d.src)
        except GitError:
            break
        undone += 1
    return undone


def _apply_flat(repo: Path, moves: List[moveflat.FlatMove], moved: Dict[str, str], texts: Dict[str, str]) -> List[str]:
    """Every `git mv`, then the edited texts; a failed `git mv` moves the earlier ones back."""
    done: List[moveflat.FlatMove] = []
    for m in moves:
        try:
            (repo / m.dst).parent.mkdir(parents=True, exist_ok=True)
            run_git(repo, "mv", m.src, m.dst)
        except (GitError, OSError) as e:
            undone = _undo(repo, done)
            raise hs_family.UsageError("git mv %s %s failed: %s; %d of %d earlier move(s) undone"
                                       % (m.src, m.dst, e, undone, len(done))) from None
        done.append(m)
    try:
        return [m.dst for m in moves] + safe_write.write_all(repo, {moved.get(r, r): t for r, t in texts.items()})
    except OSError as e:
        undone = _undo(repo, done)
        raise hs_family.UsageError("writing the edited files failed: %s; %d of %d move(s) undone"
                                   % (e, undone, len(done))) from None


def _symbol_move(repo: Path, args: argparse.Namespace, ws: workspace.WorkspaceMap,
                 reasons: Dict[str, str], session: "Callable[[], languageservice.Session]") -> Tuple[str, str]:
    from .errors import RefactorError
    if not (args.name and args.src and args.dst):
        raise hs_family.UsageError("--symbol needs --name SYMBOL --from FILE --to FILE")
    try:
        src, dst = moveflat._rel(repo, args.src), moveflat._rel(repo, args.dst)
    except RefactorError as e:
        raise hs_family.UsageError(str(e)) from e
    why = _refusal(repo, ws, reasons, src, dst, flat=False, session=session)
    if why:
        raise hs_family.RefusedError("refactor move: %s -> %s: %s" % (src, dst, why))
    return src, dst


def _symbol(s: languageservice.Session, repo: Path, args: argparse.Namespace, apply: bool, src: str,
            dst: str, reasons: Dict[str, str]) -> Dict[str, Any]:
    before = s.diagnostics()
    try:
        got = s.move_symbol(src, args.name, dst)
        refused = _why(got["refused"], reasons) if got.get("refused") else _delta(s, before, [])
    finally:
        s.reset()
    files = got.get("files") or []
    if not refused:
        ledger = [shim_debt.MANIFEST.as_posix()] if got.get("bridged") else []
        refused = ["%s: %s" % (r["path"], r["why"]) for r in _utf8(repo, [f["path"] for f in files if not f["new"]])
                   or safe_write.blocked(repo, [f["path"] for f in files] + ledger,
                                         new=[f["path"] for f in files if f["new"]])]
    move = {"symbol": args.name, "src": src, "dst": dst, "status": "refused" if refused else "pending",
            "reason": "; ".join(refused), "dangling": [], "notes": list(got.get("notes") or [])}
    data: Dict[str, Any] = {"size": "symbol", "dry_run": not apply, "symbol": args.name, "moves": [move],
                            "old_mentions": [], "refused": [move] if refused else [],
                            "blind_spots": [] if refused else (got.get("residuals") or [])
                            + s.blind_spots([src, dst] + [f["path"] for f in files], names=[args.name])}
    if not refused and apply:
        data["written"] = safe_write.write_all(repo, {f["path"]: f["text"] for f in files})
        for name in got.get("bridged") or ():
            data["debt"] = str(shim_debt.record_bridge(repo, name, src, dst, src, dst))
    return data


def run(args: argparse.Namespace) -> int:
    from .move import _print_report
    _flags(args)
    repo = Path(args.ctx.root).resolve()
    apply = bool(getattr(args.opts, "apply", False))
    reasons = dict(languageservice.pack().languageservice.get("move_refusals") or {})
    ws = workspace.discover(repo)
    opened: List[languageservice.Session] = []
    try:
        with contextlib.ExitStack() as stack:
            def session() -> languageservice.Session:
                """One service per run, opened the first time a step needs it."""
                if not opened:
                    opened.append(stack.enter_context(languageservice.Session(repo)))
                return opened[0]
            if args.flat:
                moves, stale = _flat_moves(repo, args, ws, reasons, session)
                refused = any(m.status == "refused" for m in moves)
                data = _flat(None if refused else session(), repo, apply, moves, reasons, stale)
            else:
                src, dst = _symbol_move(repo, args, ws, reasons, session)
                data = _symbol(session(), repo, args, apply, src, dst, reasons)
    except AdapterRefused as e:
        raise hs_family.RefusedError("refactor move: %s" % e) from None
    if getattr(args.opts, "json", False):
        print(json.dumps(data, sort_keys=True, ensure_ascii=False))
    else:
        _print_report(data)
    return 1 if data["refused"] else 0


MOVE = run
