"""Seats in a machine's pools, run on the far side (`python3 -c <this file> ...`).

Every lock a run takes is a pool: `cpu` (seats = 70% of the cores unless `--cap`, a run
asks for N), and one per lane dir, lock name, or exclusive env (1 seat). A run takes a
ticket and is admitted when its N fit -- decided under ONE short mutex over the whole
ledger, so two runs reading the same free count cannot both take it. In ticket order: a
later run goes first only when no earlier one fits and the head of the line has waited
less than `--backfill-s` (then nobody overtakes it). `cpu` also brakes on the load: free
is the smaller of the seats left and the cores the 1-minute load leaves -- runs outside
the pool use cores too. The brake delays, never denies: a ticket that has waited
`--backfill-s` is judged by the pool's seats alone, or load nobody queues for would
starve it. A seat is held while the owner pid (with its start time) lives.

A held seat can be shared and handed on. `--token T` marks it; an `acquire` in the same
pool naming `T` is admitted past the line while that seat is held -- `--rides T` with no
seat of its own (a step run under the hold), `--takes-over T` taking the seat over and
dropping the marked entry in the same mutex hold, so nobody takes the pool between the
two. A run's lane build holds the lane dir this way, its steps ride on it, and the run's
command takes it over: no other run rebuilds the lane between the build and the command
it was built for. Matched by pool, which the far side resolves, so any spelling of the
dir that lands on the same one matches, and no other does.

    acquire --pool P --n N --owner PID --label L --wait S [--deadline EPOCH]
            [--token T] [--rides T]... [--takes-over T]...
                                                       rc 0 admitted, 75 gave up/cancelled
    skip    --pool P --owner PID --label L --reason R       run outside the queue, on record
    room    --dir D [--warn PCT] [--refuse PCT]             the temp dir D lives in has room:
                                                       said past --warn, rc 75 past --refuse
    status [--json] · cancel ID · resize ID N
Stdlib only, Linux `/proc` for start times.
"""
import argparse
import errno
import fcntl
import json
import os
import secrets
import subprocess
import sys
import time
from datetime import datetime

RC_BUSY = 75
CPU = "cpu"
RATIO = 0.7
SAY_EVERY_S = 30.0
#: How full (inodes or bytes, whichever is fuller) the far temp dir may be before a run is
#: told, and before it is refused: a tmpfs runs out of inodes while `df -h` reads 30%.
ROOM_WARN_PCT = 90
ROOM_REFUSE_PCT = 98
_FULL = (errno.ENOSPC, errno.EDQUOT)
_KEEP_TO_ITSELF = ("keep one test run's temp dirs to itself: --basetemp=<a dir of its own> or "
                   "ROPS_RUN_TMPDIR=on")


def _stat(pid):
    """(state, start time) from /proc, ("", "") where there is none."""
    try:
        with open("/proc/%d/stat" % pid) as fh:
            f = fh.read().rsplit(")", 1)[1].split()
        return f[0], f[19]
    except (OSError, IndexError):
        return "", ""


def _start(pid):
    return _stat(pid)[1]


def _pgid(pid):
    """The owner's process group -- what `hs-rops kill` takes down -- or None."""
    try:
        with open("/proc/%d/stat" % int(pid)) as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[2])
    except (OSError, IndexError, ValueError):
        return None


def _group(pgid, owner):
    """A holder's process group as /proc shows it -- how many processes, their CPU
    seconds, the owner's state and what it waits on -- or None off Linux. `since` alone
    read the same for a hung holder (24 min, CPU 0, `anon_pipe_read`) and a busy one."""
    procs, ticks = 0, 0
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    for d in names:
        if not d.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % d) as fh:
                f = fh.read().rsplit(")", 1)[1].split()
            if int(f[2]) == pgid:
                procs += 1
                ticks += int(f[11]) + int(f[12])
        except (OSError, IndexError, ValueError):
            continue
    try:
        with open("/proc/%d/wchan" % int(owner)) as fh:
            wchan = fh.read().strip()
    except OSError:
        wchan = ""
    return {"procs": procs, "cpu_s": round(ticks / os.sysconf("SC_CLK_TCK"), 1),
            "state": _stat(int(owner))[0], "wchan": wchan if wchan not in ("", "0") else "-"}


def _held_s(e, now):
    try:
        return int(now - datetime.fromisoformat(e.get("admitted") or e["since"]).timestamp())
    except (KeyError, ValueError):
        return None


def _alive(e):
    """The owner still runs: the pid exists, is not a zombie (exited, not yet reaped),
    and is the same process (start time) -- not a later one given its pid."""
    pid = int(e["owner"])
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    state, start = _stat(pid)
    return state != "Z" and (not e.get("start") or start in ("", e["start"]))


class Ledger:
    """The ledger lives under the host's `$TMPDIR`, which a sweep may empty under a live
    run: each entry makes the dir again, and `epoch` -- written when the dir is made --
    tells a waiting run that its ticket went with the dir, not to a cancel. A holder's
    seat swept with it is gone until its run ends: that run never reads the ledger again."""

    def __init__(self, root):
        self.root = root
        self.dir = os.path.join(root, "entries")
        self._fd = None
        self.epoch = ""

    def __enter__(self):
        os.makedirs(self.dir, exist_ok=True)
        self._fd = os.open(os.path.join(self.root, "ledger.mutex"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        path = os.path.join(self.root, "epoch")
        try:
            with open(path) as fh:
                self.epoch = fh.read().strip()
        except FileNotFoundError:
            self.epoch = ""
        if not self.epoch:
            self.epoch = secrets.token_hex(4)
            with open(path, "w") as fh:
                fh.write(self.epoch)
        return self

    def __exit__(self, *exc):
        os.close(self._fd)

    def entries(self):
        out = []
        for name in sorted(os.listdir(self.dir)):
            if not name.endswith(".json"):
                continue
            p = os.path.join(self.dir, name)
            try:
                with open(p) as fh:
                    e = json.load(fh)
            except (OSError, ValueError):
                continue
            if _alive(e):
                out.append(e)
            else:
                self.drop(e["id"])
        return out

    def put(self, e):
        p = os.path.join(self.dir, e["id"] + ".json")
        with open(p + ".tmp", "w") as fh:
            json.dump(e, fh, sort_keys=True)
        os.replace(p + ".tmp", p)

    def drop(self, eid):
        try:
            os.unlink(os.path.join(self.dir, eid + ".json"))
            return True
        except FileNotFoundError:
            return False


def _existing(path):
    """`path`, or its nearest parent that exists: a ledger dir not made yet is on the
    filesystem of the dir it would be made in."""
    path = os.path.abspath(path)
    while not os.path.exists(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    return path


def _fill(path):
    """(pct, what, said) for the filesystem holding `path`: the fuller of inodes and bytes,
    `what` naming it. A filesystem that counts no inodes (f_files 0) is read by bytes; a
    platform with no statvfs reads as empty."""
    if not hasattr(os, "statvfs"):
        return 0, "bytes", ""
    v = os.statvfs(_existing(path))
    ipct = 100 * (v.f_files - v.f_ffree) // v.f_files if v.f_files else None
    bpct = 100 * (v.f_blocks - v.f_bavail) // v.f_blocks if v.f_blocks else 0
    bytes_said = "%d%% of its bytes" % bpct
    if ipct is None:
        return bpct, "bytes", bytes_said
    inodes_said = "%d of %d inodes (%d%%)" % (v.f_files - v.f_ffree, v.f_files, ipct)
    if ipct >= bpct:
        return ipct, "inodes", "%s, %s" % (inodes_said, bytes_said)
    return bpct, "bytes", "%s, %s" % (bytes_said, inodes_said)


def _heaviest(base, what, top=3):
    """The entries of `base` holding the most inodes (or KiB), by `du`; [] when `du` cannot
    say within its budget -- naming them is help, never a reason to fail."""
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    if not names:
        return []
    argv = ["du", "-s"] + (["--inodes"] if what == "inodes" else ["-k"]) + ["--"]
    try:
        out = subprocess.run(argv + [os.path.join(base, n) for n in names], capture_output=True,
                             text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines():
        n, _, path = line.partition("\t")
        if n.isdigit():
            rows.append((int(n), os.path.basename(path)))
    return [(name, n) for n, name in sorted(rows, reverse=True)[:top]]


def room(a):
    """Before a run queues: the far temp dir its ledger (and the command's temp files) lives
    in has room. A write that finds none dies mid-command, wherever it lands."""
    pct, what, said = _fill(a.dir)
    if pct < a.warn and pct < a.refuse:
        return 0
    base = os.path.dirname(os.path.abspath(a.dir))
    most = ", ".join("%s (%d)" % r for r in _heaviest(_existing(base), what))
    where = "; the most: %s" % most if most else ""
    if pct >= a.refuse:
        print("[rops] the far temp dir %s holds %s -- nothing run: past %d%% a run dies at its "
              "first write%s; free room (`df -i %s`, `df -h %s`), %s" % (
                  base, said, a.refuse, where, base, base, _KEEP_TO_ITSELF))
        return RC_BUSY
    print("[rops] the far temp dir %s holds %s -- past %d%% a run is refused%s; %s" % (
        base, said, a.refuse, where, _KEEP_TO_ITSELF))
    return 0


def _no_room(a, e):
    """A write the queue made found no room: one line, nothing run (rc 75)."""
    d = getattr(a, "dir", "") or e.filename or "."
    try:
        said = _fill(d)[2]
    except OSError:
        said = "no room"
    print("[rops] the far temp dir %s holds %s -- a queue write failed (%s), nothing run; "
          "free room (`df -i %s`, `df -h %s`), %s" % (
              d, said, os.strerror(e.errno), d, d, _KEEP_TO_ITSELF))
    return RC_BUSY


def _load(path):
    try:
        with open(path) as fh:
            return float(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def _cap(a):
    if a.cap:
        return max(1, a.cap)
    return max(1, int(a.nproc * RATIO)) if a.pool == CPU else 1


def _who(es):
    return ", ".join("%s(%s, n=%d, pid=%s)" % (e["label"], e["id"], e["n"], e["owner"])
                     for e in es) or "nobody"


def _handed(a, me, es):
    """The held entries of `me`'s pool marked with a token it rides on or takes over."""
    ts = set(getattr(a, "takes_over", None) or ()) | set(getattr(a, "rides", None) or ())
    return [e for e in es if e["pool"] == me["pool"] and e.get("token") in ts
            and e["state"] == "holding" and e["id"] != me["id"]]


def _decide(a, me, es, now):
    """(admit, why) for `me` against the live entries of its pool."""
    if _handed(a, me, es):  # the same run going on under the seat it holds
        return True, ""
    same = [e for e in es if e["pool"] == me["pool"]]
    held = sum(e["n"] for e in same if e["state"] == "holding")
    free = me["cap"] - held
    why = "needs %d, %d of %d seat(s) free (held by %s)" % (
        me["n"], max(free, 0), me["cap"], _who([e for e in same if e["state"] == "holding"]))
    if a.brake and now - me["queued"] < a.backfill_s:
        load = _load(a.loadavg)
        idle = a.nproc - load
        if idle < free:
            free = int(idle)
            why = "needs %d, the load %.1f leaves %d of %d core(s) (runs outside the pool count)" % (
                me["n"], load, max(free, 0), a.nproc)
    line = sorted((e for e in same if e["state"] == "waiting"), key=lambda e: e["order"])
    ahead = line[:[e["id"] for e in line].index(me["id"])]
    if me["n"] > free:
        return False, why
    if any(e["n"] <= free for e in ahead):
        return False, "an earlier ticket fits first (%s)" % _who(ahead)
    if ahead and now - ahead[0]["queued"] >= a.backfill_s:
        return False, "the head of the line (%s) has waited past %gs; nobody overtakes it" % (
            _who(ahead[:1]), a.backfill_s)
    return True, ""



#: `--n` for a run that holds the whole pool (`--cores all`, a command of unknown width):
#: past any cap, so it is clamped to the cap and runs alone
WHOLE_POOL = 100000


def _seats(v: str) -> int:
    return WHOLE_POOL if v == "all" else int(v)


def _epoch(v: str) -> float:
    """`--deadline`: epoch seconds. Empty or unreadable refuses: a run whose deadline was
    not read would wait `--wait` once per pool, N times as long as it was given."""
    try:
        return float(v)
    except ValueError:
        raise argparse.ArgumentTypeError("--deadline: epoch seconds, got %r" % v)


def _entry(a, state):
    pid = a.owner
    e = {"id": secrets.token_hex(3), "pool": a.pool, "owner": pid, "start": _start(pid),
         "label": a.label, "state": state, "since": datetime.now().isoformat(timespec="seconds"),
         "queued": time.time(), "order": time.time()}
    if getattr(a, "token", ""):
        e["token"] = a.token
    return e


def acquire(a):
    led = Ledger(a.dir)
    me = _entry(a, "waiting")
    me["cap"] = _cap(a)
    me["n"] = min(max(a.n, 1), me["cap"])
    hinted = False
    if a.n >= WHOLE_POOL:
        print("[rops] %s: holds the whole pool (%d seat(s)) -- runs alone" % (a.pool, me["cap"]))
    elif a.n > me["cap"]:
        print("[rops] %s: asks %d, the pool holds %d -- waits to run alone" % (a.pool, a.n, me["cap"]))
    if a.n > me["cap"] and getattr(a, "hint", ""):
        print("[rops] %s" % a.hint)
        hinted = True
    deadline = time.monotonic() + a.wait
    if a.deadline is not None:  # the run's one deadline, shared by every pool it queues on
        deadline = min(deadline, time.monotonic() + a.deadline - time.time())
    said, said_at = None, 0.0
    with led:
        led.put(me)
        epoch = led.epoch
    while True:
        with led:
            es = led.entries()
            cur = next((e for e in es if e["id"] == me["id"]), None)
            if cur is None and led.epoch != epoch:
                print("[rops] %s: the ledger was swept from %s -- ticket %s put back"
                      % (a.pool, a.dir, me["id"]))
                epoch = led.epoch
                led.put(me)
                es.append(me)
                cur = me
            if cur is None:
                print("[rops] %s: ticket %s cancelled -- nothing run" % (a.pool, me["id"]))
                return RC_BUSY
            handed = _handed(a, cur, es)
            ok, why = _decide(a, cur, es, time.time())
            if ok:
                if handed and getattr(a, "takes_over", None):
                    for e in handed:
                        led.drop(e["id"])
                elif handed:
                    cur["n"] = 0  # rides: the seat stays the holder's
                cur.update(state="holding", admitted=datetime.now().isoformat(timespec="seconds"))
                cur.pop("why", None)
                led.put(cur)
                if said is not None:
                    print("[rops] %s: ticket %s admitted (%d seat(s))" % (a.pool, cur["id"], cur["n"]))
                return 0
            if cur.get("why") != why:
                cur["why"] = why
                led.put(cur)
            line = sorted((e for e in es if e["pool"] == a.pool and e["state"] == "waiting"),
                          key=lambda e: e["order"])
            pos = [e["id"] for e in line].index(cur["id"]) + 1
        view = (pos, why)
        if said is None and getattr(a, "hint", "") and not hinted:
            print("[rops] %s" % a.hint)
        if view != said or time.monotonic() - said_at >= SAY_EVERY_S:
            print("[rops] queued: %s ticket %s #%d of %d -- %s; the run waits up to %ds for all "
                  "its seats. cancel: hs-rops lock cancel %s · resize: hs-rops lock resize %s N"
                  % (a.pool, cur["id"], pos, len(line), why, a.wait, cur["id"], cur["id"]))
            sys.stdout.flush()
            said, said_at = view, time.monotonic()
        if time.monotonic() >= deadline:
            with led:
                led.drop(me["id"])
            print("[rops] %s: gave up after %ds waiting for the run's seats (ticket %s) -- "
                  "nothing run; to wait longer: --lock-wait S (run, every alias, lane, sync, bench, ci) or "
                  "ROPS_LOCK_WAIT=S" % (a.pool, a.wait, me["id"]))
            return RC_BUSY
        time.sleep(a.poll)


def skip(a):
    if not (a.reason or "").strip():
        print("[rops] skipping the %s queue needs a reason (--skip-queue \"why\")" % a.pool,
              file=sys.stderr)
        return 2
    led = Ledger(a.dir)
    e = _entry(a, "skipped")
    e.update(reason=a.reason.strip(), n=0, cap=_cap(a))
    with led:
        led.put(e)
    print("[rops] %s: runs outside the queue -- %s" % (a.pool, e["reason"]))
    return 0


def _dur(s):
    if s is None:
        return "?"
    m, sec = divmod(int(s), 60)
    h, m = divmod(m, 60)
    return "%dh%02dm" % (h, m) if h else "%dm%02ds" % (m, sec)


def status(a):
    led = Ledger(a.dir)
    with led:
        es = led.entries()
    now = time.time()
    pools = {}
    for e in es:
        p = pools.setdefault(e["pool"], {"cap": e.get("cap", 1), "held": 0})
        p["held"] += e["n"] if e["state"] == "holding" else 0
    rank = {"holding": 0, "skipped": 1, "waiting": 2}
    es.sort(key=lambda e: (e["pool"], rank.get(e["state"], 3), e["order"]))
    for e in es:
        e["waited_s"] = int(now - e["queued"])
        e["pgid"] = _pgid(e["owner"])
        if e["state"] != "waiting":
            e["held_s"] = _held_s(e, now)
            e["group"] = _group(e["pgid"], e["owner"]) if e["pgid"] else None
    if a.json:
        print(json.dumps({"pools": pools, "entries": es}, sort_keys=True))
        return 0
    if not es:
        print("no run holds or waits for a pool")
    for pool, p in sorted(pools.items()):
        print("%s: %d of %d seat(s) held" % (pool, p["held"], p["cap"]))
        for e in (e for e in es if e["pool"] == pool):
            tail = {"holding": "since %s" % e.get("admitted", e["since"]),
                    "skipped": "outside the queue since %s: %s" % (e["since"], e.get("reason", "")),
                    "waiting": "waiting %ds: %s" % (e["waited_s"], e.get("why", ""))}[e["state"]]
            print("  %-8s %s %-24s n=%d pid=%s pgid=%s %s" % (e["state"], e["id"], e["label"],
                                                              e["n"], e["owner"], e["pgid"], tail))
            g = e.get("group")
            if g:
                print("           held %s · group %d proc%s, cpu %.1fs · owner %s wchan=%s" % (
                    _dur(e["held_s"]), g["procs"], "" if g["procs"] == 1 else "s", g["cpu_s"],
                    g["state"] or "?", g["wchan"]))
            if e["state"] != "waiting" and e["pgid"]:
                # a holder's seats are its run's: they free when the run's group goes
                print("           stop it: hs-rops kill %d" % e["pgid"])
    return 0


def cancel(a):
    """A waiting ticket only: a holder's seats are its run's, freed when the run ends."""
    with Ledger(a.dir) as led:
        e = next((e for e in led.entries() if e["id"] == a.id), None)
        if e is not None and e["state"] == "waiting" and led.drop(a.id):
            print("cancelled %s" % a.id)
            return 0
    if e is None:
        print("no ticket %s" % a.id, file=sys.stderr)
    else:
        print("ticket %s is %s, not waiting: its run (pid %s) owns it -- stop the run "
              "(hs-rops kill), which frees its seats" % (a.id, e["state"], e["owner"]),
              file=sys.stderr)
    return 1


def resize(a):
    with Ledger(a.dir) as led:
        e = next((e for e in led.entries() if e["id"] == a.id), None)
        if e is None or e["state"] != "waiting":
            print("no waiting ticket %s" % a.id, file=sys.stderr)
            return 1
        n = min(max(a.n, 1), e["cap"])
        if n > e["n"]:
            e["order"] = time.time()
        e["n"] = n
        led.put(e)
    print("%s now asks %d" % (a.id, n))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pool")
    sub = ap.add_subparsers(dest="verb", required=True)

    def common(p, owner=True):
        p.add_argument("--dir", required=True)
        if owner:
            p.add_argument("--pool", required=True)
            p.add_argument("--owner", type=int, required=True)
            p.add_argument("--label", default="run")
            p.add_argument("--nproc", type=int, default=os.cpu_count() or 1)
            p.add_argument("--cap", type=int, default=0)
        return p

    p = common(sub.add_parser("acquire"))
    p.add_argument("--n", type=_seats, default=1, help="seats asked, or `all` for the whole pool")
    p.add_argument("--hint", default="", help="said once, when the ticket has to queue or asks past the pool")
    p.add_argument("--wait", type=int, default=1800)
    p.add_argument("--deadline", type=_epoch, default=None,
                   help="epoch seconds: give up then, whatever --wait (one per run, all pools)")
    p.add_argument("--poll", type=float, default=2.0)
    p.add_argument("--backfill-s", type=float, default=600.0)
    p.add_argument("--loadavg", default="/proc/loadavg")
    p.add_argument("--no-brake", dest="brake", action="store_false")
    p.add_argument("--token", default="", help="marks the seat, for --rides/--takes-over")
    p.add_argument("--rides", action="append", default=[],
                   help="admitted with no seat while the pool's seat marked with this token is held")
    p.add_argument("--takes-over", action="append", default=[],
                   help="take over the pool's seat marked with this token, past the line")
    p = common(sub.add_parser("skip"))
    p.add_argument("--reason", default="")
    p = common(sub.add_parser("status"), owner=False)
    p.add_argument("--json", action="store_true")
    p = common(sub.add_parser("cancel"), owner=False)
    p.add_argument("id")
    p = common(sub.add_parser("resize"), owner=False)
    p.add_argument("id")
    p.add_argument("n", type=int)
    p = common(sub.add_parser("room"), owner=False)
    p.add_argument("--warn", type=int, default=ROOM_WARN_PCT)
    p.add_argument("--refuse", type=int, default=ROOM_REFUSE_PCT)
    a = ap.parse_args(argv)
    if a.verb == "acquire" and a.pool != CPU:
        a.brake = False
    try:
        return {"acquire": acquire, "skip": skip, "status": status, "cancel": cancel,
                "resize": resize, "room": room}[a.verb](a)
    except OSError as e:
        if e.errno not in _FULL:
            raise
        return _no_room(a, e)


if __name__ == "__main__":
    sys.exit(main())
