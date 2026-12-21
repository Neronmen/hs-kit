#!/usr/bin/env python3
"""deliver_ledger.py — the append-only ledger of one `hs:deliver` run, and its projection.

One file per run: `<run-dir>/deliver.jsonl`. Every gate transition is one record; the
position of the run is re-derived from the records alone (`project`), which is what lets
`hs-run deliver next` resume a run after the session that started it is gone.

The writer is the only door and it refuses a record whose precondition is not on file —
`locked` before `opened`, `ready` for an item never listed, `prepared` while an item is
still missing, a `stop` that names no listed stop. So the ledger cannot claim a gate the
run never passed. It records; it never decides a gate on the owner's behalf.

Event vocabulary is closed (`EVENTS`). Unknown fields are refused rather than carried, so
a typo in a field name is an error at write time, not a silently-missing value at read
time. Every record carries `actor` + `ts` (attribution, not authentication).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import attrs as _attrs

_HOOKS = Path(__file__).resolve().parents[1] / "hooks"
if str(_HOOKS) not in sys.path:
    sys.path.insert(0, str(_HOOKS))
from hook_runtime import resolve_actor  # noqa: E402

import deliver_stops  # noqa: E402
import text_lines  # noqa: E402

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

SCHEMA_VERSION = "1"
LEDGER_NAME = "deliver.jsonl"
DECIDE = ("ask-all", "defaults")
WHERE = ("here", "handoff")

# event -> (required fields, optional fields)
EVENTS = {
    "opened": (("decide", "where"), ()),
    "locked": (("brief",), ()),
    "need": (("item", "why", "where", "check"), ()),
    "ready": (("item", "evidence"), ()),
    "waived": (("item", "consequence"), ()),
    "prepared": ((), ()),
    "handoff": (("goal",), ()),
    "piece": (("piece", "owns"), ("worktree",)),
    "piece_done": (("piece", "evidence"), ()),
    "stop": (("stop", "detail"), ()),
    "resume": (("stop", "answer"), ()),
    "reported": (("report", "partial"), ()),
}
_LIST_FIELDS = ("owns",)


class LedgerRefused(ValueError):
    """A record whose precondition is not on file, or whose shape is wrong."""


class LedgerBroken(ValueError):
    """The ledger holds a line that does not parse as a known record."""

    def __init__(self, path, lines):
        self.lines = list(lines)
        super().__init__("%s: unreadable line(s) %s" % (path, self.lines))


@_attrs.define
class Snapshot:
    opened: bool = False
    decide: str = ""
    where: str = ""
    locked: bool = False
    brief: str = ""
    needs: dict = _attrs.field(factory=dict)   # item -> {"status", ...fields}
    prepared: bool = False
    handoff: str = ""
    pieces: dict = _attrs.field(factory=dict)  # piece -> "running" | "done"
    open_stops: list = _attrs.field(factory=list)
    reported: bool = False
    report: str = ""
    partial: bool = False

    def missing(self) -> list:
        return [k for k, v in self.needs.items() if v["status"] == "missing"]

    def waived(self) -> list:
        return [{"item": k, "consequence": v.get("consequence", "")}
                for k, v in self.needs.items() if v["status"] == "waived"]


def ledger_path(run_dir) -> Path:
    return Path(run_dir) / LEDGER_NAME


def read(path: Path) -> list:
    if not path.is_file():
        return []
    out, bad = [], []
    # \n only: a writer under ensure_ascii=False leaves U+2028 raw inside a string.
    for n, line in enumerate(text_lines.lines(path.read_text(encoding="utf-8")), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except (ValueError, RecursionError):
            bad.append(n)
            continue
        if not isinstance(rec, dict) or rec.get("event") not in EVENTS:
            bad.append(n)
            continue
        out.append(rec)
    if bad:
        raise LedgerBroken(path, bad)
    return out


def _truthy(value) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes")


def project(records) -> Snapshot:
    snap = Snapshot()
    for rec in records:
        ev = rec["event"]
        if ev == "opened":
            snap.opened, snap.decide, snap.where = True, rec["decide"], rec["where"]
        elif ev == "locked":
            snap.locked, snap.brief = True, rec["brief"]
        elif ev == "need":
            snap.needs[rec["item"]] = {"status": "missing", "why": rec["why"],
                                       "where": rec["where"], "check": rec["check"]}
        elif ev == "ready":
            snap.needs[rec["item"]]["status"] = "ready"
        elif ev == "waived":
            snap.needs[rec["item"]].update(status="waived", consequence=rec["consequence"])
        elif ev == "prepared":
            snap.prepared = True
        elif ev == "handoff":
            snap.handoff = rec["goal"]
        elif ev == "piece":
            snap.pieces[rec["piece"]] = "running"
        elif ev == "piece_done":
            snap.pieces[rec["piece"]] = "done"
        elif ev == "stop":
            snap.open_stops.append({"stop": rec["stop"], "detail": rec["detail"]})
        elif ev == "resume":
            snap.open_stops = [s for s in snap.open_stops if s["stop"] != rec["stop"]]
        elif ev == "reported":
            snap.reported, snap.report = True, rec["report"]
            snap.partial = _truthy(rec["partial"])
    return snap


def _check_shape(event: str, fields: dict) -> dict:
    if event not in EVENTS:
        raise LedgerRefused("unknown event %r — one of %s" % (event, ", ".join(EVENTS)))
    required, optional = EVENTS[event]
    extra = sorted(set(fields) - set(required) - set(optional))
    if extra:
        raise LedgerRefused("%s: field(s) %s are not part of this event" % (event, extra))
    absent = [k for k in required if not str(fields.get(k, "")).strip()]
    if absent:
        raise LedgerRefused("%s: missing required field(s) %s" % (event, absent))
    clean = {}
    for k, v in fields.items():
        if k in _LIST_FIELDS and not isinstance(v, list):
            v = [p.strip() for p in str(v).split(",") if p.strip()]
        clean[k] = v
    return clean


def _check_order(snap: Snapshot, event: str, f: dict, root: Path) -> None:
    def refuse(why):
        raise LedgerRefused("%s: %s" % (event, why))

    if snap.reported:
        refuse("the run is already reported; open a new run for new work")
    if event == "opened":
        if snap.opened:
            refuse("the run is already opened")
        if f["decide"] not in DECIDE:
            refuse("decide must be one of %s, got %r" % (DECIDE, f["decide"]))
        if f["where"] not in WHERE:
            refuse("where must be one of %s, got %r" % (WHERE, f["where"]))
        return
    if not snap.opened:
        refuse("the run is not opened yet (record `opened` first)")
    if event == "stop":
        ids = {s.id for s in deliver_stops.load(root)}
        if f["stop"] not in ids:
            refuse("%r is not a listed stop (%s)" % (f["stop"], ", ".join(sorted(ids))))
        return
    if event == "resume":
        if f["stop"] not in {s["stop"] for s in snap.open_stops}:
            refuse("no open stop %r to resume" % f["stop"])
        return
    if event == "locked":
        if snap.locked:
            refuse("the contract is already locked; a changed contract is a new run")
        return
    if not snap.locked:
        refuse("gate 1 is not locked yet")
    if event == "need":
        if snap.prepared:
            refuse("gate 2 is already closed")
        if f["item"] in snap.needs:
            refuse("item %r is already listed" % f["item"])
    elif event in ("ready", "waived"):
        if f["item"] not in snap.needs:
            refuse("item %r was never listed" % f["item"])
    elif event == "prepared":
        if snap.prepared:
            refuse("gate 2 is already closed")
        if snap.missing():
            refuse("still missing: %s" % ", ".join(snap.missing()))
    else:  # gate-3 events
        if not snap.prepared:
            refuse("gate 2 is not closed yet")
        if event == "handoff" and snap.where != "handoff":
            refuse("this run executes here, not through a handoff")
        if event == "piece" and f["piece"] in snap.pieces:
            refuse("piece %r is already dispatched" % f["piece"])
        if event == "piece_done" and snap.pieces.get(f["piece"]) != "running":
            refuse("piece %r is not running" % f["piece"])
        if event == "reported" and any(v == "running" for v in snap.pieces.values()):
            refuse("pieces still running: %s"
                   % ", ".join(k for k, v in snap.pieces.items() if v == "running"))


def _contained(root: Path, run_dir: Path) -> Path:
    root_r = root.resolve()
    run_r = (run_dir if run_dir.is_absolute() else root / run_dir).resolve()
    if run_r != root_r and root_r not in run_r.parents:
        raise LedgerRefused("run dir %s is outside the project %s" % (run_r, root_r))
    return run_r


def record(root, run_dir, event: str, fields=None) -> dict:
    root = Path(root)
    run = _contained(root, Path(run_dir))
    clean = _check_shape(event, dict(fields or {}))
    path = ledger_path(run)
    run.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            _check_order(project(read(path)), event, clean, root)
            rec = {"schema_version": SCHEMA_VERSION, "event": event, **clean,
                   "actor": resolve_actor(), "ts": datetime.now(timezone.utc).isoformat()}
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            if fcntl is not None:
                fcntl.flock(fh, fcntl.LOCK_UN)
    return rec


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="append one record to an hs:deliver run ledger")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("record")
    rp.add_argument("--root", default=".")
    rp.add_argument("--run", required=True, help="the run dir (relative to --root)")
    rp.add_argument("--event", required=True, choices=sorted(EVENTS))
    rp.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    ns = ap.parse_args(argv)
    fields = {}
    for kv in ns.set:
        if "=" not in kv:
            sys.stderr.write("deliver_ledger: --set takes KEY=VALUE, got %r\n" % kv)
            return 2
        k, v = kv.split("=", 1)
        fields[k.strip()] = v
    try:
        rec = record(Path(ns.root), Path(ns.run), ns.event, fields)
    except LedgerRefused as exc:
        sys.stderr.write("deliver_ledger: refused — %s\n" % exc)
        return 3
    except (LedgerBroken, deliver_stops.StopsUnreadable) as exc:
        sys.stderr.write("deliver_ledger: %s\n" % exc)
        return 2
    print(json.dumps(rec, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
