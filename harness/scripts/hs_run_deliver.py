#!/usr/bin/env python3
"""hs_run_deliver.py — the `deliver` domain's verb entry point for hs-run.

Answers one question: where does an A-to-Z delivery run stand. The run's position is
projected from its own append-only ledger (`deliver_ledger.project`), never from a
conversation, so a run started in one session resumes in the next.

Every envelope carries the merged stop list (`stops`) and the tracker the run reports to
(`tracker`): `forge` when `hs:forge` is live, otherwise `backlog` — the tracker falls back
to BACKLOG.md through `backlog_register.py` while the forge skill is off.

Ladder, first match wins:

  policy_unreadable  the stop list cannot be assembled without loosening it   rung 2
  no_run             no open ledger under plans/ (or none at --run)           rung 10
  run_ambiguous      several open runs; name one with --run                   rung 10
  ledger_broken      a ledger line does not parse                             rung 2
  awaiting_owner     a stop is open — only the owner's answer resumes         rung 10
  lock_pending       gate 1 (scope + Done) not confirmed                      rung 10
  prereqs_pending    gate 2 open: listed items still missing, or not closed   rung 10
  handoff_pending    where=handoff and the goal package is not written        rung 10
  executing          gate 3: pieces running, or none dispatched yet           rung 10
  verify_pending     every piece done; verify, isolated review, report        rung 10
  delivered_partial  reported as partial                                      rung 1
  delivered          reported in full                                         rung 0

An open stop outranks every gate because any gate can raise one, and continuing past it is
the one thing the run must not do. The engine REPORTS: it never records a gate, approves,
or pushes. Writes go through `deliver_ledger.py record`.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import attrs as _attrs

import deliver_ledger
import deliver_stops
import disabled_skills
import hs_run_next_command

import hs_run  # noqa: E402
from hs_run import EXIT_BROKEN, EXIT_DONE, EXIT_FINDINGS, EXIT_NEEDS_MODEL  # noqa: E402

_RECORD = "python3 \"${HARNESS_BIN_ROOT:-.}\"/harness/scripts/deliver_ledger.py record"


@_attrs.frozen(kw_only=True)
class SkillState:
    """Where a skill the run composes stands: live, disabled (with its stash), unknown."""

    skill: str
    status: str
    stash_path: str = ""
    error: str = ""

    def as_dict(self) -> dict:
        out = {"skill": self.skill, "status": self.status, "stash_path": self.stash_path}
        if self.error:
            out["error"] = self.error
        return out


@_attrs.frozen(kw_only=True)
class Tracker:
    """Where out-of-scope findings and lifecycle moves go: the forge, or BACKLOG.md."""

    kind: str
    via: str
    why: str = ""

    def as_dict(self) -> dict:
        out = {"kind": self.kind, "via": self.via}
        if self.why:
            out["why"] = self.why
        return out


def _skill_state(root: Path, name: str) -> dict:
    sources = disabled_skills.default_sources(str(root))
    try:
        state = disabled_skills.status(name, sources)
        stash = disabled_skills.stash_path(name, sources) if state == "disabled" else None
    except Exception as exc:  # noqa: BLE001 — a skill lookup never sinks the report
        return SkillState(skill=name, status="unknown", error=str(exc)).as_dict()
    return SkillState(skill=name, status=state, stash_path=str(stash or "")).as_dict()


def _tracker(root: Path) -> dict:
    forge = _skill_state(root, "forge")
    if forge["status"] == "live":
        return Tracker(kind="forge", via="hs:forge").as_dict()
    return Tracker(kind="backlog", via="backlog_register.py",
                   why="hs:forge is %s" % forge["status"]).as_dict()


def _open_runs(root: Path) -> list:
    out: list[Path] = []
    plans = root / "plans"
    if not plans.is_dir():
        return out
    for led in sorted(plans.glob("*/" + deliver_ledger.LEDGER_NAME)):
        try:
            snap = deliver_ledger.project(deliver_ledger.read(led))
        except deliver_ledger.LedgerBroken:
            out.append(led.parent)  # broken is not closed — surface it
            continue
        if not snap.reported:
            out.append(led.parent)
    return out


def _rel(root: Path, p: Path) -> str:
    try:
        return str(p.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(p)


def _next(ns) -> dict:
    return hs_run_next_command.finalize(_cmd_next_impl(ns.run, ns.ctx.root))


NEXT = hs_run.verb(_next, options=("run",),
                   helps={"run": "the run dir (default: the one open run under plans/)"})


def _cmd_next_impl(run, root: Path) -> dict:
    root = Path(root)
    base: dict[str, Any] = {"tracker": _tracker(root)}
    try:
        stops = deliver_stops.load(root)
    except deliver_stops.StopsUnreadable as exc:
        return hs_run.StepResult(
            state="policy_unreadable", exit_code=EXIT_BROKEN,
            next_action="STOP — the stop list cannot be assembled without loosening it "
                        "(%s); fix the project's docs/deliver-stops.yaml (it may only "
                        "`add:`) before any run continues" % exc,
            warnings=[str(exc)], extra=dict(base)).as_dict()
    base["stops"] = [s.as_dict() for s in stops]

    if run:
        run_dir = Path(run) if Path(run).is_absolute() else root / run
        if not deliver_ledger.ledger_path(run_dir).is_file():
            rel = _rel(root, run_dir)
            return hs_run.StepResult(
                state="no_run", exit_code=EXIT_NEEDS_MODEL,
                next_action="no ledger at %s — open the run with `%s --run %s --event "
                            "opened --set decide=ask-all|defaults --set "
                            "where=here|handoff`, then run gate 1" % (rel, _RECORD, rel),
                extra=dict(base)).as_dict()
    else:
        runs = _open_runs(root)
        if not runs:
            return hs_run.StepResult(
                state="no_run", exit_code=EXIT_NEEDS_MODEL,
                next_action="no open delivery run under plans/ — pick a run dir "
                            "(plans/<stamp>-<slug>/), record `opened` with `%s`, then "
                            "run gate 1" % _RECORD,
                extra=dict(base)).as_dict()
        if len(runs) > 1:
            return hs_run.StepResult(
                state="run_ambiguous", exit_code=EXIT_NEEDS_MODEL,
                next_action="%d open runs — name one with --run" % len(runs),
                extra=dict(base, runs=[_rel(root, r) for r in runs])).as_dict()
        run_dir = runs[0]
    base["run"] = _rel(root, run_dir)

    try:
        snap = deliver_ledger.project(
            deliver_ledger.read(deliver_ledger.ledger_path(run_dir)))
    except deliver_ledger.LedgerBroken as exc:
        return hs_run.StepResult(
            state="ledger_broken", exit_code=EXIT_BROKEN,
            next_action="STOP — %s; the run's position cannot be read. Repair the line "
                        "by hand (the ledger is append-only, never regenerated)" % exc,
            warnings=[str(exc)], extra=dict(base, broken_lines=exc.lines)).as_dict()
    base.update(decide=snap.decide, where=snap.where)

    if snap.open_stops:
        return hs_run.StepResult(
            state="awaiting_owner", exit_code=EXIT_NEEDS_MODEL,
            next_action="a stop is open (%s) — state what is done, what blocks and the "
                        "option you recommend, ask the owner, and record `resume` with "
                        "the answer; nothing continues before that"
                        % ", ".join(s["stop"] for s in snap.open_stops),
            extra=dict(base, open_stops=snap.open_stops)).as_dict()
    if not snap.locked:
        return hs_run.StepResult(
            state="lock_pending", exit_code=EXIT_NEEDS_MODEL,
            next_action="gate 1 — run hs:goal-warmup to an approved contract, then "
                        "record `locked` with the brief path",
            extra=dict(base, goal_warmup=_skill_state(root, "goal-warmup"),
                       advise=_skill_state(root, "advise"))).as_dict()
    if not snap.prepared:
        missing = snap.missing()
        if missing:
            action = ("gate 2 — still missing: %s; re-check each without side effects, "
                      "record `ready` or the owner's `waived`, then `prepared`"
                      % ", ".join(missing))
        else:
            action = ("gate 2 — list every input the run cannot obtain alone (`need`), "
                      "or record `prepared` when there is none")
        return hs_run.StepResult(
            state="prereqs_pending", exit_code=EXIT_NEEDS_MODEL, next_action=action,
            extra=dict(base, missing=missing, waived=snap.waived())).as_dict()
    if snap.where == "handoff" and not snap.handoff:
        return hs_run.StepResult(
            state="handoff_pending", exit_code=EXIT_NEEDS_MODEL,
            next_action="write the goal package (goal.md + one /goal sentence) and record "
                        "`handoff` with its path; the receiving session continues from "
                        "this same ledger",
            extra=dict(base, waived=snap.waived())).as_dict()
    running = [k for k, v in snap.pieces.items() if v == "running"]
    done = [k for k, v in snap.pieces.items() if v == "done"]
    progress = dict(base, running=running, done=done, waived=snap.waived())
    if not snap.reported:
        if running or not done:
            return hs_run.StepResult(
                state="executing", exit_code=EXIT_NEEDS_MODEL,
                next_action="gate 3 — dispatch or follow up pieces; a piece's report is a "
                            "claim: read its diff and rerun its check before `piece_done`",
                extra=progress).as_dict()
        return hs_run.StepResult(
            state="verify_pending", exit_code=EXIT_NEEDS_MODEL,
            next_action="every piece is done — verify the integrated result here, run "
                        "the final review in a fresh isolated session, then record "
                        "`reported`",
            extra=progress).as_dict()
    if snap.partial:
        return hs_run.StepResult(
            state="delivered_partial", exit_code=EXIT_FINDINGS,
            next_action="reported as PARTIAL (%s) — the remaining items are the owner's "
                        "call" % snap.report,
            extra=dict(progress, report=snap.report)).as_dict()
    return hs_run.StepResult(
        state="delivered", exit_code=EXIT_DONE,
        next_action="delivered — report at %s" % snap.report,
        extra=dict(progress, report=snap.report)).as_dict()


if __name__ == "__main__":  # pragma: no cover - refusal path
    import sys as _sys
    _sys.stderr.write(
        "%s is a hs-run domain module, not a command.\n"
        "Run it through the dispatcher instead:  hs-run deliver next\n" % Path(__file__).name)
    raise SystemExit(EXIT_BROKEN)
