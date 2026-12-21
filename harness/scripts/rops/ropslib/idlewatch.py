"""`ROPS_IDLE_WARN`: a run whose process group does next to nothing for a while says so.

Measured on homelab: a suite ran 55 min with its workers near CPU 0, each test waiting out a
30 s connection timeout to a database the command itself had dropped. The client printed
nothing that told an idle run from a busy one, and the wait was found with py-spy on the
host. `ROPS_ENV_CHECK` could not see it: the database was there when the run started.

While a run is out, the client samples the far group (the pgid the wrapper stamps beside
its log) every `EVERY_S`. Over the last `ROPS_IDLE_WARN` seconds (default `WINDOW_S`;
`off`/`0` turns it off) a group under `CPU_FRAC` of one core gets one note on stderr --
what its processes wait on and the busiest of them -- and one more only after it has
worked again. Advisory: the run is never stopped, since a wait can be the work (an image
pull, a service coming up). CPU counts the group's live processes and what they reaped
(`cutime`/`cstime`), so a shell running many short commands does not read as idle. A
sample that fails (no python3 there, ssh down) is skipped, never a note.
"""
from __future__ import annotations

import collections
import contextlib
import sys
import threading
import time
from dataclasses import dataclass

from hs_family import UsageError
from rops.ropslib.transport import sq

KEY = "ROPS_IDLE_WARN"
WINDOW_S = 300
EVERY_S = 60.0
CPU_FRAC = 0.05
#: processes the note names
TOP = 3

#: Run with the sidecar's path: one tab-separated line per live process of the stamped group.
FAR_SRC = r"""import os, sys
try:
    pg = int(open(sys.argv[1]).read().strip() or 0)
except (OSError, ValueError):
    sys.exit(3)
if pg <= 1:
    sys.exit(3)
tck = os.sysconf("SC_CLK_TCK")
print("PG", pg, sep="\t")
for p in os.listdir("/proc"):
    if not p.isdigit():
        continue
    try:
        s = open("/proc/%s/stat" % p).read()
        f = s[s.rindex(")") + 2:].split()
        if int(f[2]) != pg:
            continue
        w = open("/proc/%s/wchan" % p).read().strip() or "-"
        a = open("/proc/%s/cmdline" % p, "rb").read().replace(b"\0", b" ").decode("utf-8", "replace")
        a = " ".join(a.split())[:100] or s[s.index("(") + 1:s.rindex(")")]
    except (OSError, ValueError, IndexError):
        continue
    print(p, f[0], sum(int(x) for x in f[11:15]) / tck, w if w != "0" else "-", a, sep="\t")
"""


@dataclass(frozen=True)
class Row:
    pid: int
    state: str
    cpu_s: float
    wchan: str
    args: str


def parse(text: str) -> "tuple[int, list[Row]] | None":
    pg, rows = None, []
    for ln in (text or "").splitlines():
        f = ln.split("\t")
        if f[0] == "PG" and len(f) == 2 and f[1].isdigit():
            pg = int(f[1])
        elif len(f) == 5 and f[0].isdigit():
            try:
                rows.append(Row(int(f[0]), f[1], float(f[2]), f[3], f[4]))
            except ValueError:
                continue
    return (pg, rows) if pg is not None and rows else None


def sample(host, side: str) -> "tuple[int, list[Row]] | None":
    r = host.run(f"python3 -I -c {sq(FAR_SRC)} {side}", timeout=20)
    return parse(r.stdout) if r.returncode == 0 else None


def window_s(cfg) -> int:
    raw = (cfg.get(KEY, "") or "").strip().lower()
    if raw == "":
        return WINDOW_S
    if raw == "off":
        return 0
    if not raw.isascii() or not raw.isdigit():
        raise UsageError(f"rops: {KEY} must be seconds or off, got {raw!r}")
    return int(raw)


def _dur(s: float) -> str:
    return f"{int(s) // 60}m{int(s) % 60:02d}s" if s >= 60 else f"{s:.0f}s"


def note(host_name: str, pg: int, used: float, span: float, rows: "list[Row]") -> str:
    waits = collections.Counter(r.wchan for r in rows).most_common(4)
    head = (f"[rops] idle on {host_name}: the run's group {pg} used {used:.1f}s of CPU in the last "
            f"{_dur(span)} (under {CPU_FRAC:.0%} of one core), {len(rows)} proc"
            f"{'' if len(rows) == 1 else 's'}; waiting on: "
            + ", ".join(f"{w} x{n}" for w, n in waits))
    busy = sorted(rows, key=lambda r: r.cpu_s, reverse=True)[:TOP]
    lines = [head] + [f"    pid {r.pid} {r.state} cpu {r.cpu_s:.1f}s wchan={r.wchan}  {r.args}" for r in busy]
    lines.append("    a run waiting out timeouts (a missing database, a lock, a network call) reads like "
                 "this; it is not stopped")
    return "\n".join(lines)


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


class Watch:
    """Fed by `tick`; samples at most every `every_s`, notes once per idle stretch."""

    def __init__(self, sampler, window: float, *, every_s: "float | None" = None,
                 clock=time.monotonic, say=_say, host_name: str = "?") -> None:
        self.sampler, self.window, self.clock, self.say = sampler, window, clock, say
        self.every_s = EVERY_S if every_s is None else every_s
        self.host_name = host_name
        self.hist: "collections.deque[tuple[float, float]]" = collections.deque()
        self.last: "float | None" = None
        self.noted = False

    def tick(self) -> None:
        now = self.clock()
        if self.last is not None and now - self.last < self.every_s:
            return
        self.last = now
        got = self.sampler()
        if got is None:
            return
        pg, rows = got
        self.hist.append((now, sum(r.cpu_s for r in rows)))
        while len(self.hist) > 1 and self.hist[1][0] <= now - self.window:
            self.hist.popleft()
        t0, c0 = self.hist[0]
        span = now - t0
        if span < self.window:
            return
        used = max(0.0, self.hist[-1][1] - c0)
        if used < CPU_FRAC * span:
            if not self.noted:
                self.noted = True
                self.say(note(self.host_name, pg, used, span, rows))
        else:
            self.noted = False


def for_run(cfg, host, side: str) -> "Watch | None":
    w = window_s(cfg)
    if not w:
        return None
    return Watch(lambda: sample(host, side), w, every_s=min(EVERY_S, w / 2),
                 host_name=getattr(host, "name", "?"))


@contextlib.contextmanager
def watching(cfg, host, side: str):
    """A thread ticking the run's watch while the caller blocks on it."""
    w = for_run(cfg, host, side)
    if w is None:
        yield
        return
    stop = threading.Event()

    def loop():
        while not stop.wait(min(1.0, w.every_s)):
            with contextlib.suppress(Exception):
                w.tick()

    t = threading.Thread(target=loop, name="rops-idle-watch", daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join(timeout=2)
