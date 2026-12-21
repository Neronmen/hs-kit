"""hs-code test mutation -- do the tests actually NOTICE when the code is
wrong? A survivor RATE, never a gate: a surviving mutant means the test
suite does not pin that behaviour down, not that a bug exists.

Port of ob-tools' `testkit.analysis.mutation` (pinned commit `60075cb`): the
operator/AST logic below is the SAME shape upstream shipped. Rewired parts:

  * every run happens through `codegraph.test.copy_runner.run_declared` --
    the tree's own DECLARED `domains.test.command` -- never a bare
    `sys.executable -m pytest` with a `<workdir>/src` PYTHONPATH guess (wrong
    on a flat tree, and the exact bug `codegraph.test.prove`'s own docstring
    measures);
  * `find_functions` scans an arbitrary repo-relative directory, not a fixed
    `<src_root>/<pkg>` layout -- this harness has no such convention;
  * which tests each mutant RUNS is picked by `codegraph.change.selection.
    select_tests` -- the SAME selector `hs-code change test select` already
    calls (see `_select_tests`) -- never a second, hand-rolled touch map.

WHY A COPY, ALWAYS
    Neither verb ever writes a source tree; see `codegraph.test.copy_runner`.

WHY IT OFTEN CANNOT RUN
    Running someone else's test suite needs their environment. When the
    copy's baseline does not pass, this returns exit 2 with the reason --
    never a rate it did not measure.

NO-GIT LIMIT
    The copy this verb runs in carries no `.git` (see `codegraph.test.
    copy_runner`) -- a selected test that needs git goes red at the
    BASELINE, which is exit 2 "the copy's tests do not pass as-is", never a
    false "survived".

WHAT IT CANNOT SEE
    * Only the operators in `OPERATORS`, one per function, first site of
      each kind.
    * A mutant killed by a test that FAILS FOR AN UNRELATED REASON still
      counts as killed. The rate is therefore an upper bound on the truth.
    * `_select_tests` degrades to `idx=None` (self + whole_tree channels
      only -- see `codegraph.change.selection.select_tests`'s own docstring)
      when the real tree cannot be freshly measured (no git, no descriptor,
      a measurement failure); a mutant the selector then routes to nothing
      falls back to a whole test set (Python: the declared command's `.`;
      TypeScript: every test of its unit), so it still runs against SOMETHING
      rather than being silently skipped. That is no targeted kill: such an
      outcome carries reason `unit_fallback` and the summary counts them.
    * Timeouts are treated as killed. Syntax-invalid mutants are discarded,
      not counted as killed.
    * A test file that does not load under a mutant: the Python path reads only the
      exit code and counts it killed; TypeScript reads the runner's JSON and counts it
      invalid, out of the denominator -- a TS score can only come out lower for it.
    * `--mutator <tool>` (Stryker): the tool mutates what its own config says; the
      harness reports the target's share of its report. The harness mutates the
      expression side of `x as T`; Stryker does not.

ONE VERB, EVERY LANGUAGE
    The language is the one enabled pack (`codemap.yaml` `languages:`) owning files under
    the target -- two of them is a `--language` to name. Its `mutators:` row (the language
    book, `mutator_specs`) says how: `kind: builtin` -- the harness's own operators (Python
    here, TypeScript `codegraph.test.mutation_ts`, in a copy with the dependencies farmed
    in, each mutant's tests picked by the selector, else the test files of the runner unit
    owning the file) -- or `kind: tool`, a project's own mutation tool whose report is read
    back by position (`codegraph.test.mutation_reports`). The first row is the default.

USAGE
    hs-code test mutation TARGET_DIR [--limit 8] [--operators compare_swap,...]
                          [--language ID] [--mutator ID]
"""
from __future__ import annotations

import argparse
import ast
import json
import posixpath
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import hs_family
import mutator_specs

from codegraph.test.copy_runner import (copied_tree, guard, listed_files, red_baseline,
                                        run_declared, run_tests, run_tmp)
from codegraph.test.link_farm import GUARD_MAX_FILES
from codegraph.test.declared_command import DeclaredCommandError
from hs_family.cli import Command

DEFAULT_LIMIT = 8
RUN_TIMEOUT_S = 300

#: compare_swap  < -> <=, == -> !=  ·  arith_swap  + -> -, * -> /  ·  const_bump  0 -> 1,
#: n -> n+1  ·  return_none  drop a `return <expr>` value
OPERATORS: "tuple[str, ...]" = mutator_specs.BUILTIN["python"]

_TEST_NAME = re.compile(r"^(test_.*|.*_test)\.py$")


@dataclass(frozen=True)
class Mutant:
    """One candidate edit: which function, which operator, where."""

    function: str            # "<relpath>::<name>"
    relpath: str
    lineno: int
    operator: str
    description: str
    span: tuple = ()         # TypeScript: (start byte, end byte, replacement)

    @property
    def key(self) -> str:
        return f"{self.function}:{self.lineno}:{self.operator}"


@dataclass
class Outcome:
    mutant: Mutant
    status: str              # killed | survived | invalid | error
    detail: str = ""
    reason: str = ""         # does_not_parse | does_not_load | no_coverage


@dataclass
class ProbeReport:
    outcomes: "list[Outcome]" = field(default_factory=list)
    ran: bool = False
    reason: str = ""         # why it did not run, when ran is False
    candidates: int = 0
    language: str = "python"
    mutator: str = "builtin"
    operators: "tuple[str, ...]" = OPERATORS
    excluded: "dict[str, int]" = field(default_factory=dict)
    guard_entry_level: "list[str]" = field(default_factory=list)   # copy_runner.Guard.over_cap
    tool_exit: int = 0                                             # a `kind: tool` run's exit code

    def killed(self) -> "list[Outcome]":
        return [o for o in self.outcomes if o.status == "killed"]

    def survived(self) -> "list[Outcome]":
        return [o for o in self.outcomes if o.status == "survived"]

    def score(self) -> "float | None":
        """killed / (killed + survived). None when nothing was measured."""
        k, s = len(self.killed()), len(self.survived())
        return (k / (k + s)) if (k + s) else None


# ── picking targets ──────────────────────────────────────────────────────────

def find_functions(root: Path, target: Path, *, limit: int = DEFAULT_LIMIT
                   ) -> "list[tuple[str, Any]]":
    """Top-level functions under `target` (repo-relative to `root`), richest
    first (most statements) -- the cheapest honest proxy for "a mutation can
    meaningfully change this" available without a call graph. A test file
    (pytest's own `test_*.py`/`*_test.py` convention) is never a candidate:
    on a flat tree `target` can be the whole repo, source and tests side by
    side, and mutating a test proves nothing about the code under test."""
    if not target.is_dir():
        raise FileNotFoundError(f"target dir not found: {target}")
    out: "list[tuple[str, Any]]" = []
    for path in sorted(target.rglob("*.py")):
        if "__pycache__" in path.parts or _TEST_NAME.match(path.name):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        rel = path.relative_to(root).as_posix()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append((rel, node))
    out.sort(key=lambda item: (-len(item[1].body), item[0], item[1].lineno))
    return out[:limit]


# ── generating mutants ───────────────────────────────────────────────────────

_CMP = {ast.Lt: (ast.LtE, "< -> <="), ast.LtE: (ast.Lt, "<= -> <"),
        ast.Gt: (ast.GtE, "> -> >="), ast.GtE: (ast.Gt, ">= -> >"),
        ast.Eq: (ast.NotEq, "== -> !="), ast.NotEq: (ast.Eq, "!= -> ==")}
_ARITH = {ast.Add: (ast.Sub, "+ -> -"), ast.Sub: (ast.Add, "- -> +"),
          ast.Mult: (ast.Div, "* -> /"), ast.Div: (ast.Mult, "/ -> *")}


class _Collector(ast.NodeVisitor):
    """Every site in one function where an operator could be applied."""

    def __init__(self) -> None:
        self.sites: "list[tuple[str, int, str]]" = []

    def visit_Compare(self, node: ast.Compare) -> None:  # noqa: N802
        for op in node.ops:
            if type(op) in _CMP:
                self.sites.append(("compare_swap", node.lineno, _CMP[type(op)][1]))
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:  # noqa: N802
        if type(node.op) in _ARITH:
            self.sites.append(("arith_swap", node.lineno, _ARITH[type(node.op)][1]))
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:  # noqa: N802
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            self.sites.append(("const_bump", node.lineno,
                               f"{node.value} -> {node.value + 1}"))
        self.generic_visit(node)

    def visit_Return(self, node: ast.Return) -> None:  # noqa: N802
        if node.value is not None:
            self.sites.append(("return_none", node.lineno, "return <expr> -> None"))
        self.generic_visit(node)


def candidates_for(relpath: str, fn: Any, *, operators: "tuple[str, ...]" = OPERATORS
                   ) -> "list[Mutant]":
    """One mutant per operator per function -- first site of each kind."""
    col = _Collector()
    for stmt in fn.body:
        col.visit(stmt)
    seen: "set[str]" = set()
    out: "list[Mutant]" = []
    for op, lineno, desc in sorted(col.sites, key=lambda s: (s[1], s[0])):
        if op not in operators or op in seen:
            continue
        seen.add(op)
        out.append(Mutant(f"{relpath}::{fn.name}", relpath, lineno, op, desc))
    return out


# ── applying a mutant (to the copy) ──────────────────────────────────────────

class _Mutator(ast.NodeTransformer):
    """Applies ONE operator at ONE line inside ONE named function."""

    def __init__(self, target: str, lineno: int, operator: str) -> None:
        self.target = target
        self.lineno = lineno
        self.operator = operator
        self.applied = False
        self.depth = 0

    def visit_FunctionDef(self, node):  # noqa: N802
        if self.depth or node.name != self.target:
            return node
        self.depth += 1
        self.generic_visit(node)
        self.depth -= 1
        return node

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Compare(self, node: ast.Compare):  # noqa: N802
        if self.operator == "compare_swap" and not self.applied \
                and node.lineno == self.lineno and self.depth:
            for i, op in enumerate(node.ops):
                if type(op) in _CMP:
                    node.ops[i] = _CMP[type(op)][0]()
                    self.applied = True
                    break
        return self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp):  # noqa: N802
        if self.operator == "arith_swap" and not self.applied \
                and node.lineno == self.lineno and self.depth:
            if type(node.op) in _ARITH:
                node.op = _ARITH[type(node.op)][0]()
                self.applied = True
        return self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant):  # noqa: N802
        if self.operator == "const_bump" and not self.applied \
                and node.lineno == self.lineno and self.depth:
            if isinstance(node.value, (int, float)) \
                    and not isinstance(node.value, bool):
                node.value = node.value + 1
                self.applied = True
        return self.generic_visit(node)

    def visit_Return(self, node: ast.Return):  # noqa: N802
        if self.operator == "return_none" and not self.applied \
                and node.lineno == self.lineno and self.depth:
            if node.value is not None:
                node.value = ast.Constant(value=None)
                self.applied = True
        return self.generic_visit(node)


def mutate_source(text: str, mutant: Mutant) -> "str | None":
    """Source with the mutant applied, or None when it could not be applied.
    `ast.unparse` is used here and nowhere else: this text is never written
    back to a real tree, so losing comments and formatting costs nothing."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    name = mutant.function.split("::", 1)[1]
    mut = _Mutator(name, mutant.lineno, mutant.operator)
    new = mut.visit(tree)
    if not mut.applied:
        return None
    ast.fix_missing_locations(new)
    try:
        return ast.unparse(new)
    except Exception:                                    # noqa: BLE001
        return None


# ── test selection: the SAME selector `change test select` already calls ────

class _NullOpts:
    """The minimal `opts` shape `resolve_idx` reads (`.json`) -- `True`
    suppresses its one informational stderr print, which is noise here."""
    json = True


def _selection_index(root: Path):
    """The index `codegraph.change.selection.select_tests` is seeded with: a
    FRESH measurement of the untouched REAL tree (never the copy: the copy
    has no `.git`, and a fresh measurement needs HEAD). Taken ONCE per probe,
    since the real tree does not move while one runs. `None` (self +
    whole_tree channels only) when the real tree cannot be freshly measured --
    a mutation probe must still run rather than hard-refuse over a repo this
    engine cannot snapshot."""
    from codegraph._core.descriptor import DescriptorError, load
    from codegraph_graph_freshness import SnapshotResolveError, resolve_idx

    # A fresh measurement shells out to `git`, which prints its own "not a
    # git repository" straight to the inherited stderr fd -- skipped for a
    # non-git target, which falls back anyway.
    if not (root / ".git").is_dir():
        return None
    scratch = None
    try:
        descriptor = load(root / "codemap.yaml", root).descriptor
        _base, _snap_dir, idx, scratch = resolve_idx(
            root, descriptor, _NullOpts(), None, None, "test mutation", fresh=True,
            need_store=False)
        return idx
    except (DescriptorError, SnapshotResolveError, OSError):
        return None
    finally:
        if scratch is not None:
            import shutil as _shutil
            _shutil.rmtree(scratch, ignore_errors=True)


def _select_tests(root: Path, relpath: str, idx) -> "list[str]":
    """Test targets for a mutant touching `relpath`, via `codegraph.change.
    selection.select_tests` -- the SAME selector `hs-code change test
    select` already calls."""
    from codegraph.change import selection
    return selection.select_tests(idx, [relpath], root=root).selected


# ── running ──────────────────────────────────────────────────────────────────

def probe(root: Path, target: Path, *, limit: int = DEFAULT_LIMIT,
          timeout: int = RUN_TIMEOUT_S, operators: "tuple[str, ...]" = OPERATORS
         ) -> ProbeReport:
    """Mutate a COPY, run its own declared test command, report the
    survivors. The real tree is hashed before and after (in a `finally`, so
    every return path is covered), with what the copy's farmed dependencies reach of
    it (`copy_runner.guard`); a difference raises rather than being reported as a
    result."""
    rep = ProbeReport()
    with guard(root, "during the mutation probe") as g:
        try:
            funcs = find_functions(root, target, limit=limit)
        except FileNotFoundError as e:
            rep.reason = str(e)
            return rep

        mutants: "list[Mutant]" = []
        for rel, fn in funcs:
            mutants.extend(candidates_for(rel, fn, operators=operators))
        rep.candidates = len(mutants)
        if not mutants:
            rep.reason = (f"no mutation site found in {len(funcs)} function(s) -- "
                          f"nothing to measure")
            return rep

        with copied_tree(root, guard=g) as work:
            rep.guard_entry_level = g.over_cap
            try:
                code, tail = run_declared(work, ["."], root=root, timeout=timeout)
            except DeclaredCommandError as e:
                rep.reason = str(e)
                return rep
            if code != 0:
                rep.reason = ("the copy's tests do not pass as-is (exit "
                              f"{code}) -- a mutant's kill cannot be told apart "
                              f"from the pre-existing failure. Last lines: {tail}")
                return rep
            rep.ran = True
            idx = _selection_index(root)

            for mutant in mutants:
                src_file = work / mutant.relpath
                try:
                    original = src_file.read_text(encoding="utf-8")
                except OSError as e:
                    rep.outcomes.append(Outcome(mutant, "error", str(e)))
                    continue
                mutated = mutate_source(original, mutant)
                if mutated is None:
                    rep.outcomes.append(Outcome(mutant, "invalid",
                                                "operator did not apply at that line"))
                    continue
                targets = _select_tests(root, mutant.relpath, idx)
                why = "" if targets else "unit_fallback"
                src_file.write_text(mutated, encoding="utf-8")
                code, tail = run_declared(work, targets or ["."], root=root, timeout=timeout)
                src_file.write_text(original, encoding="utf-8")
                if code == 0:
                    rep.outcomes.append(Outcome(mutant, "survived", "tests stayed green", why))
                elif code in (-1, -2):
                    rep.outcomes.append(Outcome(mutant, "killed",
                                                f"suite did not complete: {tail}", why))
                else:
                    rep.outcomes.append(Outcome(mutant, "killed", tail, why))
        return rep


# ── TypeScript: the builtin operators, and a project's own tool ──────────────

#: RunResult.status -> outcome; `fail` already beats a file that did not load
_TS_OUTCOME = {"pass": "survived", "fail": "killed", "timeout": "killed",
               "load_fail": "invalid", "error": "error"}


def _ts_options(root: Path, language: str) -> "dict[str, Any]":
    import test_runners
    opts = test_runners._repo_languages(root).get(language)
    return opts if isinstance(opts, dict) else {}


def _ts_index(root: Path):
    try:
        return _selection_index(root)
    except Exception:                                    # noqa: BLE001 -- selection is a narrowing, never a gate
        return None


def _suffix(rel: str) -> str:
    return Path(rel.split("::", 1)[0]).suffix


def _ts_targets(root: Path, rel: str, idx, listed: "list[str]", options: "dict[str, Any]"
                ) -> "tuple[list[str], bool]":
    """The test files a mutant of `rel` runs, and whether they are a fallback: the
    selector's, those a harness runner takes; none -> the test files of the runner unit
    owning `rel` (True: the selector reached no test from `rel` -- no static import
    edge, or no fresh index -- so a kill there is not a targeted one); none -> []."""
    import test_runners
    from codegraph._core.lang.typescript import tests
    try:
        picked = _select_tests(root, rel, idx)
    except Exception:                                    # noqa: BLE001 -- the fallback is the declared behaviour
        picked = []
    owned = sorted({t.split("::", 1)[0] for t in picked
                    if test_runners.harness_specs(root, _suffix(t))})
    if owned:
        return owned, False
    specs = test_runners.harness_specs(root)
    own = test_runners.owner(root, rel, specs)
    if own is None:
        return [], False
    unit, _lang, spec = own
    inside = [f for f in listed if (unit == "." or f.startswith(unit + "/"))
              and tests.role_of(f, options) == "test" and _suffix(f) in spec.test_exts]
    return sorted(f for f in inside if (test_runners.owner(root, f, specs) or ("",))[0] == unit), True


def probe_ts(root: Path, target: str, *, limit: int = DEFAULT_LIMIT, timeout: int = RUN_TIMEOUT_S,
             operators: "tuple[str, ...]" = (), mutator: str = "builtin") -> ProbeReport:
    """The TypeScript builtin: mutants by `mutation_ts` in ONE copy with the dependencies
    farmed in, each run through the harness runner that owns its tests; the real tree
    and every farm link's reach read again on the way out (`copy_runner.guard`)."""
    from codegraph.test import mutation_ts
    mutation_ts.require_parser()
    ops = operators or mutation_ts.OPERATORS
    rep = ProbeReport(language=mutation_ts.LANGUAGE, mutator=mutator, operators=tuple(ops))
    if not (root / target).is_dir():
        rep.reason = f"target dir not found: {root / target}"
        return rep
    options = _ts_options(root, mutation_ts.LANGUAGE)
    with guard(root, "during the mutation probe") as g:
        listed = listed_files(root)
        funcs = mutation_ts.find_functions(root, target, listed, limit=limit, options=options)
        mutants = [Mutant(f"{fn.rel}::{fn.name}", fn.rel, s.line, s.operator, s.description,
                          (s.start, s.end, s.replacement))
                   for fn in funcs for s in mutation_ts.candidates(fn, ops)]
        rep.candidates = len(mutants)
        if not mutants:
            rep.reason = (f"no mutation site found in {len(funcs)} function(s) -- "
                          f"nothing to measure")
            return rep
        idx = _ts_index(root)
        picked = {rel: _ts_targets(root, rel, idx, listed, options)
                  for rel in sorted({m.relpath for m in mutants})}
        targets = {rel: ts for rel, (ts, _) in picked.items()}
        fallback = {rel for rel, (_, fb) in picked.items() if fb}
        base = sorted({t for ts in targets.values() for t in ts})
        if not base:
            rep.reason = "no test reaches " + ", ".join(sorted(targets)) + " -- nothing to measure"
            return rep
        with copied_tree(root, guard=g) as work:
            rep.guard_entry_level = g.over_cap
            res = run_tests(work, base, root=root, timeout=timeout, away_ok=True)
            # a test another runner owns (an e2e spec importing the file) measures nothing here
            targets = {rel: [t for t in ts if t not in res.away] for rel, ts in targets.items()}
            if res.away and set(base) <= set(res.away):
                rep.reason = ("every test reaching %s is one a runner the agent runs lists (%s) -- "
                              "nothing to measure here" % (", ".join(sorted(targets)), ", ".join(res.away)))
                return rep
            if res.status != "pass":
                rep.reason = ("the copy's tests do not pass as-is -- a mutant's kill cannot be told "
                              "apart from the pre-existing failure. " + red_baseline(res, g))
                return rep
            rep.ran = True
            for m in mutants:
                if not targets[m.relpath]:
                    rep.outcomes.append(Outcome(m, "error", f"no test reaches {m.relpath}"))
                    continue
                f = work / m.relpath
                data = f.read_bytes()
                start, end, new = m.span
                mutated = mutation_ts.splice(data, start, end, new)
                # a file no test reaches has no baseline of its own to say it loads: a parse
                # error tree-sitter reads there hides whatever a mutant adds
                err = (mutation_ts.first_parse_error(data, mutation_ts.grammar_for(m.relpath))
                       if m.relpath in fallback else None)
                if err is not None:
                    rep.outcomes.append(Outcome(
                        m, "invalid", f"{m.relpath}:{err[0]}:{err[1]}: tree-sitter reads a parse "
                        f"error here and no test reaches the file -- no mutant of it can be told "
                        f"valid", "source_does_not_parse"))
                    continue
                if not mutation_ts.parses_as_well(data, mutated, mutation_ts.grammar_for(m.relpath)):
                    rep.outcomes.append(Outcome(m, "invalid", "the mutant does not parse", "does_not_parse"))
                    continue
                f.write_bytes(mutated)
                try:
                    res = run_tests(work, targets[m.relpath], root=root, timeout=timeout)
                finally:
                    f.write_bytes(data)
                status = _TS_OUTCOME[res.status]
                detail = "; ".join(res.failed) or res.tail
                rep.outcomes.append(Outcome(m, status, detail,
                                            "does_not_load" if res.status == "load_fail" else
                                            "unit_fallback" if m.relpath in fallback else ""))
    return rep


def _tool_dir(root: Path, target: str, files: "tuple[str, ...]") -> "Optional[str]":
    d = posixpath.normpath(target.strip("/") or ".")
    while True:
        if any((root / d / f).is_file() for f in files):
            return d
        if d == ".":
            return None
        d = posixpath.dirname(d) or "."


def probe_tool(root: Path, target: str, spec: Any, *, language: str) -> ProbeReport:
    """A project's own mutation tool (`kind: tool`), run in a copy from the nearest dir
    above `target` holding its config; its report read back (`mutation_reports`), the
    target's share kept."""
    import process_group
    from codegraph._core.adapter.command_adapter import require_commands_trusted
    from codegraph._core.lang import project_tool
    from codegraph._core.lang.errors import AdapterRefused
    from codegraph.test import mutation_reports
    from codegraph.test.mutation_ts import under
    rep = ProbeReport(language=language, mutator=spec.id, operators=())
    try:
        require_commands_trusted(root, f"hs-code test mutation --mutator {spec.id}", [spec.bin])
    except AdapterRefused as e:
        raise hs_family.RefusedError(str(e)) from None
    if not (root / target).is_dir():
        rep.reason = f"target dir not found: {root / target}"
        return rep
    cwd = _tool_dir(root, target, spec.detect_files)
    if cwd is None:
        raise hs_family.UsageError(
            f"test mutation --mutator {spec.id}: no {' / '.join(spec.detect_files)} in {target} "
            f"or a dir above it -- the tool runs where its config is")
    # on the real tree: Yarn writes `.pnp.cjs` gitignored, so the copy never holds it
    project_tool.refuse_pnp(root, cwd, spec.bin)
    with guard(root, "during the mutation probe") as g:
        with copied_tree(root, guard=g) as work:
            rep.guard_entry_level = g.over_cap
            exe = project_tool.find_bin(work, cwd, spec.bin)
            env = project_tool.child_env(work, cwd)
            env["TMPDIR"] = str(run_tmp(work))
            report = work / cwd / spec.report_path
            report.unlink(missing_ok=True)      # a report the copy carried is an older run's
            try:
                p = process_group.run([str(exe), *spec.argv], cwd=work / cwd, capture_output=True,
                                      text=True, timeout=spec.timeout_s, env=env)
            except subprocess.TimeoutExpired:
                rep.reason = f"{spec.bin} did not finish within {spec.timeout_s}s (timeout_s)"
                return rep
            except OSError as e:
                rep.reason = f"{spec.bin} could not start: {e}"
                return rep
            rep.tool_exit = p.returncode
            if not report.is_file():
                tail = "\n".join((p.stdout or p.stderr or "").strip().splitlines()[-8:])
                rep.reason = (f"the tool wrote no report at {posixpath.join(cwd, spec.report_path)} "
                              f"(exit {p.returncode}): {tail}")
                return rep
            try:
                found = mutation_reports.read(json.loads(report.read_text(encoding="utf-8")),
                                              spec.report_format)
            except (ValueError, mutation_reports.ReportError) as e:
                rep.reason = f"the tool's report at {posixpath.join(cwd, spec.report_path)}: {e}"
                return rep
    rep.ran = True
    for tm in found:
        rel = posixpath.normpath(posixpath.join(cwd, tm.file))
        if not under(rel, target):
            continue
        if tm.status == "excluded":
            key = tm.tool_status.lower()
            rep.excluded[key] = rep.excluded.get(key, 0) + 1
            continue
        m = Mutant(f"{rel}::{tm.start[0]}:{tm.start[1]}", rel, tm.start[0], tm.mutator,
                   f"{tm.original!r} -> {tm.replacement!r}")
        detail = "; ".join(tm.killed_by) or tm.reason or tm.tool_status
        if tm.status == "error":
            detail = f"status {tm.tool_status!r} is not one this reader maps"
        reason = ("no_coverage" if tm.no_coverage else "" if tm.status != "invalid" else
                  "does_not_parse" if tm.tool_status == "CompileError" else "does_not_load")
        rep.outcomes.append(Outcome(m, tm.status, detail, reason))
    rep.candidates = len(rep.outcomes)
    rep.operators = tuple(sorted({o.mutant.operator for o in rep.outcomes}))
    return rep


def _per_language(rep: ProbeReport) -> bool:
    return not mutator_specs.legacy_summary(rep.language, rep.mutator)


def summary(rep: ProbeReport) -> dict:
    score = rep.score()
    out = {
        "ran": rep.ran,
        "reason": rep.reason,
        "candidates": rep.candidates,
        "killed": len(rep.killed()),
        "survived": len(rep.survived()),
        "invalid": sum(1 for o in rep.outcomes if o.status == "invalid"),
        "errors": sum(1 for o in rep.outcomes if o.status == "error"),
        "score": None if score is None else round(score, 3),
        "operators": list(OPERATORS),
    }
    fallback = sum(1 for o in rep.outcomes if o.reason == "unit_fallback")
    if fallback:
        out["unit_fallback"] = fallback
    if rep.guard_entry_level:
        out["guard_entry_level"] = list(rep.guard_entry_level)
    if rep.tool_exit:
        out["tool_exit"] = rep.tool_exit
    if _per_language(rep):
        out.update({
            "language": rep.language,
            "mutator": rep.mutator,
            "operators": list(rep.operators),
            "no_coverage": sum(1 for o in rep.outcomes if o.reason == "no_coverage"),
            "excluded": {k: rep.excluded.get(k, 0) for k in ("ignored", "pending")},
            "invalid_reasons": {k: sum(1 for o in rep.outcomes if o.reason == k)
                                for k in ("does_not_parse", "does_not_load", "source_does_not_parse")},
        })
    return out


def render(rep: ProbeReport, top: int = 20) -> str:
    s = summary(rep)
    if not rep.ran:
        return "\n".join([
            "mutation probe: DID NOT RUN -- this is exit 2, not a score of 0.",
            f"  reason: {rep.reason or 'unknown'}",
            f"  candidates found: {rep.candidates}",
            "  A rate that was never measured must never read as a rate.",
        ])
    L = [
        (f"mutation probe: {s['killed']} killed / "
         f"{s['killed'] + s['survived']} measured = {s['score']:.0%}")
        if s["score"] is not None else "mutation probe: nothing measured",
        f"  candidates {s['candidates']} · invalid {s['invalid']} "
        f"· errors {s['errors']}",
    ]
    if _per_language(rep):
        L[0] = L[0].replace("mutation probe:", f"mutation probe ({rep.language}, {rep.mutator}):", 1)
        if s["no_coverage"]:
            L.append(f"  NoCoverage counted survived (no test reached): {s['no_coverage']}")
        if s["invalid_reasons"]["source_does_not_parse"]:
            L.append(f"  {s['invalid_reasons']['source_does_not_parse']} mutant(s) of a file no test "
                     f"reaches, where tree-sitter reads a parse error, counted invalid")
        if s["invalid_reasons"]["does_not_load"]:
            L.append(f"  {s['invalid_reasons']['does_not_load']} mutant(s) under which a test file did "
                     f"not load counted invalid (the Python path counts that killed)")
        if any(s["excluded"].values()):
            L.append("  outside the denominator: ignored {ignored} · pending {pending}".format(**s["excluded"]))
    if s.get("unit_fallback"):
        L.append(f"  {s['unit_fallback']} mutant(s) the test selector reached no test from ran "
                 f"a whole test set instead -- a kill there is not a targeted one")
    if s.get("tool_exit"):
        L.append(f"  the tool exited {s['tool_exit']} (its report was read; a score threshold exits "
                 f"non-zero too)")
    for r in s.get("guard_entry_level", ()):
        L.append(f"  guard: {r} watched at entry level only (over {GUARD_MAX_FILES} entries)")
    L += [
        "",
        "  This is a FLOOR, not a grade: a survivor means no selected test",
        "  pinned that behaviour -- sometimes fine, sometimes a real hole.",
        "",
    ]
    surv = rep.survived()[:top]
    if surv:
        L.append(f"  SURVIVORS ({len(rep.survived())}) -- the actual finding:")
        for o in surv:
            L.append(f"    {o.mutant.function}  line {o.mutant.lineno}")
            note = ("  (no test reached it)" if o.reason == "no_coverage" else
                    "  (may be equivalent)" if _per_language(rep) and o.mutant.operator == "const_bump"
                    else "")
            L.append(f"        {o.mutant.operator}: {o.mutant.description}{note}")
    if not rep.survived():
        L.append("  no survivors among the mutants tried.")
        L.append("  Not a clean bill: operators are one-at-a-time, only the "
                 "richest functions were tried, and selection is approximate.")
    return "\n".join(L)


# ── CLI ──────────────────────────────────────────────────────────────────────

def add_arguments(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("target", help="directory (repo-relative) to mutate")
    sp.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                    help=f"how many functions to mutate (default {DEFAULT_LIMIT})")
    sp.add_argument("--timeout", type=int, default=RUN_TIMEOUT_S,
                    help=f"per-run wall-clock ceiling in seconds "
                         f"(default {RUN_TIMEOUT_S})")
    sp.add_argument("--operators", default=None,
                    help="comma-separated subset of the language's builtin operators (" + "; ".join(
                        f"{k}: {','.join(v)}" for k, v in sorted(mutator_specs.BUILTIN.items()))
                    + "); default: the mutator row's")
    sp.add_argument("--language", default=None,
                    help="the language pack to mutate (default: the one enabled pack owning "
                         "files under TARGET_DIR)")
    sp.add_argument("--mutator", default=None,
                    help="a `mutators:` row of the language (default: its first, the builtin)")
    sp.add_argument("--top", type=int, default=20)


def _mutation_args(ap: argparse.ArgumentParser) -> None:
    ap.epilog = ('A survivor RATE, never a gate. Runs the selected tests inside a COPY with no .git: a test file a harness runner claims (vitest, jest) through that runner, its installed dependencies farmed into the copy; any other through the repo\'s OWN declared domains.test.command. A selected test that needs git goes red at the BASELINE (exit 2), never a false "survived". A language pack\'s mutators: rows name what mutates (--mutator): the harness\'s own operators (builtin), or the project\'s tool read back from its report.')
    add_arguments(ap)


def language_of(root: Path, target: str) -> str:
    """The one enabled pack with a `mutators:` row owning files under `target` (the
    copy's own file list); two of them is a `--language` to name. None owns any: Python
    when it is enabled, else the first enabled pack."""
    import test_runners
    from codegraph._core.lang import registry
    from codegraph.test.mutation_ts import under
    enabled = test_runners.enabled_languages(root) or {registry.DEFAULT_ID}
    packs = [p for p in registry.packs() if p.id in enabled and mutator_specs.load(root, p.id)]
    listed = [r for r in listed_files(root) if under(r, target)]
    owning = [p.id for p in packs if any(p.owns(r) for r in listed)]
    if len(owning) > 1:
        raise hs_family.UsageError(
            f"test mutation: {target} holds files of {', '.join(owning)} -- name one with "
            f"--language")
    if owning:
        return owning[0]
    return registry.default_of(packs).id if packs else registry.DEFAULT_ID


def _ops(args: argparse.Namespace, language: str, spec: Any) -> "tuple[str, ...]":
    if args.operators is None:
        return spec.operators
    known = mutator_specs.BUILTIN.get(language, ())
    ops = tuple(o.strip() for o in args.operators.split(",") if o.strip())
    unknown = [o for o in ops if o not in known]
    if unknown:
        raise hs_family.UsageError(
            f"test mutation: unknown operator(s) {unknown}; known: {list(known)}")
    return ops


def _row(o: Outcome, rep: ProbeReport) -> dict:
    row = {"function": o.mutant.function, "line": o.mutant.lineno,
           "operator": o.mutant.operator, "status": o.status, "detail": o.detail}
    if o.reason and (_per_language(rep) or o.reason == "unit_fallback"):
        row["reason"] = o.reason
    if _per_language(rep):
        if rep.mutator == "builtin" and o.mutant.operator == "const_bump":
            row["equivalent_prone"] = True
    return row


def _mutation(args: argparse.Namespace) -> int:
    root, opts = args.ctx.root, args.opts
    root = Path(root).resolve()
    as_json = bool(getattr(opts, "json", False))
    given = Path(args.target)
    if given.is_absolute():
        try:
            given = given.resolve().relative_to(root)
        except ValueError:
            raise hs_family.UsageError(
                f"test mutation: {args.target} is outside the repo {root}") from None
    rel = posixpath.normpath(given.as_posix().strip("/") or ".")
    target = root / rel
    language = args.language or language_of(root, rel)
    try:
        spec = mutator_specs.pick(root, language, args.mutator)
    except mutator_specs.MutatorError as e:
        raise hs_family.UsageError(f"test mutation: {e}") from None
    if spec.kind == "tool" and args.operators is not None:
        raise hs_family.UsageError(
            f"test mutation: --mutator {spec.id} is a tool -- it mutates by its own config, "
            f"--operators is not its to take")

    try:
        if spec.kind == "tool":
            rep = probe_tool(root, rel, spec, language=language)
        else:
            from codegraph._core.lang import dispatch
            try:
                impl = dispatch.implementation(language, "test.mutation", repo=root)
            except dispatch.DispatchError:
                raise hs_family.UsageError(
                    f"test mutation: {language} has no builtin operators here -- name its tool "
                    f"with --mutator") from None
            ops = _ops(args, language, spec)
            rep = (probe(root, target, limit=args.limit, timeout=args.timeout, operators=ops)
                   if impl is None else
                   impl(root, rel, limit=args.limit, timeout=args.timeout, operators=ops, mutator=spec.id))
    except (OSError, RuntimeError) as e:
        raise hs_family.UsageError(f"test mutation: {e}") from e

    if as_json:
        print(json.dumps({
            "summary": summary(rep),
            "outcomes": [_row(o, rep) for o in rep.outcomes],
        }, sort_keys=True, ensure_ascii=False))
    else:
        print(render(rep, top=args.top))

    return 2 if not rep.ran else 0


MUTATION = Command(add_args=_mutation_args, run=_mutation)
