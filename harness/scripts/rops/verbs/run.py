"""run — any command, on the remote, with its real exit code."""
from __future__ import annotations

import argparse
import posixpath
import re
import shlex
import sys

from hs_family import UsageError
from rops.ropslib import envcheck, hosts, quiet, tree
from rops.ropslib.exec import (LOCK_WAIT_S, RUN_MARGIN_S, DefaultTimeout, add_lock_wait_arg,
                               dir_scope, hand_over, report, run_remote, with_wait)
from rops.ropslib.transport import sq

#: `contract.parse`: the command is taken only after `--`.
after_dashdash = "command"


def add_args(p: argparse.ArgumentParser) -> None:
    add_timeout_arg(p, 1800)
    p.add_argument("--tail", type=int, default=None)
    p.add_argument("--label", default="run")
    add_tree_args(p)
    add_lane_arg(p)
    add_sync_arg(p)
    add_lock_arg(p)
    p.add_argument("--fetch", action="append", default=[], metavar="PATH",
                   help="after the command ends rc 0, pull this repo-relative path (a file or "
                        "a dir) back from the run's dir to the same path here, overwriting it "
                        "(repeatable); a red run fetches nothing and prints the fetch "
                        "commands, and rc 75 (the queue gave up) prints none")
    p.add_argument("command", nargs=argparse.REMAINDER)


def add_timeout_arg(p: argparse.ArgumentParser, default: int) -> None:
    """`--timeout`: `run` and every `ROPS_CMD_*` alias."""
    p.add_argument("--timeout", type=int, default=DefaultTimeout(default), metavar="S",
                   help=f"seconds this call waits for the remote command, a lock wait "
                        f"included (default {default}); past it the command goes on "
                        f"detached and its rc comes from `fetch --wait <log>`. The queue "
                        f"waits for seats {LOCK_WAIT_S}s, or a typed longer timeout, never past "
                        f"it less a quarter of it, at most {RUN_MARGIN_S}s (rc 75 still reaches this call), unless "
                        f"--lock-wait or ROPS_LOCK_WAIT names that wait")


def add_lock_arg(p: argparse.ArgumentParser) -> None:
    """`--lock NAME`, `--cores N`, `--skip-queue WHY`, `--lock-wait S`: `run` and every
    `ROPS_CMD_*` alias."""
    p.add_argument("--lock", action="append", default=[], metavar="NAME",
                   help="queue on this machine-wide lock for the command's whole life, "
                        "behind any run holding the same name (repeatable; adds to "
                        "ROPS_LOCK) — for what no lane dir or ROPS_LOCK_ENV names; to hold "
                        "it for one step only, write `rops_lock NAME -- STEP` in the command")
    p.add_argument("--cores", default=None, metavar="N|all",
                   help="seats this run takes in the machine's cpu pool (70%% of its cores), "
                        "waiting its turn when they are not free; default ROPS_CORES, "
                        "else the command's -n (all when it names none; 1 for light one-process commands)")
    p.add_argument("--skip-queue", default=None, metavar="WHY",
                   help="run now, outside the cpu queue, with the reason on record "
                        "(`hs-rops lock status` shows it) — a narrow run that will not load "
                        "the machine; lane dir, --lock and env locks still hold")
    add_lock_wait_arg(p)


def _with_seats(args, command: str):
    """`args.cfg` with this call's cpu seats -- `--cores`, else the config's
    `ROPS_CORES`, else the width `command` runs at (`exec.width`: its `-n`, the whole
    pool when it names none, one seat for light one-process commands) -- and its `--skip-queue`
    reason."""
    from rops.ropslib.exec import seated
    cfg = args.cfg
    if getattr(args, "cores", None):
        cfg = cfg.override("ROPS_CORES", str(args.cores).strip(), "--cores")
    cfg = seated(cfg, command)
    skip = getattr(args, "skip_queue", None)
    if skip is not None:
        if not skip.strip():
            raise UsageError("rops: --skip-queue needs a reason (who reads `hs-rops lock "
                             "status` sees why this run did not wait)")
        cfg = cfg.override("ROPS_QUEUE_SKIP", skip.strip(), "--skip-queue")
    from rops.ropslib.exec import cores
    cores(cfg)
    return cfg


def _with_locks(cfg, names: "list[str]"):
    """`cfg` with `--lock` names added to whatever `ROPS_LOCK` already declares."""
    if not names:
        return cfg
    merged = list(dict.fromkeys(cfg.csv("ROPS_LOCK") + [n.strip() for n in names if n.strip()]))
    return cfg.override("ROPS_LOCK", ",".join(merged), "--lock")


def add_tree_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--stale-ok", action="store_true",
                   help="run even when the remote tree is not the local one (the `tree:` line says so)")


def add_sync_arg(p: argparse.ArgumentParser) -> None:
    """`--sync` and `--at`: `run` and every `ROPS_CMD_*` alias (next to `add_lane_arg`)."""
    p.add_argument("--sync", action="store_true",
                   help="bring the remote tree up to the local one first, then run: a lane is "
                        "rebuilt (only when it differs) through the `lane` verb's own steps, a "
                        "plain dir gets the `sync` verb's push")
    p.add_argument("--at", default=None, metavar="REV",
                   help="run in a throwaway remote worktree of exactly this commit (no "
                        "uncommitted or untracked file), with its own sync, removed afterwards "
                        "— also after a failure, a timeout, or an interrupt; with --lane NAME it "
                        "names the lane the run is for (ROPS_LANE, its log dir) and leaves the lane's checkout alone")


def add_lane_arg(p: argparse.ArgumentParser) -> None:
    """`--lane NAME`: `run` and every `ROPS_CMD_*` alias share this (each calls it
    explicitly, next to `add_tree_args`) — NOT folded into `add_tree_args` itself,
    which `ci`'s own parser also uses for `--stale-ok` and already owns a `--lane`
    of its own (a GitLab pipeline capability lane, a different concept the two
    verbs happen to name the same word for)."""
    p.add_argument("--lane", default=None, metavar="NAME",
                   help="build/select ~/rops/NAME for this call, and (re)build it first when "
                        "the tree check finds it missing or mismatched — same code the `lane` "
                        "verb runs, so `--lane` never drifts from it")
    p.add_argument("--rebind", action="store_true",
                   help="with --lane/--sync: rebuild a lane another tree built, from this one")
    p.add_argument("--discard-lane-edits", action="store_true",
                   help="with --lane/--sync: rebuild over paths changed on the lane since its "
                        "last build (ROPS_LANE_EDITS=discard); without it that rebuild refuses")


def _ensure_lane(cfg, host, name: str, *, rebind: bool = False, stale_ok: bool = False,
                 discard_lane_edits: bool = False) -> int:
    """(Re)build `name` through the SAME steps the `lane` verb runs — never a second
    copy of that sequence — but only when it must: the remote directory does not exist
    yet (a name never built), is not a git tree, its fingerprint no longer matches local,
    or its last build did not finish (a step after the tree moved failed, so the tree
    matches and what the later steps make is missing).

    `tree.check` deliberately does NOT refuse when the remote has no git tree at all
    (a plain `sync` destination is a legitimate answer to that); a `--lane` name is
    different — there is nothing there to compare against local, so a missing lane
    always builds, not just a mismatched one. `stale_ok` runs on an existing lane as it
    is: nothing carried, nothing rebuilt.
    """
    from rops.verbs import lane as lane_verb
    remote_dir = cfg.get("ROPS_REMOTE_DIR", "~")
    missing = tree.remote(host, remote_dir) is None
    if missing:
        print(f"tree: {host.name}:{remote_dir}: no lane there yet — building it")
    elif stale_ok:
        return tree.check(cfg, host, stale_ok=True)
    rc = 0 if missing else tree.check(cfg, host, stale_ok=False, rebuilding=True)
    if not missing and not rc and lane_verb.build_cut_short(host, name):
        print(f"lane {name}: its last build did not finish (no build record) — rebuilding it")
        rc = 1
    if not missing and not rc:
        # no rebuild, but a plan file the host added at this HEAD still has to reach it
        return lane_verb.carry_host_plans(cfg, host, remote_dir, locked=False)
    build_rc = lane_verb.build(cfg, host, name, force=True, rebind=rebind,
                               discard_lane_edits=discard_lane_edits, unless_current=True)
    if build_rc:
        return build_rc
    # the rebuild WAS the sync: what still differs is not advice to sync again
    return tree.check(cfg, host, stale_ok=False, synced=True)


_LANE_ROOT = "~/rops/"


def _sync_first(cfg, host, *, rebind: bool = False, discard_lane_edits: bool = False) -> int:
    """`--sync`: make the remote the local tree, through a path that already exists —
    never a third copy. A lane in effect (ROPS_LANE, or a git tree at `~/rops/<name>`)
    goes through `_ensure_lane`, which rebuilds only on a mismatch and ends in the tree
    check; anything else is a plain sync dir and gets the `sync` verb's push. A git tree
    elsewhere is not something either path may overwrite, so it refuses."""
    from rops.verbs import lane as lane_verb
    name = cfg.get("ROPS_LANE")
    remote_dir = cfg.get("ROPS_REMOTE_DIR", "~")
    if not name:
        named = lane_verb.lane_of(host, remote_dir)
        if named is None:
            print(f"!! --sync: could not tell whether {host.name}:{remote_dir} is a lane (the "
                  f"host did not say where it lands) — nothing synced", file=sys.stderr)
            return 3
        if named and tree.remote(host, remote_dir) is not None:
            name = named
    if name and "/" not in name:
        return _ensure_lane(cfg, host, name, rebind=rebind, discard_lane_edits=discard_lane_edits)
    if tree.remote(host, remote_dir) is not None:
        raise UsageError(f"rops: --sync: {host.name}:{remote_dir} is a git tree but not a lane "
                         f"under {_LANE_ROOT} — run `lane`/`sync` yourself, or pass --lane NAME")
    from rops.verbs import sync as sync_verb
    return sync_verb.push(cfg, host)


def _not_run(label: str, step: str, rc: int) -> int:
    """A step before the command failed: say the command did not run. Its rc alone
    (124 from a rebuild cut at its timeout) read as the command's own."""
    print(f"!! {label}: command NOT run — {step} ended rc={rc} (the step that failed, and "
          f"why, is printed above)", file=sys.stderr)
    return rc


def execute(args, command: str, *, label: str = "run") -> int:
    """Shared by `run`, every ROPS_CMD_* alias, and fan-out."""
    if not command.strip():
        raise UsageError("rops: nothing to run")
    fetches = _fetch_plan(args)
    if getattr(args, "lock", None):
        args = argparse.Namespace(**{**vars(args), "cfg": _with_locks(args.cfg, args.lock)})
    args = argparse.Namespace(**{**vars(args), "cfg": _with_seats(args, command)})
    args = argparse.Namespace(**{**vars(args), "cfg": with_wait(args)})
    tmux = getattr(args, "tmux", False)
    at = getattr(args, "at", None)
    if at:
        clash = [f for f, on in (("--sync", getattr(args, "sync", False)), ("--tmux", tmux),
                                 ("--hosts", getattr(args, "hosts", None))) if on]
        if clash:
            raise UsageError(f"rops: --at picks the tree itself; it does not combine with "
                             f"{', '.join(clash)}")
        from rops.ropslib import snapshot
        cfg = args.cfg
        lane_name = getattr(args, "lane", None)
        if lane_name:
            # The lane names the run (ROPS_LANE, its log dir); --at still picks the tree,
            # so the lane's own checkout is neither rebuilt nor read.
            cfg = cfg.with_lane(lane_name, "--lane")
            cfg.get("ROPS_ENV")  # an env declared for another lane refuses before any step
            print(f"lane: {lane_name} (its log dir); its checkout is not touched (--at runs "
                  f"a clean worktree of {at})")
        host = hosts.gate(args, need_dir=False)[0]
        return snapshot.run_at(cfg, host, at, command, timeout_s=args.timeout,
                               tail=getattr(args, "tail", None), label=label)
    if getattr(args, "sync", False) and getattr(args, "stale_ok", False):
        raise UsageError("rops: --sync brings the remote up to this tree and --stale-ok runs "
                         "on it as it is — pick one")
    if getattr(args, "hosts", None):
        from rops.ropslib import fanout
        return fanout.execute(args, command, label=label)
    # A lane brought up to this tree is held from its wait to the command (`dir_scope`).
    with dir_scope():
        return _execute(args, command, label, fetches)


def _execute(args, command: str, label: str, fetches) -> int:
    tmux = getattr(args, "tmux", False)
    cfg = args.cfg
    lane_name = getattr(args, "lane", None)
    if lane_name:
        # Set for THIS call only (config.py::_apply_lane resolves the same way from
        # any other layer) — never mutates what `args.cfg` resolved for anyone else.
        cfg = cfg.with_lane(lane_name, "--lane")
    # An env declared for another lane refuses here, before the lane is built or synced.
    cfg.get("ROPS_ENV")
    if lane_name:
        host = hosts.gate(args, need_dir=False)[0]
        rc = _ensure_lane(cfg, host, lane_name, rebind=getattr(args, "rebind", False),
                          stale_ok=getattr(args, "stale_ok", False),
                          discard_lane_edits=getattr(args, "discard_lane_edits", False))
        if rc:
            return _not_run(label, "bringing lane %s up to this tree" % lane_name, rc)
    elif getattr(args, "sync", False):
        host = hosts.gate(args, need_dir=False)[0]  # a lane not built yet is --sync's job
        rc = _sync_first(cfg, host, rebind=getattr(args, "rebind", False),
                         discard_lane_edits=getattr(args, "discard_lane_edits", False))
        if rc:
            return _not_run(label, "the --sync before it", rc)
    else:
        host = hosts.gate(args)[0]
        # BEFORE the command: a refused `lane` and a successful one leave the next verb's
        # output byte-identical (`All checks passed` on the previous tree — dev5, 260906).
        # The line names the tree the figures belong to; a mismatch refuses unless asked.
        rc = tree.check(cfg, host, stale_ok=getattr(args, "stale_ok", False))
        if rc:
            return rc
    # After the lane is built (a rebuild runs ROPS_LANE_SETUP, which may create what the
    # check looks for), before the command and its queue (envcheck's docstring).
    envcheck.refuse_unless_ready(cfg, host)
    hand_over()
    if tmux:
        from rops.ropslib import tmux as tmux_mod
        res = tmux_mod.run_remote(cfg, host, command,
                                  timeout_s=args.timeout,
                                  tail=getattr(args, "tail", None), label=label)
    else:
        res = run_remote(cfg, host, command, timeout_s=args.timeout,
                         tail=getattr(args, "tail", None), label=label)
    rc = report(res)
    # After the command, because the figure that matters is what it LEFT BEHIND, and the
    # cost lands on the next run rather than this one. Advisory only — the rc is the
    # command's. See quiet.scratch_note for the measurement.
    where = cfg.get("ROPS_SCRATCH_PATH", "/dev/shm")
    note = quiet.scratch_note(quiet.used_pct(host, where),
                              quiet.free_kb(host, where), where,
                              quiet.warn_pct(cfg))
    if note:
        print(note)
    note = basetemp_note(cfg, host, res)
    if note:
        print(note)
    note = no_room_note(cfg, host, res)
    if note:
        print(note)
    rc = no_summary_rc(cfg, host, command, res, rc)
    note = green_summary_note(cfg, host, command, res, rc)
    if note:
        print(note)
    rc = red_summary_rc(cfg, host, command, res, rc)
    return fetch_back(cfg, host, fetches, rc)


def _fetch_plan(args) -> "list[tuple[str, object]]":
    """`--fetch` paths as `(repo-relative path, local dest)`, checked before anything
    runs: one with no place here refuses (fetch's own rule), and so does a combination
    that has no one run dir to fetch from once the command ends -- `--hosts` (one per
    host) and `--at` (its worktree is removed as the run ends). `--tmux` is honoured: its
    run is watched until the rc lands, and one cut at its timeout is red."""
    paths = getattr(args, "fetch", None) or []
    if not paths:
        return []
    clash = [f for f, on in (("--hosts", getattr(args, "hosts", None)),
                             ("--at", getattr(args, "at", None))) if on]
    if clash:
        raise UsageError(f"rops: --fetch pulls from the one dir the command ran in; "
                         f"{', '.join(clash)} leaves none to pull from once it ends")
    from rops.verbs.fetch import repo_dest
    return [repo_dest(args.cfg, p) for p in paths]


def fetch_back(cfg, host, fetches, rc: int) -> int:
    """`run --fetch`: each path from the run's dir to the same path here, after the
    command, only when it ended rc 0 -- what a red run left there may be half-written,
    and fetching it would overwrite a good copy here; the commands to fetch it anyway
    are printed, naming the host and lane it ran on. rc 75 is the queue giving up: before
    the command started, or at a `rops_lock` step once the steps before it ran -- fetched
    nothing, no commands printed. A fetch that fails
    turns a green rc red and says the command's own rc was 0; the rest are still fetched."""
    if not fetches:
        return rc
    from rops.ropslib.exec import RC_LOCK_BUSY
    from rops.ropslib.tree import fetch_commands, fetch_lane
    if rc == RC_LOCK_BUSY:
        print(f"!! --fetch: not fetched — rc={rc}, the queue gave up: before the command "
              f"started, or at a `rops_lock` step once the steps before it had run")
        return rc
    if rc:
        print(f"!! --fetch: not fetched — the command ended rc={rc}; to fetch what it left "
              f"anyway:")
        for line in fetch_commands(fetch_lane(cfg), [rel for rel, _ in fetches],
                                   host=getattr(host, "name", None)):
            print(f"   {line}")
        return rc
    from rops.verbs.fetch import copy
    remote_dir = cfg.get("ROPS_REMOTE_DIR", "~")
    failed = [rel for rel, dest in fetches
              if copy(host, f"{remote_dir}/{rel}", dest, yes=True, into_parent=True)]
    if not failed:
        return rc
    print(f"!! --fetch: {len(failed)} of {len(fetches)} path(s) not fetched "
          f"({', '.join(failed)}; why is printed above) — the command ended rc=0")
    return 1


_SUMMARY_CHECK = {"on": True, "1": True, "true": True, "yes": True, "": True,
                  "off": False, "0": False, "false": False, "no": False}


def _summary_check_on(cfg) -> bool:
    raw = (cfg.get("ROPS_SUMMARY_CHECK") or "").strip().lower()
    if raw not in _SUMMARY_CHECK:
        raise UsageError(f"rops: ROPS_SUMMARY_CHECK={raw!r}: on or off")
    return _SUMMARY_CHECK[raw]


def no_summary_rc(cfg, host, command: str, res, rc: int) -> int:
    """A pytest printing into the log owes the log its summary line; none, and there is
    no suite result to read, while rc 0 read as green (measured: two runs of 421 lines
    of app start-up output, no `collected`/`passed`, one `exit_code=0`). Red, and said,
    whatever rc. `ROPS_SUMMARY_CHECK=off` turns it off; a run cut at its timeout (124)
    has said why already. Only `summary_owed`'s one shape is read."""
    from rops.ropslib.exec import SUMMARY_RE, summary_owed
    if rc == 124 or not _summary_check_on(cfg) or not summary_owed(command):
        return rc
    hits = (host.out(f"grep -c -E -- {sq(SUMMARY_RE)} {res.log} 2>/dev/null") or "").strip()
    if hits.isdigit() and int(hits):
        return rc
    print(f"!! no pytest summary in the log ({res.host}:{res.log}): no `N passed`/`failed`/"
          f"`error` line, so no suite result to read{' — rc 0 reported as 1' if not rc else ''}. "
          f"Read the log. A pytest quiet twice (`-q` here and in addopts/PYTEST_ADDOPTS) prints "
          f"none: ROPS_SUMMARY_CHECK=off for such a run.")
    return rc or 1


#: a summary line naming a failure: `1 failed`, `3 errors` (pytest prints no `0 failed`)
_RED_SUMMARY_RE = re.compile(r"(?<![0-9])[1-9][0-9]* (failed|errors?)\b")
#: a summary line naming a test that ran: one passed, failed, errored, xfailed or xpassed
_RAN_A_TEST_RE = re.compile(r"(?<![0-9])[1-9][0-9]* (passed|failed|errors?|xfailed|xpassed)\b")
#: a closing line that ran no test: `no tests ran`, or only skipped/deselected counts. Read
#: only on a line `_COLLECT_ONLY_RE` does not match.
_RAN_NONE_RE = re.compile(r"\bno tests ran\b|(?<![0-9])[0-9]+ (skipped|deselected)\b")
#: `--collect-only`'s closing line (`N tests collected`, `x/y tests collected (z
#: deselected)`): it runs none on purpose, so it is neither red nor a run that ran none
_COLLECT_ONLY_RE = re.compile(r"(?<![0-9])[0-9]+(?:/[0-9]+)? tests? collected\b")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
#: programs that only print what is already on disk: a red line they print is quoted text.
#: Not here, on purpose: an interpreter (`python3`, `node`), `xargs`, `find -exec`, a
#: script -- each can run anything, the suite included, so a command reaching one is read.
#: `awk` and `sed` are readers only when `_awk_only_prints`/`_sed_only_prints` say so.
_READERS = frozenset({"cat", "zcat", "tail", "head", "grep", "egrep", "fgrep", "rg",
                      "less", "more", "wc", "sort", "uniq", "cut", "tr", "jq", "ls",
                      "cd", "echo", "printf", "true", "test", "["})
_AWK = frozenset({"awk", "gawk", "mawk", "nawk"})
#: what lets an awk program run a command, read on the program AS WRITTEN (a literal the
#: blanker misreads can hide nothing from it; a `system` inside a string is a false red,
#: the safe side): `system`, `getline`, a directive (`@include`, `@load`, `@namespace`) and
#: gawk's indirect call (`@f(`). The output redirections are `_awk_redirects`'.
_AWK_RUNS_RE = re.compile(r"\bsystem\b|\bgetline\b|@(?:include|load|namespace)\b|@[A-Za-z_]\w*\s*\(")
_AWK_PRINT_RE = re.compile(r"\b(?:print|printf)\b")
#: shells whose `-c STRING` is itself a command line, read the same way
_SHELLS = frozenset({"bash", "sh", "dash", "zsh", "ksh"})
#: `$(...)` and backticks inside a word: what they run is part of the command. `$((`
#: opens arithmetic, not a command: it is skipped here, and a `$(...)` inside it still
#: matches on its own.
_SUBST_RE = re.compile(r"\$\((?!\()((?:[^()]|\((?:[^()]|\([^()]*\))*\))*)\)|`([^`]*)`")
#: `$((...))` with up to two levels of parentheses inside: replaced by a word before the
#: command is split, so its `*`/`(`/`)` are never read as shell syntax
_ARITH_RE = re.compile(r"\$\(\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)\)")


def _awk_code(program: str) -> str:
    """`program` with its string and regex literals and `#` comments blanked: what is left
    is code. A `/` opens a regex where an operand may start (after nothing, an operator, an
    open bracket, a separator, or `print`/`printf`/`return`); after an operand it divides."""
    out: "list[str]" = []
    i, n, prev = 0, len(program), ""
    while i < n:
        c = program[i]
        if c == "#":
            while i < n and program[i] != "\n":
                i += 1
            continue
        if c == "/" and prev.isalpha():
            word = re.search(r"[A-Za-z_]\w*$", "".join(out).rstrip())
            opens = word is not None and word.group(0) in ("print", "printf", "return", "in")
        else:
            opens = c == "/" and (prev == "" or prev in "(,!~&|{};\n=?:<>+-*%^[")
        if c == '"' or opens:
            j = i + 1
            while j < n and program[j] != c:
                j += 2 if program[j] == "\\" else 1
            out.append(" ")
            i, prev = j + 1, "x"
            continue
        out.append(c)
        if not c.isspace():
            prev = c
        elif c == "\n":
            prev = c
        i += 1
    return "".join(out)


def _awk_only_prints(args: "list[str]") -> bool:
    """`awk ARGS` runs no command and writes no file: every program it is given inline
    (the first operand, or each `-e`/`--source`) has none of `_AWK_RUNS_RE` once its
    literals are blanked. A program from a file (`-f`), an extension (`-l`/`--load`), an
    `-E`/`-i`/`-o`, or an option it does not know, is not proved."""
    programs, i = [], 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        a = args[i]
        if a == "--":
            i += 1
            break
        name, eq, val = a.partition("=")
        if a.startswith("--"):
            if name in ("--source",):
                if not eq and i + 1 >= len(args):
                    return False
                programs.append(val if eq else args[i + 1])
                i += 1 if eq else 2
                continue
            if name in ("--assign", "--field-separator"):
                i += 1 if eq else 2
                continue
            if name in ("--posix", "--traditional", "--re-interval", "--characters-as-bytes",
                        "--sandbox", "--lint", "--non-decimal-data", "--use-lc-numeric"):
                i += 1
                continue
            return False
        flag, rest = a[1:2], a[2:]
        if flag == "e":
            if not rest and i + 1 >= len(args):
                return False
            programs.append(rest or args[i + 1])
            i += 1 if rest else 2
            continue
        if flag in ("F", "v"):
            i += 1 if rest else 2
            continue
        if flag in ("b", "c", "P", "r", "S", "s", "N", "n", "t") and not rest:
            i += 1
            continue
        return False
    if not programs:
        if i >= len(args):
            return False
        programs.append(args[i])
    return all(not _AWK_RUNS_RE.search(x) and not _awk_redirects(_awk_code(x)) for x in programs)


def _awk_redirects(code: str) -> bool:
    """A `print`/`printf` in `code` (literals blanked) whose statement holds a `>`, `>>`,
    `|` or `|&` outside its parentheses: output to a file or a command. One inside them is a
    comparison (`print ($1 > 0)`)."""
    for m in _AWK_PRINT_RE.finditer(code):
        depth = 0
        for c in code[m.end():]:
            if c in ";{}\n":
                break
            if c in "([":
                depth += 1
            elif c in ")]":
                depth -= 1
            elif c in ">|" and depth <= 0:
                return True
    return False


def _sed_scripts(args: "list[str]") -> "list[str] | None":
    """The scripts `sed ARGS` runs, or None when one is read from a file (`-f`), it edits
    in place (`-i`), or an option is one it does not know. `-l N`/`--line-length` take
    the next word, which is no script."""
    scripts, i, named = [], 0, False
    while i < len(args):
        a = args[i]
        if a == "--":
            i += 1
            break
        if not a.startswith("-") or a == "-":
            break
        if a.startswith("--"):
            if a.startswith(("--file", "--in-place")):
                return None
            if a.startswith("--line-length"):
                i += 1 if "=" in a else 2
                continue
            if a.split("=", 1)[0] in ("--quiet", "--silent", "--regexp-extended", "--separate",
                                      "--unbuffered", "--null-data", "--posix", "--debug",
                                      "--sandbox"):
                i += 1
                continue
            if not a.startswith("--expression"):
                return None  # an option it does not know: not proved
            if "=" in a:
                scripts.append(a.split("=", 1)[1])
            elif i + 1 < len(args):
                scripts.append(args[i + 1])
                i += 1
            named = True
            i += 1
            continue
        for k, f in enumerate(a[1:], 2):
            if f in "nrEsuz":
                continue
            if f not in "el":  # -f, -i, or one it does not know: not proved
                return None
            rest = a[k:]
            if not rest:
                if i + 1 >= len(args):
                    return None
                rest = args[i + 1]
                i += 1
            if f == "e":
                scripts.append(rest)
                named = True
            break
        i += 1
    if not named:
        if i >= len(args):
            return None
        scripts.append(args[i])
    return scripts


def _sed_only_prints(args: "list[str]") -> bool:
    """`sed ARGS` runs no command and writes no file: every script, parsed, has no `e`
    command, no `s///` with an `e` or `w` flag, and no `w`/`W` command. A script it
    cannot read (a file, in-place, a `y`/`s` it cannot close) is not proved."""
    scripts = _sed_scripts(args)
    return scripts is not None and all(_sed_script_only_prints(x) for x in scripts)


def _sed_script_only_prints(script: str) -> bool:
    i, n = 0, len(script)

    def skip_addr(j: int) -> "int | None":
        while j < n:
            c = script[j]
            if c.isdigit() or c in "$,~+! \t":
                j += 1
            elif c == "/" or (c == "\\" and j + 1 < n):
                d = script[j] if c == "/" else script[j + 1]
                j += 1 if c == "/" else 2
                while j < n and script[j] != d:
                    j += 2 if script[j] == "\\" else 1
                if j >= n:
                    return None
                j += 1
                while j < n and script[j] in "IM":
                    j += 1
            else:
                break
        return j

    while i < n:
        while i < n and script[i] in " \t\n;{}":
            i += 1
        if i >= n:
            break
        if script[i] == "#":
            while i < n and script[i] != "\n":
                i += 1
            continue
        j = skip_addr(i)
        if j is None:
            return False
        i = j
        if i >= n:
            break
        c = script[i]
        if c in "{}":
            continue
        if c in "ewW":
            return False
        if c in "rR":  # reads a file: the rest of the line is its name
            while i < n and script[i] != "\n":
                i += 1
            continue
        if c in "sy":
            if i + 1 >= n:
                return False
            d = script[i + 1]
            if d in "\\\n":
                return False
            j, parts = i + 2, 0
            while j < n and parts < 2:
                if script[j] == "\\":
                    j += 2
                    continue
                if script[j] == d:
                    parts += 1
                j += 1
            if parts < 2:
                return False
            k = j
            while k < n and script[k] not in ";\n}":
                k += 1
            flags = script[j:k]
            if c == "s" and ("e" in flags or "w" in flags or "W" in flags):
                return False
            i = k
            continue
        if c in "aic":  # text to the end of the line
            while i < n and script[i] != "\n":
                i += 2 if script[i] == "\\" else 1
            continue
        if c in "bTt:":
            while i < n and script[i] not in ";\n":
                i += 1
            continue
        i += 1
    return True


def _only_reads(command: str, depth: int = 0) -> bool:
    """Every program `command` reaches prints files back (`cat`, `grep`, `tail`, ...) and
    runs nothing: each simple command, each `$(...)`/backtick inside a word, and each
    `bash -c STRING` read the same way, recursively. A command it cannot parse, or nested
    past a few levels, runs something."""
    from rops.ropslib.exec import _program, _segments
    if depth > 4:
        return False
    for inner in _SUBST_RE.finditer(command):
        if not _only_reads(inner.group(1) if inner.group(1) is not None else inner.group(2),
                           depth + 1):
            return False
    try:
        segs = _segments(_ARITH_RE.sub("0", _SUBST_RE.sub("x", command)))
    except ValueError:
        return False
    if not segs:
        return False
    for seg in segs:
        w = _program(seg) or [""]
        prog = posixpath.basename(w[0])
        if prog in _SHELLS:
            flags = [t for t in w[1:] if t.startswith("-") and not t.startswith("--")]
            body = next((w[i + 1] for i, t in enumerate(w[1:], 1)
                         if t in flags and "c" in t and i + 1 < len(w)), None)
            if body is None or not _only_reads(body, depth + 1):
                return False
        elif prog in _AWK:
            if not _awk_only_prints(w[1:]):
                return False
        elif prog == "sed":
            if not _sed_only_prints(w[1:]):
                return False
        elif prog not in _READERS:
            return False
    return True


def red_summary_rc(cfg, host, command: str, res, rc: int) -> int:
    """rc 0 under a log whose LAST pytest summary line names a failure is reported as 1,
    and said. The rc is the command's last statement's: `pytest | tail; echo
    "rc=${PIPESTATUS[0]}"` exits 0 with pytest red (measured: `exit_code 0` beside
    `rc=1` in the log), and `pytest || true` exits 0 on purpose.

    Read: the last line of the full log matching `SUMMARY_RE` (so ` in 1.2s` closes
    it; app text naming `3 passed checks` does not count), and in it a nonzero
    `failed`/`error(s)`. Not read: any earlier summary (a rerun that went green after a
    red pass stays green), a log with no summary (`no_summary_rc`'s question, for its
    one shape), an rc already nonzero or cut at its timeout, and a command made only
    of programs that print files back (`cat old.log`, `grep FAILED x | tail`, also
    inside `$(...)` or `bash -c '...'`): what they print is quoted, not this run's
    result (`awk`/`sed` only when their script can run nothing). A closing line that
    ran no test (`no tests ran`, only deselected or skipped counts) is red too: a suite
    that ran nothing is no green. `--collect-only`'s line (`N tests collected`, `x/y
    tests collected (z deselected)`) is not red: it runs none on purpose -- unless it names
    an error (`2 tests collected, 1 error`), a module that failed to import. Unlike `summary_owed`, no command
    shape is required: that restriction keeps a check that cannot tell from turning
    green red, and a red closing line is positive evidence, whatever the shape. A run
    red on purpose (`pytest ... || true` over known failures): ROPS_SUMMARY_CHECK=off."""
    from rops.ropslib.exec import SUMMARY_RE
    if rc or not _summary_check_on(cfg) or _only_reads(command):
        return rc
    last = _ANSI_RE.sub("", host.out(f"grep -a -E -- {sq(SUMMARY_RE)} {res.log} 2>/dev/null "
                                     f"| tail -n 1") or "").strip()
    if _COLLECT_ONLY_RE.search(last) and not _RED_SUMMARY_RE.search(last):
        return rc
    if _RAN_NONE_RE.search(last) and not _RAN_A_TEST_RE.search(last):
        print(f"!! the log's last pytest summary ran no test ({last.strip('= ')}) — every "
              f"test deselected, skipped, or none collected; rc 0 reported as 1 "
              f"({res.host}:{res.log}). A suite that ran nothing proves nothing: check the "
              f"`-k`/`-m`/path, or ROPS_SUMMARY_CHECK=off for a run meant to run none.")
        return 1
    if not _RED_SUMMARY_RE.search(last):
        return rc
    print(f"!! the log's last pytest summary is red ({last.strip('= ')}) while the "
          f"command's last statement exited 0 — rc 0 reported as 1 ({res.host}:{res.log}). "
          f"A statement after the suite (`; echo`, `|| true`) sets the rc; end on the "
          f"suite's own, or ROPS_SUMMARY_CHECK=off for a run red on purpose.")
    return 1



def green_summary_note(cfg, host, command: str, res, rc: int) -> "str | None":
    """A nonzero rc under a log whose LAST pytest summary is green: the rc is kept (by
    shell semantics it is the last statement's, and a closing `; grep -q ...` that
    matched nothing answers for itself), but the green line is named so the rc is not
    read as the suite's. Not read: rc 0 or cut at its timeout, the summary check off, a
    command that only prints files back, a log with no summary, and a closing line that
    is red, ran no test, or only collected. Advisory: it never changes the rc."""
    from rops.ropslib.exec import SUMMARY_RE
    if not rc or rc == 124 or not _summary_check_on(cfg) or _only_reads(command):
        return None
    last = _ANSI_RE.sub("", host.out(f"grep -a -E -- {sq(SUMMARY_RE)} {res.log} 2>/dev/null "
                                     f"| tail -n 1") or "").strip()
    if not _RAN_A_TEST_RE.search(last) or _RED_SUMMARY_RE.search(last):
        return None
    return (f"!! the log's last pytest summary is green ({last.strip('= ')}) while the "
            f"command's last statement exited {rc} — rc {rc} kept ({res.host}:{res.log}). "
            f"A statement after the suite (a closing `; grep` that matched nothing) sets the "
            f"rc; end on the suite's own if the suite is what this run answers for.")

#: pytest's own words when a numbered dir under its basetemp vanished mid-run.
_BASETEMP_LOST = "could not create numbered dir"
#: pytest's own words when `$TMPDIR/pytest-of-<user>` belongs to another user (root).
_BASETEMP_NOT_OURS = "is not owned by the current user"


def basetemp_note(cfg, host, res) -> "str | None":
    """A red run whose log says pytest lost its basetemp: one user's runs share
    `$TMPDIR/pytest-of-<user>/` on a host, and another run can take it away. Advisory
    only, read from the full log, never from the tail alone."""
    if not res.rc or (cfg.get("ROPS_RUN_TMPDIR") or "").strip().lower() == "on":
        return None
    theirs = host.out(f"grep -c -F {_BASETEMP_NOT_OURS!r} {res.log} 2>/dev/null") or "0"
    if theirs.strip().isdigit() and int(theirs) > 0:
        return (f"!! pytest refused its basetemp in this run ('{_BASETEMP_NOT_OURS}'): "
                f"$TMPDIR/pytest-of-<user>/ on {res.host} belongs to another user (often root, "
                f"left by a run under sudo), so every pytest run without a temp dir of its own "
                f"dies at startup. Get past it: ROPS_RUN_TMPDIR=on, or pytest --basetemp=<a dir "
                f"of this run's>; for good, its owner removes that dir.")
    hits = host.out(f"grep -c -F {_BASETEMP_LOST!r} {res.log} 2>/dev/null") or "0"
    if not hits.strip().isdigit() or int(hits) == 0:
        return None
    return (f"!! pytest lost its basetemp in this run ({hits.strip()} x '{_BASETEMP_LOST}'): another "
            f"pytest run by the same user on {res.host} shares $TMPDIR/pytest-of-<user>/. Give each "
            f"run its own: ROPS_RUN_TMPDIR=on, or pass pytest --basetemp=<a dir of this run's>.")


#: the words of a write that found no room, whoever made it
_NO_ROOM = "No space left on device"


def no_room_note(cfg, host, res) -> "str | None":
    """A red run whose log says a write found no room. On a tmpfs that is the inodes as
    often as the bytes (`df -h` read 30% while `df -i` read 100%), and a pytest run keeps
    three basetemps of ~290k inodes each. Advisory only, read from the full log."""
    if not res.rc:
        return None
    hits = host.out(f"grep -c -F {_NO_ROOM!r} {res.log} 2>/dev/null") or "0"
    if not hits.strip().isdigit() or int(hits) == 0:
        return None
    return (f"!! a write found no room in this run ({hits.strip()} x '{_NO_ROOM}') on {res.host}: "
            f"read `df -i` as well as `df -h` (a tmpfs runs out of inodes first), and keep one "
            f"pytest run's dirs to itself: ROPS_RUN_TMPDIR=on, or pytest --basetemp=<a dir of its own>.")


def command_line(argv: "list[str]") -> str:
    """One argument is a shell string, sent as written (pipes, `&&`, a far-side
    `$VAR`). Several are argv, each kept whole: joined bare, `bash -c 'cd X && cmd'`
    reached the far shell as `bash -c cd X && cmd`."""
    argv = list(argv)
    if argv[:1] == ["--"]:
        argv = argv[1:]
    return argv[0] if len(argv) == 1 else shlex.join(argv)


def run(args: argparse.Namespace) -> int:
    return execute(args, command_line(args.command), label=args.label)
