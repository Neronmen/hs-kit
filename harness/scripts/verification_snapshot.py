#!/usr/bin/env python3
"""verification_snapshot.py — shared per-phase snapshot + plan-lifecycle core.

A plan's canonical verification.{json,yaml} is OVERWRITTEN every phase (it is the
current-phase verdict the gate reads O(1)). That makes it useless for "are all N
phases done?" — only the last phase's verdict survives. So completion is DERIVED,
not asserted: when a verification carrying verdict PASS + a phase id is written,
copy it to verification-<phase>.json. First-wins: a snapshot that counts its phase
done yields only to a write that shows the DoD gate strictly more — every name a known
type, a passing result for every type the snapshot has one for, and one more type or a
name the snapshot carried that the gate cannot see (`_holds_more`). One that does not
count yields to a write that does. The record replaced is appended to
phase-superseded-<phase>.jsonl.

This module is the SINGLE home of that logic so the two write paths share it
byte-for-byte: the PostToolUse hook (phase_progress_writer.py) for verifications
written through the Write tool, and write_verification.py for verifications
written from Bash — which never trips PostToolUse and so must call this directly.
Keeping one module is why direction B beats a script-only fix: hook and script
provably cannot drift.

Telemetry-grade helpers: snapshot/lifecycle degrade to no-op on bad input, never
raise. Path resolution is off __file__ (PS discipline), never CWD.
"""

import json
import os
import re
import sys
from pathlib import Path

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)
import artifact_check  # noqa: E402

# A canonical verification write: plans/<slug>/artifacts/verification.{json,yaml}.
# The literal `verification.<ext>` tail (not verification-*.<ext>) is what keeps a
# direct write of a per-phase snapshot from matching — the hook never fires on its
# own output.
_VERIF_RE = re.compile(r"^plans/[^/]+/artifacts/verification\.(json|yaml)$")

# A phase id safe to embed in a filename: the plan-graph node ids ([A-Za-z0-9_-]).
# Anything else (path separators, dots) is rejected so a forged phase cannot
# escape the artifacts dir — and is simply not snapshotted (degrade, not crash).
_SAFE_PHASE_RE = re.compile(r"^[A-Za-z0-9_-]+$")

_PASS_VERDICTS = {"PASS", "PASS_WITH_RISK"}

# HARNESS_AUTO_FINALIZE kill-switch: any of these (case-insensitive) turns the
# STATUS FLIPS off while leaving the evidence snapshot intact. Default ON.
_FALSEY = {"0", "false", "no", "off", ""}


def auto_finalize_enabled() -> bool:
    """Is the auto open/close lifecycle enabled? Default ON; falsey
    HARNESS_AUTO_FINALIZE turns only the FLIPS off (snapshot still happens).
    Shared by the ship-belt hook so the one knob gates both seams."""
    raw = os.environ.get("HARNESS_AUTO_FINALIZE")
    if raw is None:
        return True
    return raw.strip().lower() not in _FALSEY


def verification_plan_dir(file_path, root: Path):
    """The plan dir if `file_path` is a canonical verification write under
    plans/<p>/artifacts/, else None."""
    if not file_path or not isinstance(file_path, str):
        return None
    p = Path(file_path)
    if not p.is_absolute():
        p = root / p
    try:
        rel = p.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return None
    if not _VERIF_RE.match(rel.as_posix()):
        return None
    # rel = plans/<slug>/artifacts/verification.<ext>
    return root / "plans" / rel.parts[1]


def _safe_phase(phase):
    return phase if isinstance(phase, str) and _SAFE_PHASE_RE.match(phase) else None


def _warn_missing_phase(plan_dir: Path) -> None:
    """A PASS verification with no usable `phase` id can't be snapshotted, so the
    plan silently never reaches N/N and the ship gate later blocks with no clue.
    Surface it (stderr, fail-open): name the file, the fix, and the declared post
    artifacts of the nodes still missing a snapshot — so the author knows exactly
    what to add. Any failure here degrades to a generic line, never raises."""
    try:
        vpath = (plan_dir / "artifacts" / "verification.json").as_posix()
        declared = []
        try:
            import plan_graph
            import derive_plan_completion as dpc
            graph = plan_graph.parse_phase_graph(plan_dir)
            if "error" not in graph:
                st = dpc.completion_state(plan_dir)
                missing = sorted(set(plan_graph._all_nodes(graph)) - st["passed_phases"])
                for node in missing:
                    declared.extend(plan_graph.node_artifacts(graph, node)["post"])
        except Exception:
            declared = []  # degrade to the generic hint, never raise
        hint = ", ".join(sorted(set(declared))) if declared else "verification-<phase>.json"
        sys.stderr.write(
            "[advisory] %s has verdict PASS but no `phase` id — NOT snapshotted, "
            "so the plan can't auto-close and the ship gate will block. Add "
            "`phase: <node-id>` (a plan-graph node) to the verification. Declared "
            "post still missing: %s\n" % (vpath, hint))
    except Exception:
        return


def record_latest(plan_dir: Path) -> None:
    """The canonical verification, whatever its verdict, to phase-latest-<phase>.json.

    The snapshot keeps the first record that counts its phase and never takes a
    later one; the canonical file is overwritten by the next phase. This is the
    one name under which a phase's latest record survives both. Not
    `verification-`-prefixed: no snapshot glob may ever count it."""
    rec, _problem = artifact_check._load_artifact(plan_dir, "verification")
    if not isinstance(rec, dict):
        return
    phase = _safe_phase(rec.get("phase"))
    if phase is None:
        return
    import artifact_io
    artifact_io.atomic_write_text(plan_dir / "artifacts" / ("phase-latest-%s.json" % phase),
                                  json.dumps(rec, ensure_ascii=False, indent=2))


def snapshot(plan_dir: Path) -> None:
    """Copy the plan's canonical verification to verification-<phase>.json when it
    is a PASS carrying a safe phase id and no snapshot exists yet — or `_supersede`
    lets it replace the one that exists."""
    rec, problem = artifact_check._load_artifact(plan_dir, "verification")
    if rec is None or not isinstance(rec, dict):
        return  # unreadable / not an object -> degrade, no snapshot
    if rec.get("verdict") not in _PASS_VERDICTS:
        return
    phase = _safe_phase(rec.get("phase"))
    if phase is None:
        # PASS but no usable phase: silently dropped before (the original bug).
        # Warn so the missed snapshot is actionable, not invisible. Still no snapshot.
        _warn_missing_phase(plan_dir)
        return  # missing/unsafe phase -> degrade (under-count is safe)
    target = plan_dir / "artifacts" / ("verification-%s.json" % phase)
    if target.exists() and not _supersede(plan_dir, phase, target, rec):
        return  # first-wins: a counting snapshot stays unless this one holds more
    # Re-serialize the parsed record as JSON so a verification.yaml source still
    # lands as the .json form derive globs, with identical content. Durable write:
    # fsync'd tmp before replace so a crash never leaves empty gate evidence.
    import artifact_io
    artifact_io.atomic_write_text(target, json.dumps(rec, ensure_ascii=False, indent=2))


def _supersede(plan_dir: Path, phase: str, target: Path, rec: dict) -> bool:
    """True when `rec` counts and may replace the existing snapshot: the existing
    one does not count its phase done (`derive_plan_completion.verification_shortfall`),
    or `_holds_more(rec, old)`. The replaced record is appended to
    `phase-superseded-<phase>.jsonl` first; if that append fails, nothing is
    replaced — evidence is moved aside, never dropped."""
    took, _why = would_supersede(plan_dir, target, rec)
    if not took:
        return False
    try:
        old_text = target.read_text(encoding="utf-8")
    except OSError:
        return False
    try:
        old = json.loads(old_text)
    except ValueError:
        old = old_text
    try:
        from datetime import datetime, timezone
        hooks = os.path.join(os.path.dirname(_THIS_DIR), "hooks")
        if hooks not in sys.path:
            sys.path.append(hooks)
        import hook_runtime
        line = {"actor": hook_runtime.resolve_actor(),
                "ts": datetime.now(timezone.utc).isoformat(),
                "phase": phase, "superseded": old,
                "by": {"verdict": rec.get("verdict"), "ts": rec.get("ts")}}
        hist = plan_dir / "artifacts" / ("phase-superseded-%s.jsonl" % phase)
        with open(hist, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:  # noqa: BLE001 — telemetry-grade: degrade to first-wins
        return False
    return True


def would_supersede(plan_dir: Path, target: Path, rec: dict):
    """(True, "") when `rec` counts and may replace the snapshot at `target`, else
    (False, why). Writes nothing: `_supersede` acts on it, `--draft` reports it."""
    import derive_plan_completion as dpc
    short = dpc.verification_shortfall(rec)
    if short is not None:
        return False, "it does not count its phase done itself (%s)" % short
    try:
        old_text = target.read_text(encoding="utf-8")
    except OSError as e:
        return False, "the kept snapshot does not read (%s)" % e
    try:
        old = json.loads(old_text)
    except ValueError:
        old = old_text
    if isinstance(old, dict) and dpc.verification_shortfall(old) is None:
        try:
            why = _short_of(plan_dir, rec, old)
        except Exception as e:  # noqa: BLE001 — telemetry-grade: degrade to first-wins
            return False, "the comparison failed (%s)" % e
        if why is not None:
            return False, why
    return True, ""


def _holds_more(plan_dir: Path, rec: dict, old: dict) -> bool:
    """True when `rec` shows the DoD gate strictly more than the counting snapshot
    `old`: every name in `rec` is a known type, the types `rec` holds a passing result
    for (`artifact_check.evidence_types`) include every one `old` holds, and `rec` adds
    one or `old` carries a name the gate cannot see. Otherwise first-wins: no
    replacement drops a type the snapshot held a passing result for."""
    return _short_of(plan_dir, rec, old) is None


def _short_of(plan_dir: Path, rec: dict, old: dict):
    """None when `rec` holds more than `old` (`_holds_more`), else why it does not."""
    import plan_graph
    import test_policy
    try:
        policy = test_policy.load_test_policy(
            root=plan_graph.root_for_plan_dir(plan_dir), trace=False)
    except test_policy.TestPolicyError as e:
        return "the project's test policy does not load (%s)" % e
    types = policy.get("test_types") or {}

    def unseen(r):  # names the gate cannot see, whatever check_name_validation says
        return [c.get("name") for c in r.get("checks") or []
                if not (isinstance(c, dict) and test_policy.check_type(c.get("name")) in types)]

    hidden = unseen(rec)
    if hidden:
        return ("it names %s, which the gate cannot see — a name is <type>/<name> with "
                "<type> one of %s" % (", ".join(map(repr, hidden)), ", ".join(sorted(types))))
    have = artifact_check.evidence_types(old, plan_dir, types)
    got = artifact_check.evidence_types(rec, plan_dir, types)
    if not got >= have:
        return ("it holds no passing result file for %s, which the kept record does"
                % ", ".join(sorted(have - got)))
    if got > have or unseen(old):
        return None
    return ("it adds no type with a passing result file (it holds %s) and the kept "
            "record names nothing the gate cannot see" % (", ".join(sorted(got)) or "none"))


def kept_reason(plan_dir: Path, rec: dict, old: dict) -> str:
    """Why a counting snapshot `old` was kept over `rec`, in the words of the rule
    that kept it (`_supersede`'s order); "" when none names one."""
    import derive_plan_completion as dpc
    short = dpc.verification_shortfall(rec)
    if short is not None:
        return "it does not count its phase done itself (%s)" % short
    if dpc.verification_shortfall(old) is not None:
        return ""  # a kept record that does not count yields to one that does
    return _short_of(plan_dir, rec, old) or ""


def drive_lifecycle(plan_dir: Path) -> None:
    """Auto-open this plan, then finalize it (close only at N/N). Scoped to the
    plan just written — no corpus sweep. Each call is idempotent."""
    from open_plan import open_plan
    from finalize_plan import finalize_plan
    # auto-open: pending|approved -> in_progress on EVERY phase write, so a plan that
    # was never hand-opened becomes visible to the gate from phase 1. A
    # completed/cancelled/in_progress status is left untouched.
    open_plan(plan_dir)
    # finalize: closes only when derive says N/N phases have a PASS snapshot.
    res = finalize_plan(plan_dir)
    if res.changed:
        sys.stderr.write("[auto-finalize] closed %s (N/N phases PASS)\n"
                         % plan_dir.name)
