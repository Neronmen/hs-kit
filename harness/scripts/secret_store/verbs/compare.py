"""compare — does a candidate equal the stored value? `match` (0) or `differs` (1).

The candidate comes from stdin (`--value -`), a file (`--value-file`) or a tty
prompt, never argv; neither value is ever printed. Every compare is one
access-ledger line. A run of wrong guesses for one ref locks that ref's compare
(exit 3): `LOCK_AFTER` `differs` in a row inside `WINDOW`, a `match` breaking
the run — one bit per try is still a guessing oracle without it."""
from __future__ import annotations

import argparse
import hmac
from datetime import datetime, timedelta, timezone
from pathlib import Path

from secret_store import api, backends, ledgers

LOCK_AFTER = 5
WINDOW = timedelta(hours=1)


def _ts(rec: dict) -> "datetime | None":
    try:
        t = datetime.fromisoformat(str(rec.get("ts")))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def locked_until(records: list, ref: str, now: datetime) -> "datetime | None":
    """When the lock on `ref` opens, or None. Reads only this ref's compare lines
    inside the window; a `match` ends the run, a `locked` line is not a guess."""
    run: list = []
    for rec in records:
        if rec.get("source") != "compare" or rec.get("ref") != ref:
            continue
        t = _ts(rec)
        if t is None or now - t > WINDOW:
            continue
        if rec.get("decision") == "match":
            run = []
        elif rec.get("decision") == "differs":
            run.append(t)
    if len(run) < LOCK_AFTER:
        return None
    return run[-LOCK_AFTER] + WINDOW


def _candidate(args: argparse.Namespace, ref: str) -> str:
    if args.value_file:
        data = Path(args.value_file).read_text(encoding="utf-8")
        data = data[:-1] if data.endswith("\n") else data
        if not data:
            raise api.Refusal("the candidate file is empty")
        return data
    return api.read_value(args.value, ref)


def add_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("ref", help="the secret to compare against")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--value", default=None, metavar="-",
                     help="'-' reads the candidate from stdin; without a flag a tty prompts")
    src.add_argument("--value-file", default=None, metavar="PATH",
                     help="read the candidate from this file (its trailing newline dropped)")


def run(args: argparse.Namespace) -> int:
    try:
        ref = api.check_ref(args.ref)
        if args.value not in (None, "-"):
            raise api.Refusal("a candidate never goes on argv: pass --value - (stdin) or --value-file")
        home, backend, live = api.open_store(args.backend_choice)
        stored = backend.get(ref) if ref in live else None
        if stored is None:
            print("!! no secret named %s" % ref)
            return 2
        access = home / "access.jsonl"
        now = datetime.now(timezone.utc)
        opens = locked_until(ledgers.read(access), ref, now)
        if opens is not None:
            ledgers.append(access, {"ref": ref, "source": "compare", "decision": "locked",
                                    "project": str(Path.cwd())})
            print("!! %s: %d wrong compares in a row within %s — compare is locked until %s"
                  % (ref, LOCK_AFTER, "an hour", opens.isoformat(timespec="seconds")))
            return 3
        same = hmac.compare_digest(_candidate(args, ref).encode("utf-8"), stored.encode("utf-8"))
        decision = "match" if same else "differs"
        ledgers.append(access, {"ref": ref, "source": "compare", "decision": decision,
                                "project": str(Path.cwd())})
    except (api.Refusal, backends.BackendError, OSError) as e:
        print("!! %s" % e)
        return getattr(e, "code", 2)
    print("%s  %s" % (ref, decision))
    return 0 if same else 1
