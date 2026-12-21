"""Running a command remotely and getting its REAL exit code back.

Three behaviors, each one a measurement this project already lost:

3. `pipefail` around the user command. `{ CMD; echo $?; } | tee` returns TEE's rc —
   pytest red, reported green.
4. The full log stays remote; only a tail comes back. `| tail -N` on the run you need
   to analyze destroys the evidence. Hit five times, once losing all 62 FAILED lines.
5. Kill by PGID, never by pid: `kill -9 <pid>` does not take down a `uv run` tree.

And one measured constraint that shapes the plain-ssh lane:

  A background job the command spawns (`... &`) inherits the write end of the pipe,
  so `tee` never sees EOF and ssh NEVER RETURNS — measured, exit 124 under timeout,
  reproduced 1/1 with tee and 0/3 without. The plain lane therefore redirects to a
  file (`> log 2>&1 < /dev/null`) instead of piping through tee. The tmux lane keeps
  tee because the pane itself has to see the output; there, the same jam surfaces as
  "pane busy forever", which is a diagnosable symptom rather than a hang.
"""
from __future__ import annotations

import contextlib
import hashlib
import itertools
import pathlib
import posixpath
import re
import secrets
import shlex
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

from hs_family import UsageError
from hs_family.codes import EXIT_BROKEN
from rops.ropslib import idlewatch
from rops.ropslib.config import DEFAULT_LOG_ROOT
from rops.ropslib.transport import Host, prelude, sq

RC_TIMEOUT = 124        # started, overran --timeout
RC_NOT_STARTED = 125    # never started (tmux lane only — see verbs/../tmux)
#: The log carried no `__RC=` line at all -- the remote read never captured a real
#: exit code (a jam, a kill mid-write, a log the wrapper never got to write). A
#: BROKEN read, not a refusal: nothing here declined on purpose. Sourced from
#: hs_family.codes rather than a new literal so this and the family's own
#: `UsageError`/an unclassified crash all mean the same "2" for the same reason.
RC_UNREADABLE = int(EXIT_BROKEN)
RC_VANISHED = 126       # started, its process group is gone, and no rc line was ever written
#: ssh's own exit when the session behind a run dies. Measured on the far host: the run
#: goes on (no terminal, so no hangup) and writes its rc line later; the log read at that
#: moment holds no rc line and read as RC_UNREADABLE for a suite that finished green.
SSH_LOST = 255

RC_SENTINEL = "__RC"    # the one name both lanes echo and both readers grep for

_BRE_SPECIAL = set(r".[]*^$\\")


def rc_marker_shell() -> str:
    """What the wrapper prints after the command: `__RC=$?` on a line of its own.

    The leading newline is unconditional: output that ends without one (`... | tr
    "\\n" " "`) put the marker at the end of the last line, `^__RC=` matched nothing,
    and a green suite read as 2. The plain lane could ask the log for its last byte;
    the tmux lane cannot (tee may not have written it yet), and one marker for both
    keeps the two logs one shape. The cost: a log that did end its line carries one
    blank line before the marker, which takes a line of every tail."""
    return f"printf '\\n%s\\n' \"{RC_SENTINEL}=$?\""


def rc_marker_grep() -> str:
    """What every reader greps for: `^__RC=`, BRE-escaped so the sentinel may change
    to anything without silently breaking the watcher (a `[` in the name would)."""
    esc = "".join("\\" + c if c in _BRE_SPECIAL else c for c in RC_SENTINEL)
    return f"^{esc}="



@dataclass
class Result:
    rc: int
    log: str            # remote path — the full evidence
    lines: int          # line count of that log
    tail: str
    host: str
    wall: float

    @property
    def ok(self) -> bool:
        return self.rc == 0


def report(res: "Result", *, prefix: str = "") -> int:
    """Print what a run produced and hand back its rc.

    Verbs return `run_remote(...).rc`, and an earlier version of the db verb did
    exactly that — which threw the tail away and left a failing compose call printing
    NOTHING at all. Returning through here makes dropping the evidence the harder path.
    """
    print(f"{prefix}[full log: {res.host}:{res.log} ({res.lines} lines)]")
    if res.tail:
        print(res.tail, end="" if res.tail.endswith("\n") else "\n")
    return res.rc


def log_dir(cfg) -> str:
    """The remote log dir: ROPS_LOG_DIR as resolved (per lane — config._apply_lane), else
    the shared default."""
    return cfg.get("ROPS_LOG_DIR") or DEFAULT_LOG_ROOT


def log_path(cfg, label: str) -> str:
    """The run's log, named after its label with every character a shell would read
    replaced: the path is spliced bare into each far-side command (`> out`, `tail`,
    `grep`, the pgid sidecar), so `--label "full suite"` split it and the run died on a
    parse error. The label as typed still reaches the queue, quoted (`lock_prelude`)."""
    stamp = int(time.time() * 1000)
    slug = re.sub(r"[^A-Za-z0-9._@+-]", "_", label)
    suffix = f"-{slug}" if label else ""
    return f"{log_dir(cfg)}/{stamp}{suffix}.log"


def pgid_path(out: str) -> str:
    """Sidecar next to the log: the process group the wrapped command runs in."""
    return out + ".pgid"


def pgid_stamp(out: str) -> str:
    """Shell fragment the wrapper runs FIRST: record its own process group.

    `/proc/self/stat` of the `cut` child — field 5 is pgrp, and the child inherits the
    group of the job it runs in. No `$$` (that is the interactive shell, not the job)
    and no `pgrep -f` (matches the ssh session issuing it)."""
    return f'cut -d" " -f5 /proc/self/stat > {pgid_path(out)}'


def alive_in_pgid(host: Host, pgid: str) -> int:
    """How many processes on the far side still belong to `pgid`, read from
    /proc/*/stat field 5 (after the `(comm)` — comm may hold spaces or parens).

    This is the second half of the watch loop: the sentinel says "finished and
    reported"; this says "nobody left to report". A log that will never get its rc
    line (kill -9, OOM, a reboot) reads as 124 forever without it."""
    if not pgid.strip().isdigit():
        return -1
    # awk, not `set -- $line`: the remote login shell may be zsh, where an unquoted
    # expansion does NOT word-split and `$3` is empty — measured on homelab: a live
    # `sleep` in the stamped group counted as 0 and a running job read as "vanished".
    # `cat` first so a stat file that disappears mid-scan cannot abort awk (mawk exits 2).
    cmd = ("cat /proc/[0-9]*/stat 2>/dev/null | awk -v pg=" + pgid.strip()
           + " '{ sub(/.*\\) /, \"\"); if ($3 == pg) n++ } END { print n + 0 }'")
    outp = host.out(cmd)
    return int(outp) if outp.strip().isdigit() else -1


def shell_command(cfg, command: str, label: str = "") -> str:
    """`prelude(cfg) && command`, handed to a DECLARED shell (`ROPS_SHELL`, default
    `bash`) as a single-quoted `-c` argument — never spliced into whatever shell
    ssh happened to start. Shared by BOTH lanes (`wrap` here, `tmux.wrap_tmux`): a
    command written in bash syntax means something else, or nothing, under the
    remote login shell (measured on homelab: zsh, `$BASH_VERSION` empty) — an
    unquoted multi-path variable does not word-split the way a bash caller wrote
    it, and `${PIPESTATUS[0]}` reads empty (no such array in zsh). A gate list ran
    ZERO tests and still reported rc 0. `sq()` carries the text through the login
    shell UNCHANGED, so it reaches a real declared shell regardless of what shell
    ssh started — one function, so a fix here is a fix in both lanes, not one lane
    fixed and the other left with the splice this replaces.

    `pipefail` is set HERE, inside the declared shell: an option set in the outer
    subshell does not cross into a fresh `bash -c`, and `pytest ... | tail -40`
    reported `__RC=0` while pytest was red. Probed in a subshell first — an unknown
    `set -o` is a special-builtin error that ENDS a non-interactive POSIX shell (a
    `ROPS_SHELL=sh` without the option must still run the command).
    """
    shell = cfg.get("ROPS_SHELL") or "bash"
    # Grouped, on lines of its own: a `&`, `||` or trailing `#` in the command then ends
    # inside the group instead of reaching the lock/cd chain (`cmd & grep x path`
    # backgrounded the `cd` too, and the grep ran in $HOME).
    body = (f"{PIPEFAIL} {step_lock(cfg, label)}\n{lock_prelude(cfg, label=label)} && "
            f"{prelude(cfg)} && {run_tmpdir(cfg)} && {{\n{command}\n}}")
    return f"{shell} -c {sq(body)}"


#: `rops_lock`'s step, run by `sh` as a process of its own that then becomes STEP (`exec`):
#: that process (`$$`) owns the seat, so the seat frees when the step ends, however it ends,
#: and a signal to the seat's owner reaches the step. The queue runs isolated (`-I`): a
#: `json.py` in the run's dir or a `PYTHONPATH` the run exports does not reach it. Its lines
#: go to stderr, out of what the step prints. Its arguments carry what
#: the run's shell knows (the queue's source, its ledger dir, wait, label, and the tokens
#: of the seats held around it), and it defines `rops_lock` again, so a step can nest one.
_STEP_SRC = r"""__ROPS_STEP=$1 __ROPS_POOL=$2 __L=$3 __ROPS_W=$4 __ROPS_LB=$5 __ROPS_TK=$6; shift 6
if [ $# -lt 3 ] || [ "$2" != "--" ] || [ -z "$1" ]; then
  echo "[rops] usage: rops_lock NAME -- STEP...: holds the machine-wide lock NAME (as --lock does) while STEP runs; nothing run" >&2
  exit 2
fi
__n=$1; shift 2
__r=; for __x in $__ROPS_TK; do __r="$__r --rides $__x"; done
python3 -I -c "$__ROPS_POOL" acquire --dir "$__L" --pool "lock $__n" --owner $$ --label "$__ROPS_LB:step" --wait "$__ROPS_W" --token "s$$" $__r >&2 || {
  __rc=$?
  echo "[rops] rops_lock $__n: the step did not run (rc $__rc); what the command ran before it ran" >&2
  exit $__rc
}
__ROPS_TK="$__ROPS_TK s$$"
""" + "%(fn)s" + r"""
[ "$1" = rops_lock ] && { "$@"; exit $?; }
exec "$@"
"""
_STEP_FN = ('rops_lock() { sh -c "$__ROPS_STEP" rops_lock "$__ROPS_STEP" "$__ROPS_POOL" '
            '"$__L" "$__ROPS_W" "$__ROPS_LB" "$__ROPS_TK" "$@"; }')


def step_lock(cfg, label: str = "") -> str:
    """`rops_lock NAME -- STEP...`, for the command to call: STEP holds the machine-wide
    lock NAME -- the pool `--lock NAME` queues on -- while it runs, and frees it when it
    ends, where `--lock` holds it for the command's whole life (a peer's `uv sync &&
    pytest && mypy && gates` held its suite lock 20-25 min for a 10-min pytest). A name
    the run holds, or a step around it, lets STEP straight through: the run never waits
    on itself. Past the run's lock wait, counted from when the step starts, the step does not
    run: rc 75, said by name on stderr, and an `&&` chain stops there. STEP is a command (a program, `sh -c '…'`), as for `timeout`:
    it runs in a process of its own, so the command's shell functions do not reach it."""
    lb = label or cfg.get("ROPS_LANE") or "run"
    return (f"__ROPS_STEP={sq(_STEP_SRC % {'fn': _STEP_FN})}; __ROPS_W={lock_wait(cfg)}; "
            f'__ROPS_LB={sq(lb)}; __ROPS_TK="r$$"; {_STEP_FN}')


def run_tmpdir(cfg) -> str:
    """With `ROPS_RUN_TMPDIR=on`, a `$TMPDIR` of the run's own under the host's, removed
    when the run's shell exits. One user's runs otherwise share
    `$TMPDIR/pytest-of-<user>/` (a peer measured 159 errors, `could not create numbered
    dir`, beside another lane's suite). Taken AFTER the queue, whose seat ledger lives in
    the host's `$TMPDIR` for every run to read, and after `ROPS_ENV`, so a `TMPDIR` it
    exports is the base.

    Off by default: a `TMPDIR` set before the command changes what a command choosing its
    own temp root decides -- `scripts/ci.sh` moves its tree to `/dev/shm` and checks the
    free-space floor only when `TMPDIR` is unset. bash runs the EXIT trap when a stop
    signal ends it too (measured: the reaper's group TERM); `ROPS_SHELL=sh`, a command
    that `exec`s, and one that sets its own EXIT trap leave the dir behind."""
    mode = (cfg.get("ROPS_RUN_TMPDIR") or "off").strip().lower()
    if mode not in ("on", "off"):
        raise UsageError(f"rops: ROPS_RUN_TMPDIR must be on or off, got {mode!r}")
    if mode == "off":
        return "true"
    return ('{ __ROPS_TMP=$(mktemp -d "${TMPDIR:-/tmp}/rops-run-XXXXXX") || '
            '{ echo "[rops] no temp dir for the run under ${TMPDIR:-/tmp}: nothing run"; exit 2; }; '
            "trap 'rm -rf -- \"$__ROPS_TMP\"' EXIT; "
            'export TMPDIR="$__ROPS_TMP"; }')


#: How long a run waits for its seats in the pools other runs hold, then gives up (75).
LOCK_WAIT_S = 1800
#: The longest wait a run may name: past it a timeout overflows (`OverflowError`, measured
#: at 2147483 s) instead of waiting.
LOCK_WAIT_MAX_S = 7 * 24 * 3600
#: The most a wait read off a `--timeout` leaves the call before ssh cuts it (`run_margin`): the queue's
#: give-up has to reach the client as rc 75 while the client still listens -- the ssh
#: connect and the far shell starting before the clock is read, one poll of the queue
#: (`pool_agent --poll`, 2 s) after the deadline, the rc line and the log reads after it.
#: Measured: a wait equal to the timeout read 124 every time, never 75. What the margin does
#: NOT do: a run admitted late (inside the last RUN_MARGIN_S of its timeout) has only that
#: long left to run before the cut, so its caller reads 124 with `[rops] detached` and the
#: command goes on over there and writes its own rc (`fetch --wait <log>`). That is a run that
#: started and overran, not the queue outliving its client: 124 then means "it ran".
RUN_MARGIN_S = 60
#: The least margin: one poll after the deadline and the rc line, on a short `--timeout`.
RUN_MARGIN_MIN_S = 5


def run_margin(timeout) -> int:
    """The margin a wait read off `timeout` leaves before the cut: a quarter of it, at least
    `RUN_MARGIN_MIN_S`, at most `RUN_MARGIN_S` -- a fixed 60 s left `--timeout 60` a 1 s
    wait. 60 -> 15 (waits 45), 300 -> 60 (waits 240), 1860 -> 60 (waits 1800)."""
    return min(RUN_MARGIN_S, max(RUN_MARGIN_MIN_S, int(timeout) // 4))


RC_LOCK_BUSY = 75
#: `ROPS_CORES`: a run's seats in the machine's `cpu` pool; this value takes the pool.
ALL_CORES = "all"

#: The far side's queue (`pool_agent.py`), sent with every locked command. Without
#: python3 there is no queue, and a run never goes ahead unqueued.
_POOL_SRC = pathlib.Path(__file__).with_name("pool_agent.py").read_text(encoding="utf-8")
_POOL_FN = r"""__rops_pool() {
  command -v python3 >/dev/null 2>&1 || { echo "[rops] python3 is not on this host: rops queues every run with it -- install python3; nothing run"; return 2; }
  python3 -I -c "$__ROPS_POOL" "$@"
}"""


def locked_env(cfg) -> "list[str]":
    """The `ROPS_ENV` entries `ROPS_LOCK_ENV` names as exclusive (a DB URL): runs that
    export the same value take turns. Undeclared, an env is no lock — a shared
    `PYTHONDONTWRITEBYTECODE` would otherwise serialize every lane."""
    names = set(cfg.csv("ROPS_LOCK_ENV"))
    if not names:  # ROPS_ENV unread: one templating the lane refuses a call with none
        return []
    return sorted(e for e in cfg.csv("ROPS_ENV") if e.split("=", 1)[0] in names)


def lock_names(cfg) -> "list[str]":
    """`ROPS_LOCK` (and `run --lock`): names a run queues on machine-wide, for what
    no lane dir or env names. Sorted: every run takes them in one order, so `--lock P
    --lock Q` and `--lock Q --lock P` cannot each hold one and wait on the other."""
    return sorted(set(cfg.csv("ROPS_LOCK")))


def cores(cfg) -> str:
    """`ROPS_CORES` checked: a positive integer, `all`, or "" (no cpu seat)."""
    v = (cfg.get("ROPS_CORES") or "").strip()
    if v and v != ALL_CORES and not (v.isascii() and v.isdigit() and int(v) > 0):
        raise UsageError(f"rops: ROPS_CORES/--cores must be a positive integer or "
                         f"`{ALL_CORES}`, got {v!r}")
    return v


#: the operators a token of shell punctuation is made of, longest first
_OP_RE = re.compile(r"&&|\|\||\|&|;;|>>|>\||>&|&>|<&|[;&|()<>]|\n")


def _tokens(command: str) -> "list[str]":
    """`command` as words and operators: a `\\`-newline joins its lines, a newline is an
    operator (it ends a command as `;` does), and punctuation glued together (`|\n`,
    `)>`) is split into its operators. Raises ValueError on unbalanced quotes."""
    lex = shlex.shlex(command.replace("\\\n", " "), posix=True,
                      punctuation_chars=";&|()<>\n")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    out: "list[str]" = []
    for tok in lex:
        if tok and set(tok) <= set(";&|()<>\n"):
            out.extend(_OP_RE.findall(tok))
        else:
            out.append(tok)
    return out


def _is_op(tok: str) -> bool:
    return bool(tok) and set(tok) <= set(";&|()<>\n")


def _segments(command: str) -> "list[list[str]]":
    """`command`'s simple commands: tokens split at every shell operator, also one
    glued to a word (`cd w;`) and a newline."""
    out: "list[list[str]]" = [[]]
    for tok in _tokens(command):
        if _is_op(tok):
            out.append([])
        else:
            out[-1].append(tok)
    return [seg for seg in out if seg]


def _runs_pytest(seg: "list[str]") -> bool:
    return any(posixpath.basename(t) in ("pytest", "py.test") for t in seg)  # `-m pytest` too


#: programs a pytest's output may be piped through and still end in the log, summary kept
_KEEPS_THE_END = frozenset({"tail", "tee", "cat"})
#: what may run before the pytest, joined by `&&`: it sets up, prints no suite
_SETUP = frozenset({"cd", "export", "source", ".", "set", "unset", "true", ":"})
#: words that start another program in front of the one named after them
_LAUNCHERS = frozenset({"exec", "time", "nice", "env", "command", "nohup"})
_RUNNERS = frozenset({"uv", "poetry", "pdm", "hatch", "pipenv", "rye"})
#: a redirection taking stdout away: `>`, `>>`, `1>`, `&>`, `>|` -- not `2>`, `>&2`
_STDOUT_MOVED_RE = re.compile(r"(?:^|[^\w>&-])1?(?:>>?|>\||&>>?)(?!&2)|(?:^|\s)1?>&(?!2)")


def past_step_lock(words: "list[str]") -> "list[str]":
    """`words` past a leading `rops_lock NAME --`: the step it runs. The same list when
    it does not start so."""
    if len(words) > 3 and words[0] == "rops_lock" and words[2] == "--":
        return words[3:]
    return words


def _program(seg: "list[str]") -> "list[str]":
    """`seg` from the program it runs: past `VAR=x`, launchers (`exec`, `env`, `timeout
    5m`) and a runner's `run` (`uv run`, `poetry run`) with its options."""
    w = list(seg)
    while w:
        if "=" in w[0] and w[0].split("=", 1)[0].isidentifier():
            w = w[1:]
        elif w[0] in _LAUNCHERS:
            w = w[1:]
        elif past_step_lock(w) is not w:
            w = past_step_lock(w)
        elif w[0] == "timeout":
            w = w[1:]
            while w and (w[0].startswith("-") or w[0][:1].isdigit()):
                w = w[1:]
        elif posixpath.basename(w[0]) in _RUNNERS and w[1:2] == ["run"]:
            w = w[2:]
            while w and w[0].startswith("-"):
                w = w[1:]
        else:
            return w
    return w


def _prints_a_summary(w: "list[str]") -> bool:
    """`w` (from its program) is a pytest that closes with a summary line: not
    `--version`/`--help`, not quiet twice on its own line (`-qq`: pytest drops the
    line), not without its terminal reporter (`-p no:terminal`)."""
    prog = posixpath.basename(w[0]) if w else ""
    if prog in ("pytest", "py.test"):
        args = w[1:]
    elif prog.startswith("python") and any(w[i:i + 2] == ["-m", "pytest"] for i in range(1, len(w))):
        args = w[w.index("pytest", 1) + 1:]
    else:
        return False
    if {"--version", "-V", "--help", "-h"} & set(args):
        return False
    if "no:terminal" in [args[i + 1] for i, t in enumerate(args[:-1]) if t == "-p"] \
            or "-pno:terminal" in args:
        return False
    quiet = sum(len(t) - 1 for t in args if t[:1] == "-" and set(t[1:]) == {"q"}) \
        + args.count("--quiet")
    loud = sum(len(t) - 1 for t in args if t[:1] == "-" and set(t[1:]) == {"v"}) \
        + args.count("--verbose")
    return quiet - loud < 2


def summary_owed(command: str) -> bool:
    """`command` is one pytest whose closing summary line lands in the run's log: in
    the one shape read for sure -- setup steps joined by `&&` (`cd`, `export`), then
    the pytest as the program it runs (not `pip install pytest`), piped only into a
    program keeping the end (`| tail -40`, `| tee x`), no redirection of stdout
    (`2>`, `2>&1`, `>&2` keep it). Any other shape (`;`, `||`, `&`, a group, a second
    line, `bash -c`) is not read, so owes nothing: a check that cannot tell must not
    turn a green run red."""
    try:
        toks = _tokens(command)
    except ValueError:
        return False
    if any(_is_op(t) and t not in ("&&", "|", "|&", ">", ">>", ">&", "&>", ">|", "<", "<&")
           for t in toks):
        return False
    chain: "list[list[str]]" = [[]]
    for t in toks:
        if t == "&&":
            chain.append([])
        else:
            chain[-1].append(t)
    *setup, last = chain
    if any(not seg or _program(seg)[:1] and _program(seg)[0] not in _SETUP for seg in setup):
        return False
    pipeline: "list[list[str]]" = [[]]
    for t in last:
        if t in ("|", "|&"):
            pipeline.append([])
        else:
            pipeline[-1].append(t)
    head, *rest = pipeline
    if any(not seg or posixpath.basename(seg[0]) not in _KEEPS_THE_END for seg in rest):
        return False
    words = [t for t in head if not _is_op(t)]
    if not _prints_a_summary(_program(words)):
        return False
    # read the redirections off the text itself: `2 >` and `2>` lex alike
    return not _STDOUT_MOVED_RE.search(command)


#: pytest's closing line: `3 passed in 1.2s`, `1 failed, 2 passed, 1 warning in 3s`,
#: `4 tests collected in 0.01s`, `no tests ran in 0.01s` (grep -E)
SUMMARY_RE = (r"[0-9]+ (passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?|"
              r"tests? collected)\b.* in [0-9.]+s|no tests ran in [0-9.]+s")


#: programs that run as one light process: a command made only of these takes one seat
_ONE_SEAT = frozenset({"find", "head", "tail", "cat", "less", "ls", "grep", "egrep", "fgrep", "rg",
                       "wc", "sed", "awk", "cut", "sort", "uniq", "tr", "echo", "printf", "stat",
                       "du", "df", "test", "[", "true", "false", "jq", "yq", "git", "readlink",
                       "realpath", "basename", "dirname", "diff", "cmp", "file", "sha256sum",
                       "md5sum", "date", "uptime", "pwd", "cd", "export", "sleep", "which", "ps",
                       "pgrep", "free", "nproc", "tee", "mkdir", "rm", "cp", "mv", "touch", "ln",
                       "tar", "zcat", "id", "hostname", "uname"})


def _one_process(seg: "list[str]") -> bool:
    """One light process: its program (past `VAR=x`) is in `_ONE_SEAT`, or a python
    running an inline `-c` line."""
    words = [t for t in seg if not ("=" in t and t.split("=", 1)[0].isidentifier())]
    words = past_step_lock(words)
    if not words:
        return True
    prog = posixpath.basename(words[0])
    if prog in _ONE_SEAT:
        return True
    return prog.startswith("python") and "-c" in words[1:2]


#: programs that may run wide and name no width: a script, a build, a package runner.
#: `make`/`ninja` say theirs with `-jN`.
_WIDE = frozenset({"bash", "sh", "zsh", "dash", "make", "gmake", "ninja", "cmake", "cargo", "go",
                   "gradle", "gradlew", "mvn", "mvnw", "npm", "pnpm", "yarn", "bun", "npx", "bunx",
                   "tsc", "docker", "podman", "docker-compose", "bazel", "dotnet", "tox", "nox",
                   "xargs", "parallel"})
_JS_RUNNERS = ("vitest", "jest")
#: a test file vitest/jest runs in one worker of its own
_JS_TEST_FILE_RE = re.compile(r"\.(test|spec)\.[cm]?[jt]sx?$")


def _js_runner_width(w: "list[str]") -> "tuple[bool, int | None]":
    """(runs vitest/jest, its seats): `--maxWorkers N` / `-w N`, `1` for
    `--runInBand`/`-i`/`--no-file-parallelism`, else one per named test file, else None
    (it runs as wide as the machine). Found within a package runner (`npx`, `pnpm exec`)."""
    at = next((i for i, t in enumerate(w[:3]) if posixpath.basename(t) in _JS_RUNNERS), None)
    if at is None:
        return False, None
    args, files, other = w[at + 1:], 0, False
    i = 0
    while i < len(args):
        t = args[i]
        if t in ("--runInBand", "-i", "--no-file-parallelism"):
            return True, 1
        if t in ("--maxWorkers", "-w") and i + 1 < len(args):
            v = args[i + 1]
            return True, (max(int(v), 1) if v.isascii() and v.isdigit() else None)
        if t.startswith("--maxWorkers="):
            v = t.split("=", 1)[1]
            return True, (max(int(v), 1) if v.isascii() and v.isdigit() else None)
        if _JS_TEST_FILE_RE.search(t):
            files += 1
        elif not t.startswith("-") and not (i == 0 and t in ("run", "watch")):
            other = True  # a name filter, or a flag's value: either may match many files
        i += 1
    return True, (files if files and not other else None)


def _seats_of(seg: "list[str]") -> "int | None":
    """Seats one non-pytest simple command takes; None for the whole pool."""
    if _one_process(seg):
        return 1
    w = _program(seg)
    if not w:
        return 1
    js, n = _js_runner_width(w)
    if js:
        return n
    prog = posixpath.basename(w[0])
    if prog in ("make", "gmake", "ninja"):
        for i, t in enumerate(w[1:], 1):
            v = w[i + 1] if t == "-j" and i + 1 < len(w) else t[2:] if t.startswith("-j") else ""
            if v.isascii() and v.isdigit() and int(v) > 0:
                return int(v)
        return None
    if prog in _WIDE or prog.endswith(".sh") or w[0].startswith("./"):
        return None
    return 1


def width(command: str) -> str:
    """The cpu seats a command asks for: the widest of its simple commands. A pytest's is
    its xdist `-n` / `--numprocesses` (`0`: one process), the whole pool when it names
    none (`auto`, `logical`, or no flag); a vitest/jest's is its `--maxWorkers`, else
    one per test file it names, else the whole pool; a script or build (`_WIDE`) the
    whole pool, but `make -jN` N; any other program one seat. Another program's `-n`
    (`tail -n 200`) is no width."""
    try:
        every = _segments(command)
    except ValueError:
        return ALL_CORES
    if not every:
        return ALL_CORES
    seats = [_n_of(seg) if _runs_pytest(seg) else _seats_of(seg) for seg in every]
    known = [n for n in seats if n is not None]
    if len(known) < len(seats):
        return ALL_CORES
    return str(max(known))


def _n_of(seg: "list[str]") -> "int | None":
    """The process count one pytest command names with `-n`; None when it names none
    or a word (`auto`, `logical`) -- the whole pool."""
    for i, t in enumerate(seg):
        v = None
        if t in ("-n", "--numprocesses") and i + 1 < len(seg):
            v = seg[i + 1]
        elif t.startswith("--numprocesses="):
            v = t.split("=", 1)[1]
        elif t.startswith("-n") and len(t) > 2 and not t.startswith("--"):
            v = t[2:].lstrip("=")
        if v is not None:
            return max(int(v), 1) if v.isascii() and v.isdigit() else None
    return None


#: said once while a run queues for the whole pool only because its pytest names no width
NO_WIDTH_HINT = ("this pytest names no -n, so it holds the whole cpu pool (its own config may "
                 "run it wide); a serial run can pass --cores 1, a short one --skip-queue \"why\"")
UNKNOWN_WIDTH_HINT = ("this command names no width (no pytest -n, a program that may run wide), so "
                      "it holds the whole cpu pool; a one-process run can pass --cores 1, a short "
                      "one --skip-queue \"why\"")
JS_NO_WIDTH_HINT = ("this vitest/jest names no --maxWorkers and no test files, so it holds the "
                    "whole cpu pool; name the files, pass --maxWorkers N, or --cores N")


def seated(cfg, command: str, *, why: str = "the command's width"):
    """`cfg` holding the cpu seats `command` runs at: its declared `ROPS_CORES` when it
    has one, else `width(command)` -- `run` and `ci run`; an alias sets its width as
    `--cores` first, and `bench` holds the whole pool. A pytest naming no width carries
    `NO_WIDTH_HINT` (`ROPS_CORES_HINT`) for the queue to say."""
    if (cfg.get("ROPS_CORES") or "").strip():
        return cfg
    w = width(command)
    cfg = cfg.override("ROPS_CORES", w, why)
    if w == ALL_CORES:
        hint = (NO_WIDTH_HINT if _names_no_width(command) else
                JS_NO_WIDTH_HINT if _js_no_width(command) else UNKNOWN_WIDTH_HINT)
        cfg = cfg.override("ROPS_CORES_HINT", hint, why)
    return cfg


def _names_no_width(command: str) -> bool:
    """A pytest among `command`'s simple commands names no `-n` (the whole pool by width)."""
    try:
        return any(_n_of(seg) is None for seg in _segments(command) if _runs_pytest(seg))
    except ValueError:
        return False


def _js_no_width(command: str) -> bool:
    """A vitest/jest among `command`'s simple commands names neither a width nor its files."""
    try:
        return any(_js_runner_width(_program(seg)) == (True, None) for seg in _segments(command))
    except ValueError:
        return False


def _seconds(raw: str, what: str) -> int:
    """`raw` as a wait in whole seconds, 1..`LOCK_WAIT_MAX_S`, else a UsageError naming
    `what` (ASCII: `int` refuses `²`)."""
    raw = raw.strip()
    if not (raw.isascii() and raw.isdigit() and int(raw) > 0):
        raise UsageError(f"rops: {what} must be a positive whole number of seconds, got {raw!r}")
    if int(raw) > LOCK_WAIT_MAX_S:
        raise UsageError(f"rops: {what} is at most {LOCK_WAIT_MAX_S} seconds (7 days), got {raw}")
    return int(raw)


def lock_wait(cfg) -> int:
    """Seconds a run waits for its seats before it gives up: `ROPS_LOCK_WAIT` (which
    `--lock-wait` and a typed `--timeout` set for one call), else `LOCK_WAIT_S`."""
    raw = cfg.get("ROPS_LOCK_WAIT") or ""
    if not raw.strip():
        return LOCK_WAIT_S
    src = cfg.source("ROPS_LOCK_WAIT") if hasattr(cfg, "source") else "config"
    return _seconds(raw, f"ROPS_LOCK_WAIT [{src}]")


def with_lock_wait(cfg, value, flag: str = "--lock-wait"):
    """`cfg` waiting `value` seconds for its seats, tagged `flag` (doctor's provenance)."""
    return cfg.override("ROPS_LOCK_WAIT", str(_seconds(str(value), flag)), flag)


class DefaultTimeout(int):
    """A verb's `--timeout` as nobody typed it: an `int` everywhere, but no reason to wait
    longer for seats than `LOCK_WAIT_S` (`with_wait`)."""


def add_lock_wait_arg(p, what: str = "this run") -> None:
    """`--lock-wait S`, the same on every verb that queues for seats."""
    p.add_argument("--lock-wait", default=None, metavar="S",
                   help=f"seconds {what} waits for its seats, ALL of its pools together (lane "
                        f"dir, --lock, env locks, cpu: one deadline), before it gives up with "
                        f"rc 75 and nothing run; at most {LOCK_WAIT_MAX_S}. Default "
                        f"ROPS_LOCK_WAIT, else {LOCK_WAIT_S} or a typed longer --timeout, "
                        f"never past --timeout less a quarter of it ({RUN_MARGIN_MIN_S}-"
                        f"{RUN_MARGIN_S}s)")


def with_wait(args):
    """`args.cfg` with how long this call waits for its seats. Named -- `--lock-wait`, else a
    declared `ROPS_LOCK_WAIT` -- it is kept as named, and said once when it reaches within
    `run_margin` of the call's `--timeout` (typed or the verb's default): a run still
    queued then reads 124, detached, not 75. A typed timeout shorter than a named wait
    ending well before it is said too. Nothing named: `LOCK_WAIT_S`, or a typed `--timeout`
    less `run_margin` when that is longer -- and never past the timeout less
    `run_margin` (at least 1 s), so the give-up reaches the caller as rc 75 before ssh
    cuts the call, whatever the timeout, the verb's own default included. The lane dir
    wait reads the same cfg, so a lane rebuilt for the run waits as long."""
    cfg = args.cfg
    if getattr(args, "lock_wait", None) is not None:
        cfg = with_lock_wait(cfg, args.lock_wait)
    timeout = getattr(args, "timeout", None)
    typed = timeout is not None and not isinstance(timeout, DefaultTimeout)
    if (cfg.get("ROPS_LOCK_WAIT") or "").strip():
        wait = lock_wait(cfg)
        src = cfg.source("ROPS_LOCK_WAIT")
        if timeout is not None and wait >= timeout - run_margin(timeout):
            print(f"note: the queue waits up to {wait}s ({src}), within "
                  f"{run_margin(timeout)}s of "
                  f"--timeout {timeout}s{'' if typed else ' (the default)'} or past it: a run "
                  f"still queued then reads rc 124 and goes on detached, not rc 75",
                  file=sys.stderr)
        elif typed:
            print(f"note: the queue gives up at {wait}s ({src}), before --timeout {timeout}s",
                  file=sys.stderr)
    elif timeout is not None:
        cut = max(1, timeout - run_margin(timeout))
        wait = min(max(LOCK_WAIT_S, cut) if typed else LOCK_WAIT_S, cut, LOCK_WAIT_MAX_S)
        if wait != LOCK_WAIT_S:
            cfg = with_lock_wait(cfg, wait, "--timeout")
    return cfg


def lock_prelude(cfg, wait_s: int | None = None, *, label: str = "", token: str = "") -> str:
    """Shell that takes, for the command's whole life, a seat in each pool the run
    needs (`pool_agent.py`): the remote dir (resolved, so `~/x` and `/home/u/x` are
    one); its `ROPS_CORES` seats in the machine's `cpu` pool -- or, with
    `ROPS_QUEUE_SKIP`, a record that it runs outside that queue and why; then each
    `ROPS_LOCK` name and the `ROPS_LOCK_ENV` values (keyed by a hash, so no value
    reaches the script or the ledger), one seat each. Cores before names: a
    `rops_lock` step takes a name while its run holds cores, so a run waiting for cores
    must hold no name -- else each waits on the other until one gives up. The seats are the shell's (`$$`):
    they free when the command ends, however it ends.

    The wait is the RUN's, not each pool's: the far clock is read once (by python3, which
    the queue needs anyway) and every pool gives up at that one deadline. A wait per pool let a run queued on N pools wait N
    times as long, past the client's ssh cut, and run after the client had gone.

    The dir seat names the holds this thread has open (`dir_scope`): riding on them, or
    taking them over once `hand_over` said so; `token` marks the seat a hold takes. The
    dir is the one the far side resolves, an absent one through its nearest existing
    parent, so a lane its first build has yet to make is the same seat once it is made."""
    wait = int(wait_s) if wait_s is not None else lock_wait(cfg)
    remote = cfg.get("ROPS_REMOTE_DIR", "~")
    label = sq(label or cfg.get("ROPS_LANE") or "run")
    base = f'--dir "$__L" --owner $$ --label {label}'

    def take(pool: str, extra: str = "") -> str:
        return (f'__rops_pool acquire {base} --pool {pool} --wait {wait} --deadline "$__DL"'
                f'{extra} || exit $?')

    parts = [f"__ROPS_POOL={sq(_POOL_SRC)}", _POOL_FN,
             # read by the python3 the queue runs on (no `date` needed); without python3
             # `__rops_pool` refuses the run before any pool is asked
             f"{{ __DL=$(python3 -c 'import time; print(int(time.time()) + {wait})' "
             f"2>/dev/null); true; }}",
             '__L="${TMPDIR:-/tmp}/rops-locks-$(id -u)"',
             # the temp dir every write of the run lands in has room, before any seat is taken
             '__rops_pool room --dir "$__L" || exit $?',
             f'__D=$(cd {remote} 2>/dev/null && pwd -P || python3 -c {sq(_REALPATH)} '
             f'{sq(remote)} 2>/dev/null || echo {sq(remote)})',
             take('"dir $__D"', _hold_args(token))]
    n = cores(cfg)
    skip = (cfg.get("ROPS_QUEUE_SKIP") or "").strip()
    if n and skip:
        parts.append(f"__rops_pool skip {base} --pool cpu --reason {sq(skip)} || exit $?")
    elif n:
        cap = cfg.get("ROPS_CPU_CAP").strip()
        if cap and not (cap.isascii() and cap.isdigit() and int(cap) > 0):
            raise UsageError(f"rops: ROPS_CPU_CAP must be a positive integer, got {cap!r}")
        brake = (cfg.get("ROPS_CPU_BRAKE") or "on").strip().lower()
        if brake not in ("on", "off"):
            raise UsageError(f"rops: ROPS_CPU_BRAKE must be on or off, got {brake!r}")
        hint = (cfg.get("ROPS_CORES_HINT") or "").strip()
        # `all` goes over as the word: the far-side agent turns it into its own pool number
        parts.append(take("cpu", f" --n {ALL_CORES if n == ALL_CORES else int(n)}"
                          + (f" --cap {int(cap)}" if cap else "")
                          + (" --no-brake" if brake == "off" else "")
                          + (f" --hint {sq(hint)}" if hint else "")))
    # marked with the run's token: a `rops_lock` step on a name the run holds rides on it
    parts += [take(sq(f"lock {name}"), ' --token "r$$"') for name in lock_names(cfg)]
    env = locked_env(cfg)
    if env:
        key = hashlib.sha1(",".join(env).encode()).hexdigest()[:16]
        names = ", ".join(e.split("=", 1)[0] for e in env)
        parts.append(take(sq(f"ROPS_ENV {names} #{key}")))
    return parts[0] + "\n" + parts[1] + "\n" + " && ".join(parts[2:])


_REALPATH = "import os, sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))"
#: what the far shell of a hold prints once its seat is admitted
HELD = "[rops] held"
#: A hold's client beats on its pipe every `HOLD_BEAT_S`; the far shell gives the seat up
#: once no beat came for `HOLD_LAPSE_S`. EOF alone never reaches it from a client gone with
#: its network: the shell sat in `read`, CPU 0, until TCP keepalive (~2 h by default).
HOLD_BEAT_S = 20
HOLD_LAPSE_S = 90
_HOLDS = threading.local()


def _scope() -> "list[list] | None":
    """The holds open on this thread, each `[token, handing, proc, dir, queued]`; None
    outside a `dir_scope`."""
    return getattr(_HOLDS, "scope", None)


def _hold_args(token: str) -> str:
    """The open holds a seat rides on (or takes over), and the token marking its own."""
    return ("".join(f" --{'takes-over' if h[1] else 'rides'} {h[0]}" for h in _scope() or ())
            + (f" --token {token}" if token else ""))


@contextlib.contextmanager
def dir_scope():
    """Inside it, a wait for a dir (`wait_for_dir`) holds the dir's seat until the scope
    ends -- or until the command the dir was made ready for takes it (`hand_over`). Two
    runs on one lane each waited for the lane to be free, then both rebuilt it: one
    `rsync --delete` ran under the other (`file has vanished`, rc 24) and the command
    never ran (measured). A wait holds nothing; a hold keeps every other run's seat out
    from the wait to the command, and the scope's own steps ride on it. Nested: the
    outer scope owns the holds."""
    if _scope() is not None:
        yield
        return
    _HOLDS.scope = []
    try:
        yield
    finally:
        holds, _HOLDS.scope = _HOLDS.scope, None
        for h in holds:
            _release(h[2])


def hand_over() -> None:
    """The next seat this thread takes in a held dir takes the hold over, in the same
    mutex hold that drops it: no other run has the dir between the two."""
    for h in _scope() or ():
        h[1] = True


_BEATS: "dict[int, tuple[threading.Event, threading.Thread]]" = {}


def _beat(proc) -> None:
    """A line on the hold's pipe every `HOLD_BEAT_S` until `_release` stops it."""
    stop, every = threading.Event(), HOLD_BEAT_S

    def loop():
        while not stop.wait(every):
            try:
                proc.stdin.write("\n")
                proc.stdin.flush()
            except (OSError, ValueError):
                return
    t = threading.Thread(target=loop, name="rops-hold-beat", daemon=True)
    _BEATS[proc.pid] = (stop, t)
    t.start()


def _release(proc) -> None:
    beat = _BEATS.pop(proc.pid, None)
    if beat is not None:
        beat[0].set()
        beat[1].join(timeout=5)
    for f in (proc.stdin, proc.stdout):
        try:
            f.close()
        except OSError:
            pass
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _hold(cfg, host, remote_dir: str, scope: list) -> int:
    """`remote_dir`'s seat, held by a far shell kept open on a pipe: when this process
    ends, however it ends, the pipe closes and the seat frees -- and when no beat (`_beat`)
    reached it for `HOLD_LAPSE_S`, a client gone with no EOF. 0 once held (or already
    held in this scope), else the rc the wait ended with (75: gave up)."""
    if any(h[3] == remote_dir for h in scope):
        return 0
    for key in ("ROPS_LOCK", "ROPS_CORES", "ROPS_QUEUE_SKIP", "ROPS_LOCK_ENV"):
        if cfg.get(key):
            cfg = cfg.override(key, "", "dir hold")
    at = cfg.override("ROPS_REMOTE_DIR", remote_dir, "dir hold")
    wait = lock_wait(at)
    token = secrets.token_hex(8)
    label = f"build {cfg.get('ROPS_LANE') or posixpath.basename(remote_dir.rstrip('/'))}"
    proc = host.open(f"bash -c {sq(lock_prelude(at, wait, label=label, token=token) + f' && echo {sq(HELD)} && while read -r -t {int(HOLD_LAPSE_S)} _; do :; done')}")
    cut = threading.Timer(wait + 60, proc.kill)
    cut.start()
    held = queued = False
    try:
        for line in proc.stdout:
            if line.rstrip("\n") == HELD:
                held = True
                break
            queued = queued or line.startswith("[rops] queued:")
            print(line.rstrip("\n"))
    finally:
        cut.cancel()
    if held:
        _beat(proc)
        scope.append([token, False, proc, remote_dir, queued])
        return 0
    _release(proc)
    rc = proc.returncode
    print(f"!! lane dir {remote_dir}: no hold on it (rc {rc}) -- nothing written there")
    return rc if rc and rc > 0 else EXIT_BROKEN


def waited_for(remote_dir: str) -> bool:
    """This scope's hold on `remote_dir` had to queue: another run had the dir first."""
    return any(h[3] == remote_dir and h[4] for h in _scope() or ())


def wait_for_dir(cfg, host, remote_dir: str) -> int:
    """Block until no run holds `remote_dir` (bounded as a run is): a lane rebuild
    rewrites the tree a running suite reads. Inside a `dir_scope` the seat is held, not
    only waited for."""
    scope = _scope()
    if scope is not None:
        return _hold(cfg, host, remote_dir, scope)
    at = cfg.override("ROPS_REMOTE_DIR", remote_dir, "lane")
    wait = lock_wait(cfg)
    r = host.run(f"bash -c {sq(lock_prelude(at, wait) + ' && true')}", timeout=wait + 60)
    if r.returncode:
        print((r.stdout or "").strip() or f"!! lane dir {remote_dir}: lock wait rc {r.returncode}")
    elif "[rops] queued:" in (r.stdout or ""):
        print((r.stdout or "").strip())
    return r.returncode


#: Turn pipefail on only where the shell has it; see `shell_command`.
PIPEFAIL = "(set -o pipefail) 2>/dev/null && set -o pipefail;"


def wrap(cfg, command: str, out: str, label: str = "") -> str:
    """The remote one-liner. `setopt local_options pipefail` is zsh; the `2>/dev/null`
    lets a bash/sh login shell fall through instead of dying on an unknown setopt —
    measured on this host: the login shell IS zsh, so pipefail is live. It covers the
    OUTER shell only; the user command's own pipes get it from `shell_command`.
    """
    return ("{ ( setopt local_options pipefail 2>/dev/null; " + pgid_stamp(out) + "; "
            + shell_command(cfg, command, label)
            + ' ) ; ' + rc_marker_shell() + ' ; } >> ' + out + " 2>&1 < /dev/null")


def read_result(host: Host, out: str, tail_n: int, started: float) -> Result:
    lines = host.out(f"wc -l < {out} 2>/dev/null") or "0"
    try:
        tail = host.run(f"tail -n {tail_n} {out}").stdout
    except UnicodeDecodeError:  # a binary byte in the tail is evidence, not a reason to lose the rc
        tail = host.run(f"tail -n {tail_n} {out}", errors="replace").stdout
    rc_line = host.out(f"grep '{rc_marker_grep()}' {out} 2>/dev/null | tail -1")
    value = rc_line.partition("=")[2]
    # ASCII: `str.isdigit` accepts `²`, which `int` refuses.
    rc = int(value) if value.isascii() and value.isdigit() else RC_UNREADABLE
    return Result(rc=rc, log=out, lines=int(lines.strip() or 0), tail=tail,
                  host=host.name, wall=time.perf_counter() - started)


def run_remote(cfg, host: Host, command: str, *, timeout_s: int,
               tail: int | None = None, label: str = "") -> Result:
    """Plain-ssh lane. Blocks until the command finishes or ssh is cut at timeout."""
    tail_n = tail if tail is not None else int(cfg.get("ROPS_TAIL", "60"))
    out = log_path(cfg, label)
    host.run(f"mkdir -p {log_dir(cfg)}")
    started = time.perf_counter()
    with reaped_when_stopped(host, out), idlewatch.watching(cfg, host, pgid_path(out)):
        proc = host.run(wrap(cfg, command, out, label), capture=False, timeout=timeout_s)
    if proc.returncode == RC_TIMEOUT:
        res = read_result(host, out, tail_n, started)
        # A log that never got its RC_SENTINEL line means the command was still running when
        # ssh was cut — the work may well still be running over there. Say which.
        pg = host.out(f"cat {pgid_path(out)} 2>/dev/null")
        left = alive_in_pgid(host, pg)
        res.tail += timeout_line(host, out, pg, left)
        res.rc = RC_TIMEOUT
        return res
    res = read_result(host, out, tail_n, started)
    if proc.returncode == SSH_LOST and res.rc == RC_UNREADABLE:
        return _watch_after_drop(host, out, tail_n, started, timeout_s)
    return cleared(host, out, res)


#: Seconds between `watch`'s polls of the far log.
POLL_S = 3.0


def watch(host: Host, out: str, timeout_s: float, tail_n: int, started: float,
          poll_s: "float | None" = None, idle=None, clear: bool = True) -> Result:
    """Two questions, asked in this order every poll:
    1. has the rc line landed? -> finished and reported.
    2. is anyone left in the command's process group? none, and still no rc line ->
       it died without reporting (RC_VANISHED), not "still running" (RC_TIMEOUT).
    The pgid sidecar is written by the wrapper itself; until it exists only question 1
    is asked. `tee` is inside the group, so when the group is empty the log is final:
    re-ask question 1 once before calling it vanished. `clear`: a run seen finishing here
    takes down what it left (`cleared`); False for a log that had finished before."""
    marker = f"grep -q '{rc_marker_grep()}' {out} 2>/dev/null"
    poll_s = POLL_S if poll_s is None else poll_s
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if idle is not None:
            idle.tick()
        if host.ok(marker):
            res = read_result(host, out, tail_n, started)
            return cleared(host, out, res) if clear else res
        pg = host.out(f"cat {pgid_path(out)} 2>/dev/null")
        if pg and alive_in_pgid(host, pg) == 0:
            if host.ok(marker):
                return read_result(host, out, tail_n, started)
            res = read_result(host, out, tail_n, started)
            res.tail += f"\n[rops] pgid {pg} is empty and no rc line was written — died without reporting\n"
            res.rc = RC_VANISHED
            return res
        time.sleep(poll_s)

    res = read_result(host, out, tail_n, started)
    pg = host.out(f"cat {pgid_path(out)} 2>/dev/null")
    res.tail += timeout_line(host, out, pg, alive_in_pgid(host, pg))
    res.rc = RC_TIMEOUT
    return res


def _watch_after_drop(host: Host, out: str, tail_n: int, started: float, timeout_s: int) -> Result:
    """The session dropped before the rc line: watch the log for what is left of
    `timeout_s`, as a detached run is waited for (`watch`)."""
    left = max(timeout_s - (time.perf_counter() - started), 0.0)
    print(f"[rops] the ssh session dropped (rc {SSH_LOST}) before the run wrote its rc; it goes "
          f"on over there -- watching {host.name}:{out} for up to {int(left)}s", file=sys.stderr)
    res = watch(host, out, left, tail_n, started)
    if res.rc == RC_TIMEOUT and "fetch --wait" not in res.tail:
        res.tail += f"[rops] read its rc later: hs-rops fetch --wait {out}\n"
    return res


#: What a supervisor sends a client it stops: SIGTERM, then (measured, ~1.4 s later)
#: SIGKILL; SIGHUP when its terminal goes; SIGINT for Ctrl-C.
_STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


#: the far runs this client holds now, each `(host, out)`: a fan-out holds one per worker
_HELD: "dict[int, tuple[Host, str]]" = {}
_HELD_LOCK = threading.Lock()
_KEYS = itertools.count()
_HANDLING: "list[bool]" = []


@contextlib.contextmanager
def reaps_on_stop():
    """While held, a stop signal reaps every far run the client holds (`_HELD`), then the
    client exits as the signal asks. Signals land on the main thread only, so this
    installs there -- a fan-out holds it around its workers -- and is a no-op anywhere
    else or inside another one. A signal the client was handed ignored (`nohup`) stays
    ignored: the caller said a closed terminal must not stop the run."""
    if threading.current_thread() is not threading.main_thread() or _HANDLING:
        yield
        return
    reaped: "list[int]" = []

    def _stop(signum, _frame):
        if not reaped:
            reaped.append(signum)
            with _HELD_LOCK:
                held = list(_HELD.values())
            for host, out in held:
                host.spawn(f"bash -c {sq(reap_script(out))} >> {out} 2>&1")
                print(f"[rops] stopped by signal {signum}: taking down the far run whose group "
                      f"{host.name}:{pgid_path(out)} names (its seats free with it); "
                      f"the reaper writes to {out}", file=sys.stderr)
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(128 + signum)

    saved = {s: signal.signal(s, _stop) for s in _STOP_SIGNALS
             if signal.getsignal(s) is not signal.SIG_IGN}
    _HANDLING.append(True)
    try:
        yield
    finally:
        _HANDLING.pop()
        for s, h in saved.items():
            signal.signal(s, h)


@contextlib.contextmanager
def reaped_when_stopped(host: Host, out: str):
    """While the far run is the client's, a client told to stop takes it down too.

    `ssh` runs in a session of its own (`process_group.run`), so a signal to the
    client's group never reaches it, and a far run without a terminal outlives a dropped
    connection anyway: measured, a stopped client left the far group running with its
    seats held. On the first stop signal the client starts the reaper (`reap_script`,
    its output appended to the run's log) in a session of its own -- the SIGKILL that
    follows cannot reach it -- then exits as the signal asks (`reaps_on_stop`). A run
    that overruns `--timeout` is not stopped: it goes on detached, as `timeout_line` says."""
    with _HELD_LOCK:
        key = next(_KEYS)
        _HELD[key] = (host, out)
    try:
        with reaps_on_stop():
            yield
    finally:
        with _HELD_LOCK:
            _HELD.pop(key, None)


def reap_script(out: str) -> str:
    """The far half of a stopped client: `kill` the group the wrapper stamped in `out`'s
    sidecar, with `kill <PGID>`'s own refusals (never this script's group or an
    ancestor's). No sidecar yet, or one that names no single group (`0`, `1`, empty):
    nothing is signalled -- never a group guessed at."""
    return (_SELF_PGIDS
            + f"TARGETS=$(cat {pgid_path(out)} 2>/dev/null | tr -cd 0-9)\n"
            + 'case "$TARGETS" in ""|0|1) echo "[rops] client stopped: nothing to reap, '
              'no group stamped"; exit 1;; esac\n'
            + 'echo "[rops] client stopped: taking down its run"\n'
            + _KILL_GROUPS)


#: Seconds a finished run's group gets to empty on its own (tee draining, the wrapper
#: shell exiting) before what is left counts as left behind.
CLEAR_GRACE_S = 5.0


def cleared(host: Host, out: str, res: Result) -> Result:
    """The rc line landed: nobody in the stamped group should outlive it. A controller the
    kernel OOM-killed reports 137 while its xdist workers live on in the group with PPID 1
    -- measured, 25 of them holding ~24 GB until a group kill by hand. Give the group
    `CLEAR_GRACE_S` to empty, then take down the rest the way `kill <PGID>` does."""
    pg = host.out(f"cat {pgid_path(out)} 2>/dev/null").strip()
    deadline = time.time() + CLEAR_GRACE_S
    left = alive_in_pgid(host, pg)
    while left > 0 and time.time() < deadline:
        time.sleep(0.5)
        left = alive_in_pgid(host, pg)
    if left <= 0:
        return res
    r = host.run(f"bash -c {sq(_SELF_PGIDS + f'TARGETS={pg}' + chr(10) + _KILL_GROUPS)}", timeout=60)
    remaining = (r.stdout or "").rpartition("remaining=")[2].split()[:1] or ["?"]
    res.tail += (f"\n[rops] {left} still in pgid {pg} after the run reported rc={res.rc} -- "
                 f"taken down (remaining={remaining[0]})\n")
    return res


def timeout_line(host: Host, out: str, pg: str, left: int) -> str:
    """The deadline passed before the rc line: how many are still running and, when
    some are, that the run goes on detached and how to wait for its own rc."""
    line = f"\n[rops] timeout: pgid={pg or '?'} still-running={left}\n"
    if left > 0:
        line += (f"[rops] detached: it goes on over there and writes its rc to {host.name}:{out}"
                 f" — wait for it: hs-rops fetch --wait {out}\n")
    return line


#: The PGIDs of the shell running a kill script and of every ancestor (login shell, sshd):
#: a pattern is in this shell's own argv, so `pgrep -f` always finds it — measured, the
#: kill took down its own group (ssh rc 255) and left the target running. Field 3 of
#: `/proc/<pid>/stat` after `(comm)` is the pgrp, field 2 the ppid.
_SELF_PGIDS = r"""SELF=" "
p=$$
while [ -n "$p" ] && [ "$p" -gt 1 ] 2>/dev/null; do
  set -- $(sed 's/.*) //' /proc/$p/stat 2>/dev/null)
  [ -n "$3" ] || break
  SELF="$SELF$3 "
  p=$2
done
pgid_of() { set -- $(sed 's/.*) //' /proc/$1/stat 2>/dev/null); echo "$3"; }
"""

#: TERM every group in $TARGETS, give them 5 s, KILL what is left, then count with
#: `pgrep -g`. A group that is this script's own (or an ancestor's) refuses outright.
_KILL_GROUPS = r"""LIVE=
for PG in $TARGETS; do
  case "$SELF" in *" $PG "*) echo "!! refusing: pgid $PG is this kill's own group"; exit 3;; esac
  if [ "$(pgrep -g "$PG" | wc -l)" -eq 0 ]; then echo "no process in pgid $PG"; else LIVE="$LIVE $PG"; fi
done
[ -n "$LIVE" ] || exit 1
left() { n=0; for g in $LIVE; do n=$((n + $(pgrep -g "$g" | wc -l))); done; echo "$n"; }
for PG in $LIVE; do echo "pgid=$PG"; kill -TERM -- -"$PG" 2>/dev/null; done
i=0; while [ $i -lt 50 ] && [ "$(left)" -gt 0 ]; do sleep 0.1; i=$((i+1)); done
if [ "$(left)" -gt 0 ]; then
  for PG in $LIVE; do kill -KILL -- -"$PG" 2>/dev/null; done; sleep 1; echo "escalated to KILL"
fi
LEFT=$(left)
echo "remaining=$LEFT"
[ "$LEFT" -eq 0 ]
"""


def kill_script(target: str) -> str:
    """The remote bash script for `kill <target>`: all digits is a PGID; anything else
    is a `pgrep -f` pattern, resolved to the PGID of EVERY match that is not this script's
    own group or an ancestor's — a backgrounded job leaves its wrapper shell and the job
    itself carrying the same text in two groups (measured), and killing only the first
    left the job running behind `remaining=0`. PGID 0 and 1 refuse: `kill -- -1` signals
    every process the user owns. Nothing signalled exits 1, as `kill`/`pkill` do: a
    wrong number (`$!` of a wrapper shell, not the group) must not read as done."""
    if target.isdigit():
        if int(target) <= 1:
            return f"echo '!! refusing: pgid {int(target)} would signal far more than one group'; exit 3"
        return _SELF_PGIDS + f"TARGETS={int(target)}\n" + _KILL_GROUPS
    find = (f"TARGETS=\nfor pid in $(pgrep -f -- {sq(target)}); do\n"
            '  g=$(pgid_of "$pid"); [ -n "$g" ] || continue\n'
            '  case "$SELF" in *" $g "*) continue;; esac\n'
            '  case " $TARGETS " in *" $g "*) ;; *) TARGETS="$TARGETS $g";; esac\n'
            "done\n"
            'if [ -z "$TARGETS" ]; then echo "no match"; exit 1; fi\n')
    return _SELF_PGIDS + find + _KILL_GROUPS


def kill_tree(host: Host, target: str) -> tuple[int, str]:
    """Behavior 5 — kill whole process groups: `target` all digits is that PGID,
    anything else names the groups of every process `pgrep -f` matches.

    Never `pkill -f <pattern>`: the pattern appears in the far side's own command line,
    so it matches the very session issuing it and kills the connection (exit 255).
    Resolve to PGIDs first, excluding this script's own ancestry, then signal them.
    """
    r = host.run(f"bash -c {sq(kill_script(target))}", timeout=60)
    return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
