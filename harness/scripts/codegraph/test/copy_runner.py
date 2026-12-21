"""codegraph.test.copy_runner -- the ONE shared copy+run engine `test prove`
and `test mutation` both use: copy a tree to a tempdir, run the tree's OWN
DECLARED `domains.test.command` (see `codegraph.test.declared_command`)
inside the copy, and confirm the REAL tree never moved.

WHY A COPY, ALWAYS
    Neither verb ever writes a source tree. `copied_tree` copies git's own
    view of the source (tracked + untracked, not ignored), so `.git`,
    `__pycache__` and every ignored artefact stay OUT (the copy runs no
    git; a stale cross-run `.pyc` reading
    a real "caught" mutation as "not-caught" is a measured upstream bug --
    `PYTHONDONTWRITEBYTECODE=1` in `run_declared`'s own env is the fix).
    `tree_digests`/`tree_changes` are the before/after guard every caller
    runs against the REAL tree -- a change is the one failure neither verb
    may paper over.

INSTALLED DEPENDENCIES (`codegraph.test.link_farm`)
    A language pack the repo enables may declare `copy:` (the bin's book only): its
    `link` directories (`node_modules`) are never copied; beside each listed manifest
    the real one is mirrored entry by entry, so a workspace package resolves to the
    copy's -- mutated -- source and a tool's cache starts empty in the copy. `guard`
    adds to the digests what the copy can write through the farm (`reach_state`).
    Every run gets `TMPDIR` under the copy's own tempdir.

WHO RUNS THE TESTS (`run_tests`)
    A target whose suffix a harness runner claims (vitest, jest) runs through that
    runner (`run.run_owned`), its verdict read from the runner's JSON: an assertion
    that failed is `fail` even when another file did not load, a file that did not load
    and no failed assertion is `load_fail`. Any other target runs through the declared
    `domains.test.command`. Both kinds in one call is a usage error, and so is `.` in a
    repo whose tests the harness runs and that declares no command: name test files.

WHAT IT CANNOT SEE
    * A tracked file under a path segment named a pack's `copy.link` is not copied
      (a resolver fixture's `node_modules`): a baseline needing it goes red.
    * A workspace package consumed through a gitignored build output (`main` ->
      `dist/`) is tested against that build, never the mutated source: its copy
      baseline is red, and `red_baseline` names the entry point the copy lacks.
    * What `link_farm` cannot see (a write deeper than a link target's listing and its
      hidden children, caches under `$HOME`).

NO-GIT LIMIT
    The copy carries no `.git`. A declared command whose targets need git
    (a test marked against a commit, a fixture reading `git log`) goes red
    at the BASELINE inside the copy -- `test prove`/`test mutation` both read
    that as "baseline already red" / "copy's tests do not pass as-is" (exit
    2), never as a false "caught"/"survived".
"""
from __future__ import annotations

import hashlib
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

#: pytest's own summary line ("1 failed in 0.08s") carries wall-clock
#: duration -- run the SAME command twice and only this token differs.
#: Flattened so two real runs of the same outcome report byte-identical
#: `tail` text (the `--write` byte-equality law every hs-code verb
#: keeps -- see test_hs_code_write_flag.py).
_DURATION = re.compile(r"\b\d+\.\d+s\b")

_SCRIPTS = Path(__file__).resolve().parents[2]  # harness/scripts/codegraph/test -> harness/scripts
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import hs_family  # noqa: E402
import process_group  # noqa: E402 -- the timeout takes the runner's own children (xdist workers) too
from codegraph._core.adapter.command_adapter import AdapterRefused, require_commands_trusted  # noqa: E402
from codegraph._core.git import source_files  # noqa: E402
from codegraph._core.lang import project_tool  # noqa: E402

from . import link_farm  # noqa: E402
from .declared_command import DeclaredCommandError, declared_test_command, expand_targets  # noqa: E402

DEFAULT_TIMEOUT = 300


_NEVER = {".git", "__pycache__"}


def _source_files(root: Path) -> "list[str]":
    """The tree both the copy and the digests are made of: git's own view
    (tracked + untracked, not ignored) inside a work tree, every file
    otherwise; `.git`/`__pycache__` never. What git ignores is what other
    processes write while a prove runs -- a coverage run creates and deletes
    `.coverage.<host>.<pid>` in the repo root mid-walk."""
    rels = source_files(root)
    if rels is None:
        rels = [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]
    return [r for r in rels if not _NEVER & set(r.split("/"))]


def _copy_specs(root: Path) -> "list[Any]":
    """The `copy:` rows of the language packs `root`'s code map enables."""
    import test_runners
    from codegraph._core.lang import registry
    enabled = test_runners.enabled_languages(root)
    return [p.copy for p in registry.packs() if p.id in enabled and p.copy is not None]


def listed_files(root: Path) -> "list[str]":
    """The ONE list a copy is made of: `_source_files` less every file under a path
    segment an enabled pack's `copy.link` names (those are mirrored, never copied)."""
    rels = _source_files(Path(root))
    links = {spec.link for spec in _copy_specs(Path(root))}
    return [r for r in rels if not links & set(r.split("/"))] if links else rels


def tree_digests(root: Path) -> "dict[str, str]":
    """Per-file sha256 over `_source_files` -- the before/after guard both
    verbs run against the REAL tree, per file so a refusal can name what
    moved. Generic on purpose: a declared command is not necessarily Python,
    so this is not `*.py`-scoped. A listed file gone from disk is `""`."""
    root = Path(root)
    out: "dict[str, str]" = {}
    for rel in _source_files(root):
        try:
            out[rel] = hashlib.sha256((root / rel).read_bytes()).hexdigest()
        except (FileNotFoundError, IsADirectoryError):
            out[rel] = ""
    return out


def tree_changes(before: "dict[str, str]", after: "dict[str, str]") -> "list[str]":
    """Paths added, removed or edited between two `tree_digests`."""
    return sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))


def changed_tree_error(what: str, paths: "list[str]", limit: int = 20) -> RuntimeError:
    shown = ", ".join(paths[:limit]) + (f", ... (+{len(paths) - limit} more)"
                                        if len(paths) > limit else "")
    return RuntimeError(
        f"the SOURCE TREE CHANGED {what} -- this is the one thing this tool must "
        f"never do; investigate before trusting any result above. Changed "
        f"({len(paths)}): {shown}")


class Guard:
    """What `guard` reads again on exit beyond the digests: the reach of every farm a
    copy made under it (`watch`, called by `copied_tree`)."""

    def __init__(self) -> None:
        self._watched: "list[tuple[link_farm.FarmReport, dict]]" = []

    def watch(self, report: "link_farm.FarmReport") -> None:
        self._watched.append((report, link_farm.reach_state(report)))

    @property
    def reports(self) -> "list[link_farm.FarmReport]":
        return [r for r, _ in self._watched]

    @property
    def over_cap(self) -> "list[str]":
        """Hidden roots watched at entry level only (over `link_farm.GUARD_MAX_FILES`)."""
        return [p for _, st in self._watched for p in link_farm.over_cap(st)]

    def changes(self) -> "list[str]":
        return [p for r, st in self._watched for p in link_farm.reach_changes(st, link_farm.reach_state(r))]


@contextmanager
def guard(repo: Path, what: str = "while running tests in a copy") -> "Iterator[Guard]":
    """Digest the REAL tree before; on exit (whatever happens inside) read it again,
    and every farm's reach, and raise `changed_tree_error` naming what moved."""
    repo = Path(repo)
    before = tree_digests(repo)
    g = Guard()
    try:
        yield g
    finally:
        changed = tree_changes(before, tree_digests(repo)) + g.changes()
        if changed:
            raise changed_tree_error(what, changed)


def run_tmp(copy_root: Path) -> Path:
    """The `TMPDIR` every run in `copy_root` gets: beside it, removed with it."""
    return Path(copy_root).parent / "tmp"


@contextmanager
def copied_tree(repo: Path, guard: "Optional[Guard]" = None) -> "Iterator[Path]":
    """A throwaway COPY of `repo`'s `listed_files` under a fresh tempdir, each enabled
    pack's installed dependencies farmed in (watched by `guard`), removed on exit
    whatever happens inside the `with` block."""
    repo = Path(repo)
    with tempfile.TemporaryDirectory(prefix="hs-code-test-") as tmp:
        work = Path(tmp) / "tree"
        work.mkdir()
        run_tmp(work).mkdir()
        rels = listed_files(repo)
        for rel in rels:
            src = repo / rel
            if not src.is_file():
                continue
            dst = work / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        for spec in _copy_specs(repo):
            report = link_farm.farm(repo, work, spec, rels)
            if guard is not None:
                guard.watch(report)
        yield work


def run_declared(copy_root: Path, targets: "Sequence[str]", *, root: Path,
                 timeout: int = DEFAULT_TIMEOUT) -> "tuple[int, str]":
    """Run `copy_root`'s own declared `domains.test.command`, expanded with
    `targets`, inside the copy. Returns `(exit_code, tail_of_output)`;
    `-1` is a timeout, `-2` an `OSError` launching the process (a runner
    named in the declaration that does not exist on this machine, say).
    The command is the repo's own: it runs only when `root` -- the REAL repo the
    copy was taken from, never the copy -- is trusted with it (`RefusedError`)."""
    template = declared_test_command(copy_root)
    try:
        require_commands_trusted(Path(root), "domains.test.command", template)
    except AdapterRefused as e:
        raise hs_family.RefusedError(str(e)) from None
    argv = expand_targets(template, targets)
    # the run's TMPDIR is the copy's own (`run_tmp`), removed with it -- not ci.sh's
    # /dev/shm: what a run leaves there must not outlive the copy
    env = dict(os.environ)
    if run_tmp(copy_root).is_dir():
        env["TMPDIR"] = str(run_tmp(copy_root))
    # A same-second stale .pyc from a PRIOR run (baseline, or a sibling
    # mutant) can make a real "caught"/"killed" mutation read as
    # "not-caught"/"survived" -- measured upstream. Never write one here.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        p = process_group.run(argv, cwd=copy_root, capture_output=True, text=True,
                              timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return -1, f"timed out after {timeout}s"
    except OSError as e:
        return -2, str(e)
    tail = "\n".join((p.stdout or p.stderr).strip().splitlines()[-8:])
    return p.returncode, _DURATION.sub("N.NNs", tail)


@dataclass(frozen=True)
class RunResult:
    """One run in a copy. `status`: pass | fail (an assertion failed, or the runner
    failed the run) | load_fail (a test file did not load and no assertion failed) |
    timeout | error (the run did not finish or could not start). `failed`: the
    `<file>::<test>` that failed (harness runners); `code`: the declared command's exit;
    `order_out`: an ordered run's `HS_ORDER_OUT` lines (`run.Check.order_out`); `away`: the
    targets a runner the agent runs lists (`run.Check.away`), not run here."""

    status: str
    tail: str = ""
    docs: "tuple[dict, ...]" = ()
    failed: "tuple[str, ...]" = ()
    code: "Optional[int]" = None
    order_out: "tuple[Any, ...]" = ()
    away: "tuple[str, ...]" = ()


def _suffix(target: str) -> str:
    return Path(target.split("::", 1)[0]).suffix


def run_tests(copy_root: Path, targets: "Sequence[str]", *, root: Path,
              timeout: int = DEFAULT_TIMEOUT, order: bool = False, away_ok: bool = False) -> RunResult:
    """Run `targets` in `copy_root` (a copy of `root`, the REAL tree trust is read on)
    through whichever runs them: a harness runner, or the declared command. `order`:
    one after another in the order given, through the runner's `serial:` form. A target a
    runner the agent runs lists is not run here: an error naming it, unless `away_ok` (the
    caller chose the targets and drops those, `RunResult.away`)."""
    import test_runners
    copy_root = Path(copy_root)
    named = [t for t in targets if "::" in t
             and test_runners.harness_specs(copy_root, _suffix(t.partition("::")[0]))]
    if named:
        raise hs_family.UsageError(
            "a runner the harness runs (vitest, jest) takes test files, not a test in one: "
            "name %s" % ", ".join(sorted({t.partition("::")[0] for t in named})))
    owned = [t for t in targets if test_runners.harness_specs(copy_root, _suffix(t))]
    declared = [t for t in targets if t not in owned]
    if owned and declared:
        raise hs_family.UsageError(
            "test targets for two kinds of runner in one run: %s (a runner the harness runs) "
            "and %s (the declared domains.test.command) -- prove them apart"
            % (", ".join(owned), ", ".join(declared)))
    if order and declared:
        raise hs_family.UsageError("an ordered run is a harness runner's; %s is not one"
                                   % ", ".join(declared))
    for t in owned:     # on the REAL root: a gitignored `.pnp.cjs` is absent from the copy
        project_tool.refuse_pnp(Path(root), posixpath.dirname(t) or ".", "the tests")
    if not owned:
        try:
            code, tail = run_declared(copy_root, declared, root=root, timeout=timeout)
        except DeclaredCommandError:
            if test_runners.harness_specs(copy_root) and all(t == "." for t in declared):
                raise hs_family.UsageError(
                    "the harness runs this repo's tests, file by file: name test files, "
                    "not `.`") from None
            raise
        return RunResult({0: "pass", -1: "timeout", -2: "error"}.get(code, "fail"), tail, code=code)
    from codegraph.test import run as test_run
    with tempfile.TemporaryDirectory(prefix="results-", dir=str(copy_root.parent)) as results:
        checks = test_run.run_owned(copy_root, list(owned), Path(results), float(timeout),
                                    trust_root=Path(root), env={"TMPDIR": str(run_tmp(copy_root))},
                                    order=list(owned) if order else None)
    return _result(copy_root, list(checks.values()), away_ok)


def _result(copy_root: Path, checks: "list[Any]", away_ok: bool = False) -> RunResult:
    import test_result_writers
    here = str(copy_root) + os.sep
    docs = tuple(d for c in checks for d in c.results)
    failed = tuple(sorted(
        "%s::%s" % (str(r.get("name") or "").replace(here, ""), a.get("fullName") or a.get("title"))
        for d in docs for r in d.get("testResults") or [] for a in r.get("assertionResults") or []
        if a.get("status") == "failed"))
    tail = _DURATION.sub("N.NNs", "; ".join(r for c in checks for r in c.reasons).replace(here, ""))
    stopped = [c for c in checks if c.status in ("BROKEN", "BLOCKED")]
    away = tuple(sorted(x for c in checks for x in getattr(c, "away", ())))
    if away and not away_ok:
        status = "error"
        tail = "; ".join(x for x in ["%s: a runner the agent runs lists it -- not run in a copy"
                                     % ", ".join(away), tail] if x)
    elif stopped:
        status = "timeout" if all(c.timed_out for c in stopped) else "error"
    elif not docs and any(c.status == "SKIP" for c in checks):
        status = "error"   # every test it was handed is one the agent runs: nothing measured
    elif failed:
        status = "fail"
    elif any(test_result_writers.load_failures(d) for d in docs):
        status = "load_fail"
    elif any(c.status == "FAIL" for c in checks):
        status = "fail"
    else:
        status = "pass"
    return RunResult(status, tail, docs, failed,
                     order_out=tuple(x for c in checks for x in c.order_out), away=away)


def red_baseline(res: RunResult, g: "Optional[Guard]" = None) -> str:
    """Why an unmutated copy's run is no baseline -- and, for a workspace package the
    copy links, the entry points it lacks (a gitignored build output)."""
    how = "exit %d" % res.code if res.code is not None else res.status
    msg = "baseline (unmutated) already red, %s: %s" % (how, res.tail)
    gone = [m for r in (g.reports if g is not None else []) for m in link_farm.missing_entry_points(r)]
    if gone:
        msg += (" -- workspace package entry point(s) missing from the copy (a gitignored build "
                "output is never copied; the copy tests the source only when the package's "
                "entry points name it): %s" % "; ".join(gone))
    return msg
