"""hs-code test isolation-bisect -- a test red in the full suite, green alone:
find the polluter with a non-random binary search over the run's own prefix.

Port of ob-tools' `testkit.analysis.isolation_bisect` (pinned commit
`60075cb`).

    hs-code test isolation-bisect --victim 'tests/test_x.py::test_y' \\
        [--pytest-arg=-m --pytest-arg='not live'] [--candidates ids.txt]

Algorithm (each probe = one pytest run over an explicit ordered id list):
  1. victim red with the FULL prefix?      no  -> not reproducible (exit 1)
  2. victim red ALONE?                     yes -> not an isolation problem (2)
  3. smallest prefix length k that turns the victim red — binary search,
     valid because a polluter anywhere in a prefix keeps every longer prefix
     red; the last element of that prefix is the TRIGGER.
  4. [trigger, victim] red?                yes -> single polluter: the trigger.
  5. else the trigger needs a HELPER earlier in the prefix: binary search the
     smallest j with `prefix[:j] + [trigger, victim]` red; helper = prefix[j-1];
     confirm with [helper, trigger, victim].
  6. still not red -> a chain longer than two: reported UNRESOLVED with the
     minimal trigger prefix so a human can continue from there.
Probes are cached by exact order, so a repeated question costs nothing.

This verb never writes to disk — it only runs pytest probes and reports.

Exit: 0 a single polluter or a helper+trigger pair was found · 1 unresolved
(a chain longer than two, or the victim was not reproducible serially) · 2
the victim id is not among the collected ids, or a probe could not run
honestly (a hang, a pytest crash).

WHAT IT CANNOT SEE
    * Order is the COLLECTION order under `-p no:randomly`; a suite whose
      pollution depends on xdist worker assignment, on wall-clock, on
      threads/time races, or on state outside the process is not reproduced
      by replaying ids serially — the verb then says "not reproducible",
      which is NOT "no polluter".
    * Explicit-id runs skip conftest/fixture work that the FULL run triggers
      only through other files' scopes.
    * `-o addopts=` is forced so the repo's own addopts cannot corrupt the
      parse — anything they contributed must be re-passed via `--pytest-arg`.
    * Two independent polluters are found one at a time.
    * A victim that hangs is not red until `--run-timeout` kills the probe.

TYPESCRIPT (a victim file a harness runner -- vitest, jest -- owns)
    `--victim <file>[::<full test name>]`. The ids are FILES: the candidates are the
    victim's unit's test files that runner owns, by path (or `--candidates FILE`, one
    repo path a line), from the same list a copy is made of. Each probe runs in a FRESH
    copy (dependencies farmed in) through the runner's `serial:` form: one file after
    another, in the probe's order, applied by the harness's own sequencer -- never an
    isolate or pool flag, since the suite's own isolation is what is looked at. A probe
    whose files did not run exactly as asked (the order the sequencer wrote back to
    `HS_ORDER_OUT`, the order the files started in, the set of files) is a probe error,
    never a verdict. The victim is red when its named test failed, or (no name) when any
    of its tests failed or the file did not load.

WHAT IT CANNOT SEE (TypeScript)
    * The prefix is path order, not the suite's own order (size, duration, cache).
    * A suite run in parallel, or with `isolate: false`, pollutes by worker assignment:
      a serial replay is a superset of what one worker saw.
    * State outside the process AND outside the copy (a database, a port, `$HOME`)
      carries across probes.
    * vitest `projects` in the real suite run ordered by project name; a browser or vm
      pool; jest `projects` / `--shard`. A `vitest.workspace.*` file is refused up front
      (`serial.refuse_files`): the wrapper does not reach the projects it lists.
    * Two files that start and end in the same millisecond are not ordered by the check
      (a file ending exactly when the next starts is accepted).
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Sequence

import hs_family
import process_group
import test_result_writers
from hs_family.cli import Command

#: is the LAST id of this ordered list red? (ids = [..., victim])
RedProbe = Callable[[Sequence[str]], bool]


def bisect_polluter(cands: Sequence[str], victim: str, probe: RedProbe) -> dict:
    """Pure search over `probe`. Returns a result dict; `status` is one of
    found | found-pair | unresolved-chain | not-reproducible | red-alone."""
    cache: "dict[tuple[str, ...], bool]" = {}

    def red(ids: Sequence[str]) -> bool:
        key = tuple(ids)
        if key not in cache:
            cache[key] = probe(list(ids))
        return cache[key]

    def res(status: str, **kw: Any) -> dict:
        return {"status": status, "victim": victim, "candidates": len(cands),
                "probes": len(cache), **kw}

    if not cands or not red([*cands, victim]):
        return res("not-reproducible")
    if red([victim]):
        return res("red-alone")

    lo, hi = 1, len(cands)                      # hi is known red
    while lo < hi:
        mid = (lo + hi) // 2
        lo, hi = (lo, mid) if red([*cands[:mid], victim]) else (mid + 1, hi)
    k = lo
    trigger = cands[k - 1]
    if red([trigger, victim]):
        return res("found", culprit=trigger, index=k - 1)

    prefix = list(cands[:k - 1])                # trigger needs a helper in here
    lo, hi = 1, len(prefix)                     # prefix+[trigger] is red (step 3)
    while lo < hi:
        mid = (lo + hi) // 2
        lo, hi = (lo, mid) if red([*prefix[:mid], trigger, victim]) else (mid + 1, hi)
    helper = prefix[lo - 1] if prefix else None
    if helper is not None and red([helper, trigger, victim]):
        return res("found-pair", culprits=[helper, trigger])
    return res("unresolved-chain", trigger=trigger, trigger_index=k - 1,
               minimal_prefix_len=k)


# ── real pytest probe ────────────────────────────────────────────────────────

class ProbeError(RuntimeError):
    """The probe could not run honestly -- never a verdict."""


def _base(extra: Sequence[str]) -> list:
    return [sys.executable, "-m", "pytest", "-o", "addopts=", "-p", "no:randomly", *extra]


def collect_ids(victim: str, extra: Sequence[str], cwd: "Path | None",
                run_timeout: float) -> "list[str]":
    try:
        proc = process_group.run([*_base(extra), "--collect-only", "-q"], cwd=cwd,
                                 capture_output=True, text=True, timeout=run_timeout)
    except subprocess.TimeoutExpired as e:
        raise ProbeError(f"collect exceeded {run_timeout:g}s — a hang is not a verdict") from e
    ids = [ln.strip() for ln in proc.stdout.splitlines() if "::" in ln
           and " " not in ln.split("::", 1)[0]]
    if victim not in ids:
        raise ProbeError(f"victim {victim!r} not among {len(ids)} collected id(s) "
                         f"(collect rc={proc.returncode})")
    return ids[:ids.index(victim)]


def pytest_probe(victim: str, extra: Sequence[str], cwd: "Path | None",
                 run_timeout: float) -> RedProbe:
    def probe(ids: Sequence[str]) -> bool:
        with tempfile.TemporaryDirectory(prefix="hs-code-isobisect-") as tmp:
            argsfile = Path(tmp) / "ids.txt"
            argsfile.write_text("\n".join(ids) + "\n", encoding="utf-8")
            try:
                proc = process_group.run(
                    [*_base(extra), "-q", "--tb=no", "-rfE", f"@{argsfile}"],
                    cwd=cwd, capture_output=True, text=True, timeout=run_timeout)
            except subprocess.TimeoutExpired as e:
                raise ProbeError(f"probe of {len(ids)} id(s) exceeded "
                                 f"{run_timeout:g}s — a hang is not a verdict") from e
        if proc.returncode not in (0, 1):
            raise ProbeError(f"pytest rc={proc.returncode} on {len(ids)} id(s): "
                             f"{proc.stdout.strip().splitlines()[-1:]}")
        return any(ln.split(" - ", 1)[0].split(" ", 1)[-1].strip() == victim
                   for ln in proc.stdout.splitlines()
                   if ln.startswith(("FAILED ", "ERROR ")))
    return probe


# ── TypeScript probe: an ordered replay in a fresh copy ─────────────────────

_REGROUP = ("several pools or `poolMatchGlobs`, `sequence.groupOrder`, a project with "
            "`isolate: false`")


def ts_owner(root: Path, victim_file: str) -> "tuple[str, str, Any] | None":
    """(unit, language, runner) when a harness runner owns `victim_file`, else None."""
    import test_runners
    specs = test_runners.harness_specs(root, Path(victim_file).suffix)
    return test_runners.owner(root, victim_file, specs) if specs else None


def ts_candidates(root: Path, unit: str, language: str, spec: Any, victim_file: str) -> "list[str]":
    """The unit's test files `spec` owns, by path, the victim left out. A file named
    like a twin of another (`a.test.tsx` beside `a.test.ts`) is a candidate like any."""
    import test_runners
    from codegraph._core.lang.typescript import tests
    from codegraph.test import copy_runner
    opts = test_runners._repo_languages(root).get(language)
    opts = opts if isinstance(opts, dict) else {}
    specs = test_runners.harness_specs(root)
    out = []
    for f in copy_runner.listed_files(root):
        if f == victim_file or Path(f).suffix not in spec.test_exts:
            continue
        if not (unit == "." or f.startswith(unit + "/")) or tests.role_of(f, opts) != "test":
            continue
        own = test_runners.owner(root, f, specs)
        if own is not None and own[0] == unit and own[2].id == spec.id:
            out.append(f)
    return sorted(out)


def _ran(copy: Path, res: Any) -> "list[tuple[float, float, str, bool]]":
    """(start, end, file, loaded) per result: `loaded` False for a file with no test
    results (it did not load -- jest stamps it with the time it formats the run)."""
    here = os.path.realpath(copy)
    return [(float(r.get("startTime") or 0), float(r.get("endTime") or 0),
             os.path.relpath(os.path.realpath(str(r.get("name") or "")), here),
             bool(r.get("assertionResults")))
            for d in res.docs for r in d.get("testResults") or []]


def check_order(copy: Path, ids: Sequence[str], res: Any) -> None:
    """`ProbeError` unless the files ran exactly as asked: ONE `HS_ORDER_OUT` line equal
    to `ids`, the same files in the result, started in `ids` order, none overlapping. A
    file that did not load is held to presence only: its times are not when it ran."""
    if res.status in ("error", "timeout"):
        raise ProbeError("probe of %d file(s) did not run (%s): %s" % (len(ids), res.status, res.tail))
    asked = list(ids)
    want = [os.path.realpath(copy / i) for i in ids]
    lines = list(res.order_out)
    if len(lines) != 1 or lines[0] != want:
        got = [[os.path.relpath(x, os.path.realpath(copy)) for x in ln] if isinstance(ln, list)
               else ln for ln in lines]
        raise ProbeError("the sequencer applied %s (HS_ORDER_OUT, %d line(s)), not %s -- the "
                         "runner did not hand it the run as one ordered list (%s regroup files)"
                         % (got, len(lines), asked, _REGROUP))
    ran = _ran(copy, res)
    names = [n for _s, _e, n, _l in ran]
    extra, missing = sorted(set(names) - set(asked)), sorted(set(asked) - set(names))
    if extra or missing:
        raise ProbeError("the run held %s; asked %s (ran but not asked: %s; asked but not run: %s)"
                         % (names, asked, extra or "none", missing or "none"))
    ran = sorted((t for t in ran if t[3]), key=lambda t: t[0])
    started = [n for _s, _e, n, _l in ran]
    if started != [i for i in asked if i in started]:
        raise ProbeError("the files started in the order %s, not %s (%s regroup files)"
                         % (started, asked, _REGROUP))
    for (_s0, e0, a, _l0), (s1, _e1, b, _l1) in zip(ran, ran[1:]):
        if e0 > s1:
            raise ProbeError("%s and %s overlap (%s ends after %s starts): they did not run one "
                             "after another (%s regroup files)" % (a, b, a, b, _REGROUP))


def victim_red(copy: Path, res: Any, victim_file: str, name: "str | None") -> bool:
    here = os.path.realpath(copy)
    for d in res.docs:
        for r in d.get("testResults") or []:
            if os.path.relpath(os.path.realpath(str(r.get("name") or "")), here) != victim_file:
                continue
            asserts = r.get("assertionResults") or []
            if not asserts:             # the file did not load
                return r.get("status") == "failed"
            if name is None:
                # a hook that threw: the file `failed`, no assertion in it failed
                return (bool(test_result_writers.hook_failures({"testResults": [r]}))
                        or any(a.get("status") == "failed" for a in asserts))
            def shown(tests: "list[dict]") -> str:
                return ", ".join(repr(a.get("fullName") or a.get("title")) for a in tests)
            named = ([a for a in asserts if a.get("fullName") == name]
                     or [a for a in asserts if a.get("title") == name])
            if not named:
                raise ProbeError("no such test %r in %s: its tests are %s"
                                 % (name, victim_file, shown(asserts)))
            if len(named) > 1:
                raise ProbeError("%d tests are named %r in %s: %s -- a victim names one test"
                                 % (len(named), name, victim_file, shown(named)))
            status, failed_file = named[0].get("status"), r.get("status") == "failed"
            if status in test_result_writers.SKIPPED and not failed_file:
                raise ProbeError("%r did not run in %s (%s) and nothing in the file failed: a "
                                 "test skipped this way cannot go red" % (name, victim_file, status))
            # the named test failed, or never ran in a file that failed: a hook over it threw;
            # a hook of another block, or an `afterAll` after it passed, is not this test going red
            return status == "failed" or (failed_file and status in test_result_writers.SKIPPED)
    return False


def ts_probe(root: Path, victim: str, guard: Any, run_timeout: float) -> RedProbe:
    from codegraph.test import copy_runner
    victim_file, _sep, name = victim.partition("::")

    def probe(ids: Sequence[str]) -> bool:
        files = [i.partition("::")[0] for i in ids]
        with copy_runner.copied_tree(root, guard) as copy:
            res = copy_runner.run_tests(copy, files, root=root, timeout=int(run_timeout), order=True)
            check_order(copy, files, res)
            return victim_red(copy, res, victim_file, name or None)
    return probe


def _ts_bisect(args: argparse.Namespace, root: Path, owned: "tuple[str, str, Any]",
               victim_file: str) -> dict:
    from codegraph.test import copy_runner
    unit, language, spec = owned
    if args.pytest_arg:
        raise hs_family.UsageError("isolation-bisect: --pytest-arg is pytest's; %s is run by %s"
                                   % (victim_file, spec.id))
    if not spec.serial:
        raise hs_family.RefusedError(
            "isolation-bisect: %s declares no `serial:` form (languages.%s.runners.%s.serial in "
            "codemap.yaml, or the bin's row) -- it cannot replay files in an order, nothing run"
            % (spec.id, language, spec.id))
    unit_dir = root / unit
    present = sorted(n for n in (os.listdir(unit_dir) if unit_dir.is_dir() else ())
                     for g in spec.serial.get("refuse_files") or () if fnmatch.fnmatchcase(n, g))
    if present:
        raise hs_family.RefusedError(
            "isolation-bisect: %s holds %s, a shape %s's ordered run does not reach "
            "(`serial.refuse_files`) -- nothing run" % (unit, ", ".join(present), spec.id))
    if victim_file not in copy_runner.listed_files(root):
        raise hs_family.UsageError("isolation-bisect: %s is not a file the repo lists" % victim_file)
    if args.candidates:
        cands = [ln.strip() for ln in args.candidates.read_text(encoding="utf-8").splitlines()
                 if ln.strip()]
    else:
        cands = ts_candidates(root, unit, language, spec, victim_file)
    with copy_runner.guard(root, "while bisecting in copies") as g:
        r = bisect_polluter(cands, args.victim, ts_probe(root, args.victim, g, args.run_timeout))
    r.update(language=language, runner=spec.id,
             prefix_order="candidates-file" if args.candidates else "path")
    if g.over_cap:
        r["guard_entry_level"] = sorted(set(g.over_cap))
    return r


# ── CLI ──────────────────────────────────────────────────────────────────────

def add_arguments(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--victim", required=True,
                    help="pytest node id (or a TypeScript test file[::full test name]) that is "
                         "red in the suite, green alone")
    sp.add_argument("--candidates", type=Path, default=None, metavar="FILE",
                    help="ordered ids (one per line; TypeScript: repo paths) instead of collecting")
    sp.add_argument("--pytest-arg", action="append", default=[], metavar="ARG",
                    help="extra pytest arg for collect AND probes (repeatable; "
                         "`addopts` is forced empty — re-pass what you need)")
    sp.add_argument("--run-timeout", type=float, default=1800.0,
                    help="seconds per probe before it counts as unusable (1800)")


def _render(r: dict) -> str:
    from codegraph.test.link_farm import GUARD_MAX_FILES
    return "\n".join([_verdict_line(r)] + [
        "guard: %s watched at entry level only (over %d entries)" % (g, GUARD_MAX_FILES)
        for g in r.get("guard_entry_level") or ()])


def _verdict_line(r: dict) -> str:
    s = r["status"]
    tail = f"({r['candidates']} candidate(s), {r['probes']} probe(s))"
    if s == "found":
        return f"isolation-bisect: POLLUTER {r['culprit']}  [index {r['index']}] {tail}"
    if s == "found-pair":
        lines = [f"isolation-bisect: POLLUTER PAIR (helper then trigger) {tail}"]
        lines += [f"  {c}" for c in r["culprits"]]
        return "\n".join(lines)
    if s == "unresolved-chain":
        return (f"isolation-bisect: UNRESOLVED chain > 2 — minimal prefix "
                f"{r['minimal_prefix_len']} ends at trigger {r['trigger']} {tail}")
    if s == "not-reproducible":
        return (f"isolation-bisect: victim is GREEN with the full prefix — not "
                f"reproducible serially (NOT the same as no polluter) {tail}")
    return f"isolation-bisect: victim is red ALONE — not an isolation problem, fix it as a plain failure {tail}"


def _isolation_bisect(args: argparse.Namespace) -> int:
    root, opts = args.ctx.root, args.opts
    root = Path(root).resolve()
    import test_runners
    victim_file = args.victim.partition("::")[0]
    owned = ts_owner(root, victim_file)
    if owned is not None:
        try:
            r = _ts_bisect(args, root, owned, victim_file)
        except (ProbeError, OSError) as e:
            raise hs_family.UsageError(f"isolation-bisect: {e}") from e
    else:
        test_runners.require(root, "python", "pytest", tool="isolation-bisect")
        extra = list(args.pytest_arg)
        try:
            cands = ([ln.strip() for ln in args.candidates.read_text(encoding="utf-8").splitlines()
                      if ln.strip()] if args.candidates
                     else collect_ids(args.victim, extra, root, args.run_timeout))
            r = bisect_polluter(cands, args.victim,
                                pytest_probe(args.victim, extra, root, args.run_timeout))
        except (ProbeError, OSError) as e:
            raise hs_family.UsageError(f"isolation-bisect: {e}") from e
    if getattr(opts, "json", False):
        print(json.dumps(r, sort_keys=True, ensure_ascii=False))
    else:
        print(_render(r))
    return {"found": 0, "found-pair": 0, "red-alone": 2}.get(r["status"], 1)


ISOLATION_BISECT = Command(add_args=add_arguments, run=_isolation_bisect)
