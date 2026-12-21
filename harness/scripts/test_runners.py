"""Test runners as data on a language pack.

The bin's `harness/data/hs-code-languages.yaml` carries `runners:` on a pack row; a
repo adds or overrides runners under `languages.<id>.runners` in its `codemap.yaml`
(`{<runner id>: {<fields>}}` — a known id overrides fields, a new id is a whole row).
Repo-declared runners come first, in declared order, then the bin's. Every key is
checked here, for both sources: a mistyped key would otherwise read as nothing.

`argv` holds the literal `"{targets}"` exactly once, as its own item; it expands to
one argv item per target (the `domains.test.command` contract, same wording).

Stdlib + `yaml_io` only: `detect_techstack`, the hs:test scripts and `hs_run_cook`
import this without the code-graph engine.
"""
from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

PLACEHOLDER = "{targets}"
BOOK = Path(__file__).resolve().parents[1] / "data" / "hs-code-languages.yaml"
EXECUTORS = ("agent", "harness")
_KEYS = frozenset({"id", "executor", "detect", "argv", "target_mode", "select", "empty_ok",
                   "result", "coverage", "test_exts", "bin", "type", "write_flags",
                   "config_inputs", "outputs", "serial"})
_DETECT_KEYS = frozenset({"files", "deps", "package_json_key", "config_lookup"})
_LOOKUPS = ("cwd_only", "walk_up")
#: what the harness reads back from a run it executes
_FORMATS = ("jest-json", "junit")
#: test-policy test types a harness-run runner may report as (its check is `<type>/<id>`)
_TYPES = ("unit", "integration", "component", "e2e", "smoke", "regression")
RESULT = "{result}"
#: the verb that runs a `harness`-executor runner (`codegraph.test.run`)
HARNESS_VERB = ("hs-code", "test", "run")
HARNESS_EXIT_NOTE = (
    "`hs-code test run` exits 0 PASS or SKIP, 1 FAIL (a declared test file not on disk "
    "yet is a FAIL naming it -- write it), 2 BROKEN (the runner never got to run tests: "
    "fix its setup), 3 BLOCKED (a test no runner lists, or a run of no test)")
_SELECT_KEYS = frozenset({"list_argv", "exclude_flag", "list_format", "list_env"})
#: what a list step prints: a JSON list of paths or `{file}` objects, or Playwright's JSON
#: reporter (`suites[].file` relative to `config.rootDir`)
LIST_FORMATS = ("paths", "playwright-json")
_EMPTY_KEYS = frozenset({"flag", "rc"})
_RESULT_KEYS = frozenset({"format", "out"})
_COVERAGE_KEYS = frozenset({"flags", "provider_key", "lcov_sf_base", "never_reported"})
_TARGET_MODES = ("path", "substring_ci", "regex")
_SERIAL_KEYS = frozenset({"argv", "helper", "render", "refuse_files"})
#: how a serial helper reaches the run: as it is, or rendered over the unit's own config
_RENDERS = ("none", "user_config")
#: the bin-owned files a serial run hands its runner (`serial.helper:` names one)
HELPERS = Path(__file__).resolve().parent / "codegraph" / "test" / "runner_helpers"


def _strs(row: Mapping, key: str, at: str) -> "tuple[str, ...]":
    v = row.get(key, [])
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
        raise RunnerError("%s: `%s:` must be a list of strings" % (at, key))
    return tuple(v)


class RunnerError(ValueError):
    """A runner row that does not satisfy this module's contract."""


@dataclass(frozen=True)
class RunnerSpec:
    id: str
    executor: str
    argv: "tuple[str, ...]"
    target_mode: str = "path"
    detect: Mapping[str, Any] = field(default_factory=dict)
    select: Mapping[str, Any] = field(default_factory=dict)
    empty_ok: Mapping[str, Any] = field(default_factory=dict)
    result: Mapping[str, Any] = field(default_factory=dict)
    coverage: Mapping[str, Any] = field(default_factory=dict)
    test_exts: "tuple[str, ...]" = ()
    #: the executable under `node_modules/.bin` (harness runners); the argv follows it
    bin: str = ""
    #: the test-policy type its check reports as: `<type>/<id>`
    type: str = "unit"
    #: argv items that make a run write into the tree (snapshot update): refused
    write_flags: "tuple[str, ...]" = ()
    #: repo files (globs, unit-relative) whose content the result depends on
    config_inputs: "tuple[str, ...]" = ()
    #: unit-relative dirs a run writes on purpose (coverage): not inputs, not restored
    outputs: "tuple[str, ...]" = ()
    #: the ordered one-file-after-another run a bisect replays (`{}`: none declared)
    serial: Mapping[str, Any] = field(default_factory=dict)


def fingerprint(spec: RunnerSpec) -> str:
    """What a run of `spec` ran under: an argv loosened for a run and put back is another
    spec. `serial` is left out: only a bisect runs it, and a check line recorded before a
    runner declared one must not read as stale."""
    import dataclasses
    import hashlib
    import json
    fields = dataclasses.asdict(spec)
    fields.pop("serial")
    return hashlib.sha256(json.dumps(fields, sort_keys=True, default=str)
                          .encode()).hexdigest()[:16]


def helper_path(spec: RunnerSpec) -> Path:
    """The bin file `spec`'s serial run hands its runner."""
    return HELPERS / str(spec.serial["helper"])


def _serial(row: Mapping, at: str) -> dict:
    s = _sub(row, "serial", _SERIAL_KEYS, at)
    if not s:
        return {}
    argv = check_argv(s.get("argv"), "%s `serial.argv:`" % at)
    if not any(RESULT in a for a in argv):
        raise RunnerError("%s: `serial.argv:` writes the result where it says \"%s\" — the "
                          "probe's verdict is read from that file" % (at, RESULT))
    helper = s.get("helper")
    if (not isinstance(helper, str) or not helper or "/" in helper or "\\" in helper
            or helper.startswith(".") or not (HELPERS / helper).is_file()):
        raise RunnerError("%s: `serial.helper:` must be the bare name of a file in %s, got %r"
                          % (at, HELPERS, helper))
    render_as = s.get("render", "none")
    if render_as not in _RENDERS:
        raise RunnerError("%s: `serial.render:` must be one of %s" % (at, ", ".join(_RENDERS)))
    return {"argv": argv, "helper": helper, "render": render_as,
            "refuse_files": _strs(s, "refuse_files", "%s `serial`" % at)}


def check_argv(argv: Any, at: str) -> "tuple[str, ...]":
    """`argv` as a tuple, or `RunnerError` naming what breaks the `{targets}` contract
    (shared with `domains.test.command`, which delegates here)."""
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise RunnerError("%s: must be a list of strings, got %r" % (at, argv))
    exact = sum(a == PLACEHOLDER for a in argv)
    embedded = [a for a in argv if a != PLACEHOLDER and PLACEHOLDER in a]
    if embedded:
        raise RunnerError("%s: \"%s\" must be its own argv item, not embedded inside %r"
                          % (at, PLACEHOLDER, embedded[0]))
    if not exact:
        raise RunnerError("%s: missing the \"%s\" placeholder item" % (at, PLACEHOLDER))
    if exact > 1:
        raise RunnerError("%s: \"%s\" must appear exactly once, found %d"
                          % (at, PLACEHOLDER, exact))
    return tuple(argv)


def _sub(row: Mapping, key: str, keys: frozenset, at: str) -> dict:
    v = row.get(key, {})
    if not isinstance(v, dict):
        raise RunnerError("%s: `%s:` must be a mapping" % (at, key))
    unknown = sorted(set(v) - keys)
    if unknown:
        raise RunnerError("%s: `%s:` unknown key(s) %s; valid: %s"
                          % (at, key, ", ".join(unknown), ", ".join(sorted(keys))))
    return dict(v)


def parse_row(row: Any, at: str) -> RunnerSpec:
    """One whole runner row, every key checked."""
    if not isinstance(row, dict):
        raise RunnerError("%s must be a mapping" % at)
    rid = row.get("id")
    if not isinstance(rid, str) or not rid:
        raise RunnerError("%s: `id:` must be a non-empty string" % at)
    at = "%s (%s)" % (at, rid)
    unknown = sorted(set(row) - _KEYS)
    if unknown:
        raise RunnerError("%s: unknown key(s) %s; valid: %s"
                          % (at, ", ".join(unknown), ", ".join(sorted(_KEYS))))
    if row.get("executor") not in EXECUTORS:
        raise RunnerError("%s: `executor:` must be one of %s, got %r"
                          % (at, ", ".join(EXECUTORS), row.get("executor")))
    mode = row.get("target_mode", "path")
    if mode not in _TARGET_MODES:
        raise RunnerError("%s: `target_mode:` must be one of %s" % (at, ", ".join(_TARGET_MODES)))
    exts = row.get("test_exts", [])
    if not isinstance(exts, list) or not all(isinstance(e, str) and e.startswith(".") for e in exts):
        raise RunnerError("%s: `test_exts:` must be a list of suffixes like '.py'" % at)
    empty_ok = _sub(row, "empty_ok", _EMPTY_KEYS, at)
    if "rc" in empty_ok and not isinstance(empty_ok["rc"], int):
        raise RunnerError("%s: `empty_ok.rc:` must be an integer exit code" % at)
    argv = check_argv(row.get("argv"), "%s `argv:`" % at)
    detect = _sub(row, "detect", _DETECT_KEYS, at)
    if detect.get("config_lookup", "cwd_only") not in _LOOKUPS:
        raise RunnerError("%s: `detect.config_lookup:` must be one of %s" % (at, ", ".join(_LOOKUPS)))
    result = _sub(row, "result", _RESULT_KEYS, at)
    if "format" in result and result["format"] not in _FORMATS:
        raise RunnerError("%s: `result.format:` must be one of %s" % (at, ", ".join(_FORMATS)))
    select = _sub(row, "select", _SELECT_KEYS, at)
    if select.get("list_format", "paths") not in LIST_FORMATS:
        raise RunnerError("%s: `select.list_format:` must be one of %s" % (at, ", ".join(LIST_FORMATS)))
    env = select.get("list_env", {})
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise RunnerError("%s: `select.list_env:` must map a variable to its value ({list}: the list file)" % at)
    rtype = row.get("type", "unit")
    if rtype not in _TYPES:
        raise RunnerError("%s: `type:` must be one of %s" % (at, ", ".join(_TYPES)))
    if row["executor"] == "harness" and not (result.get("format") and any(RESULT in a for a in argv)):
        raise RunnerError("%s: a harness-run runner names `result.format:` and writes it where "
                          "`argv:` says \"%s\" — the verdict is read from that file" % (at, RESULT))
    return RunnerSpec(id=rid, executor=row["executor"], argv=argv, target_mode=mode,
                      detect=detect, select=select, empty_ok=empty_ok,
                      result=result, coverage=_sub(row, "coverage", _COVERAGE_KEYS, at),
                      test_exts=tuple(exts), bin=str(row.get("bin") or ""), type=rtype,
                      write_flags=_strs(row, "write_flags", at),
                      config_inputs=_strs(row, "config_inputs", at), outputs=_strs(row, "outputs", at),
                      serial=_serial(row, at))


def parse_rows(raw: Any, at: str) -> "tuple[RunnerSpec, ...]":
    """A pack row's `runners:` list; ids unique."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise RunnerError("%s: `runners:` must be a list of runner rows" % at)
    out = [parse_row(r, "%s runners[%d]" % (at, i)) for i, r in enumerate(raw, 1)]
    ids = [s.id for s in out]
    if len(set(ids)) != len(ids):
        raise RunnerError("%s: `runners:` declares a runner id twice" % at)
    return tuple(out)


def _yaml(path: Path) -> Any:
    import yaml_io
    return yaml_io.safe_load(path.read_text(encoding="utf-8"))


def _bin_book() -> "list[dict]":
    return [r for r in (_yaml(BOOK) or {}).get("languages") or [] if isinstance(r, dict)]


def _bin_rows(language: str) -> "list[dict]":
    for row in _bin_book():
        if row.get("id") == language:
            return list(row.get("runners") or [])
    return []


def _repo_languages(root: Optional[Path]) -> dict:
    if root is None or not (Path(root) / "codemap.yaml").is_file():
        return {}
    return (_yaml(Path(root) / "codemap.yaml") or {}).get("languages") or {}


def _repo_rows(block: Any, language: str) -> "dict[str, dict]":
    if block is None:
        return {}
    if not isinstance(block, dict):
        raise RunnerError("codemap.yaml languages.%s.runners: must be a mapping "
                          "{<runner id>: {<fields>}}" % language)
    for rid, fields in block.items():
        if not isinstance(fields, dict) or "id" in fields:
            raise RunnerError("codemap.yaml languages.%s.runners.%s: must be a mapping of "
                              "fields (the key is the id)" % (language, rid))
    return {str(k): dict(v) for k, v in block.items()}


def merge(language: str, block: Any) -> "tuple[RunnerSpec, ...]":
    """`language`'s runners with a repo's `languages.<language>.runners` block (None:
    the bin's alone), repo-declared first; every merged row checked (`RunnerError`).
    A repo field set over a bin row of the same id replaces that field."""
    bin_rows = {r.get("id"): r for r in _bin_rows(language) if isinstance(r, dict)}
    repo = _repo_rows(block, language)
    rows = [dict(bin_rows.get(rid, {}), **fields, id=rid) for rid, fields in repo.items()]
    rows += [r for rid, r in bin_rows.items() if rid not in repo]
    at = "languages.%s" % language
    return tuple(parse_row(r, "%s runners.%s" % (at, r["id"])) for r in rows)


def load(root: Optional[Path], language: str) -> "tuple[RunnerSpec, ...]":
    """`language`'s runners for the repo at `root` (None: the bin's alone)."""
    return merge(language, (_repo_languages(root).get(language) or {}).get("runners"))


def scoped_to_a_dir(spec: RunnerSpec) -> bool:
    """An agent-run runner set up by a directory (`detect`): it claims only what lies under
    one, never a language's tests at large."""
    return spec.executor == "agent" and bool(spec.detect)


def pick(language: str, root: Optional[Path] = None) -> Optional[RunnerSpec]:
    """The runner `language` uses in the repo at `root`: the first one not `scoped_to_a_dir`
    (else the first), or None."""
    specs = load(root, language)
    return next((s for s in specs if not scoped_to_a_dir(s)), specs[0] if specs else None)


def _languages(root: Optional[Path]) -> "list[str]":
    """Every language a runner is declared for: the bin's, then the repo's own."""
    langs = [str(r.get("id")) for r in _bin_book() if r.get("runners")]
    return langs + [str(k) for k, v in _repo_languages(root).items()
                    if k not in langs and isinstance(v, dict) and v.get("runners")]


def enabled_languages(root: Optional[Path]) -> "set[str]":
    """The language packs `root`'s codemap.yaml enables (`languages:` keys)."""
    return {str(k) for k in _repo_languages(root)}


def harness_specs_of(languages: Any) -> "list[tuple[str, RunnerSpec]]":
    """The `harness`-executor runners a code map's `languages:` block (read at any commit)
    enables -- each language's bin rows with the block's own over them."""
    if not isinstance(languages, dict):
        return []
    out: "list[tuple[str, RunnerSpec]]" = []
    for lang, v in sorted(languages.items()):
        block = v.get("runners") if isinstance(v, dict) else None
        out += [(str(lang), s) for s in merge(str(lang), block) if s.executor == "harness"]
    return out


def all_specs(root: Optional[Path]) -> "list[tuple[str, RunnerSpec]]":
    """(language, runner) for every runner of every language, in `load` order."""
    return [(lang, s) for lang in _languages(root) for s in load(root, lang)]


def _package_json(root: Path, d: str) -> dict:
    import json
    try:
        doc = json.loads((Path(root) / d / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def detected(root: Path, d: str, spec: RunnerSpec) -> bool:
    """`spec` is set up in the directory `d` of `root`: one of its `detect.files`, its
    `package_json_key`, or one of its `deps` in that directory's package.json."""
    det = spec.detect
    if any((Path(root) / d / f).is_file() for f in det.get("files") or ()):
        return True
    pj = _package_json(root, d)
    if det.get("package_json_key") and det["package_json_key"] in pj:
        return True
    deps = {**(pj.get("dependencies") or {}), **(pj.get("devDependencies") or {})}
    return any(x in deps for x in det.get("deps") or ())


def harness_inputs(root: Path, lang: str) -> "tuple[tuple[str, ...], tuple[str, ...]]":
    """(config_inputs, outputs) over every runner of `lang` the harness runs: what a
    coverage line -- one over all of them -- depends on and writes."""
    specs = [s for lang_id, s in harness_specs(root) if lang_id == lang]
    return (tuple(sorted({g for s in specs for g in s.config_inputs})),
            tuple(sorted({o for s in specs for o in s.outputs})))


def owner(root: Path, rel: str, specs: "Sequence[tuple[str, RunnerSpec]]"
          ) -> "Optional[tuple[str, str, RunnerSpec]]":
    """(unit dir, language, runner): the nearest directory above `rel` (repo-relative)
    where one of `specs` is `detected`, the first of `specs` winning in a directory."""
    import posixpath
    rel = posixpath.normpath(str(rel))
    if posixpath.isabs(rel) or rel == ".." or rel.startswith("../"):
        return None
    d = posixpath.dirname(rel) or "."
    while True:
        for lang, spec in specs:
            if detected(root, d, spec):
                return d, lang, spec
        if d == ".":
            return None
        d = posixpath.dirname(d) or "."


def dir_agents(root: Optional[Path]) -> "list[tuple[str, RunnerSpec]]":
    """The `scoped_to_a_dir` runners of every language."""
    return [(lang, s) for lang, s in all_specs(root) if scoped_to_a_dir(s)]


def agent_owner(root: Optional[Path], target: str,
                specs: "Optional[Sequence[tuple[str, RunnerSpec]]]" = None
                ) -> "Optional[tuple[str, RunnerSpec]]":
    """(unit dir, runner): the `scoped_to_a_dir` runner set up nearest above `target`
    (repo-relative) among `specs` (default: `dir_agents`) claiming its suffix -- None when
    none is, or for a target outside the repo."""
    if root is None:
        return None
    suffix = Path(str(target)).suffix
    mine = [(lang, s) for lang, s in (dir_agents(root) if specs is None else specs) if suffix in s.test_exts]
    found = owner(Path(root), str(target), mine) if mine else None
    return (found[0], found[2]) if found else None


def harness_specs(root: Optional[Path], suffix: Optional[str] = None
                  ) -> "list[tuple[str, RunnerSpec]]":
    """The `harness`-executor runners, those claiming `suffix` when one is given."""
    return [(lang, s) for lang, s in all_specs(root) if s.executor == "harness"
            and (suffix is None or suffix in s.test_exts)]


def harness_command(targets: "Optional[Sequence[str]]" = None, *, plan: Any = None,
                    phase: Optional[str] = None, root: Optional[Path] = None) -> str:
    """What an agent types to have the harness run `targets` (None: every test); with
    `--rops` where `root` runs its tests on an hs-rops host (`rops_route.remote_args`)."""
    import rops_route
    argv = list(HARNESS_VERB) + (["--targets", *map(str, targets)] if targets else ["--all"])
    if root is not None:
        argv += rops_route.remote_args(Path(root))
    if plan:
        argv += ["--plan", str(plan), "--phase", str(phase)]
    return render(argv)


def harness_runs(root: Optional[Path], target: str) -> bool:
    """A harness runner claims `target`'s suffix and is set up above it in `root`."""
    specs = harness_specs(root, Path(str(target)).suffix)
    return bool(specs) and root is not None and owner(Path(root), str(target), specs) is not None


def commands(root: Optional[Path], targets: Sequence[str], *, plan: Any = None,
             phase: Optional[str] = None, harness: bool = True) -> "tuple[list[str], list[str]]":
    """One rendered command per language whose runner claims a target's suffix
    (`test_exts`), in first-target order, and every target no runner claims. A target
    a harness runner owns joins one `hs-code test run` (`--plan --phase` when given):
    the harness picks each one's runner itself. A target under a directory a
    `scoped_to_a_dir` runner is set up in (`agent_owner`) gets that runner, run from there
    in a subshell (commands are joined). `harness` False: the targets are ones a harness
    run already left out, so none goes back to it."""
    groups, unclaimed = _groups(root, targets, harness)
    return [harness_command(ts, plan=plan, phase=phase, root=root) if s is None
            else _from_unit(s, unit, ts) for s, unit, ts in groups], unclaimed


def command_runners(root: Optional[Path], targets: Sequence[str]) -> "list[Optional[RunnerSpec]]":
    """The runner of each of `commands`' commands, in order (None: the harness's run)."""
    return [s for s, _u, _ts in _groups(root, targets, True)[0]]


def _groups(root: Optional[Path], targets: Sequence[str], harness: bool
            ) -> "tuple[list[tuple[Optional[RunnerSpec], str, list[str]]], list[str]]":
    specs = [s for s in (pick(lang, root) for lang in _languages(root)) if s is not None]
    agents = dir_agents(root)
    groups: "dict[tuple[str, str], tuple[Optional[RunnerSpec], str, list[str]]]" = {}
    unclaimed: "list[str]" = []
    for t in targets:
        if harness and harness_runs(root, str(t)):
            groups.setdefault(("", ""), (None, ".", []))[2].append(str(t))
            continue
        found = agent_owner(root, str(t), agents)
        unit, spec = found if found else (".", next(
            (s for s in specs if s.executor == "agent" and Path(str(t)).suffix in s.test_exts), None))
        if spec is None:
            unclaimed.append(str(t))
        else:
            groups.setdefault((spec.id, unit), (spec, unit, []))[2].append(str(t))
    return list(groups.values()), unclaimed


def _from_unit(spec: RunnerSpec, unit: str, targets: Sequence[str]) -> str:
    """`spec`'s command over `targets`, run from `unit` (repo-relative) with targets relative
    to it."""
    import posixpath
    if unit == ".":
        return render(scoped_argv(spec, targets))
    return "(cd %s && %s)" % (shlex.quote(unit), render(scoped_argv(
        spec, [posixpath.relpath(str(t), unit) for t in targets])))


def require(root: Optional[Path], language: str, runner_id: str, *, tool: str) -> RunnerSpec:
    """`tool` only drives `runner_id`; a repo whose runner is another one is refused by
    name rather than handed a run of the wrong tool."""
    spec = pick(language, root)
    if spec is None or spec.id != runner_id:
        import hs_family
        raise hs_family.RefusedError(
            "%s drives %s only; this repo's %s runner is %s (languages.%s.runners in "
            "codemap.yaml) — nothing run" % (tool, runner_id, language,
                                             spec.id if spec else "not declared", language))
    return spec


def scoped_argv(spec: RunnerSpec, targets: Sequence[str]) -> "list[str]":
    """`spec.argv` with its `{targets}` item replaced by one item per target; a `regex`
    runner gets each as a pattern matching that file's path alone."""
    if not targets:
        raise ValueError("scoped_argv: at least one target is required")
    items = [_as_pattern(str(t)) if spec.target_mode == "regex" else str(t) for t in targets]
    out: "list[str]" = []
    for a in spec.argv:
        out.extend(items) if a == PLACEHOLDER else out.append(a)
    return out


def _as_pattern(target: str) -> str:
    """A path as a pattern matched against absolute paths: escaped, anchored at a `/` and the
    end (`a.spec.ts` is neither `xa.spec.ts` nor `a.spec.tsx`)."""
    import re
    return ("" if target.startswith("/") else "/") + re.escape(target) + "$"


def render(argv: Sequence[str]) -> str:
    return shlex.join(list(argv))
