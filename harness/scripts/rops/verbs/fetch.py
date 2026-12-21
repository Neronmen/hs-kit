"""fetch — pull remote paths back. The full log stays remote (behavior 4); this is
how you go get it when the tail is not enough.

Every relative path names a file in the lane's mirror of this tree and lands at the
same path here; `--to DEST` names another place for one path. The `SRC DEST` pair is
read only where it cannot mean two lane paths: one side is absolute or `~`, so it has
no place in this tree.

`--print`/`--grep` read the path in place and print it: reading a log or an artefact
needs no tree check, so neither one checks, syncs or builds anything — `run` would
refuse on a moved HEAD, and `run --stale-ok` says "measure the old tree", which is not
what reading a file means."""
from __future__ import annotations

import argparse
import pathlib
import posixpath
import shlex
import sys

from hs_family import UsageError
from rops.ropslib import hosts
from rops.ropslib.prog import PROG
from rops.ropslib.transport import rsync, sq


def add_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("remote_paths", nargs="+", metavar="REMOTE_PATH",
                   help="absolute, or relative to ROPS_REMOTE_DIR; each relative one lands at "
                        "the same path under this repo, which the lane/remote dir mirrors. "
                        "`SRC DEST` (two, one of them absolute or ~) copies SRC to DEST")
    p.add_argument("--to", default=None, metavar="DEST",
                   help="where the one REMOTE_PATH goes here (an absolute or ~ one needs it)")
    p.add_argument("--yes", action="store_true", help="overwrite an existing destination")
    p.add_argument("--wait", action="store_true",
                   help="REMOTE_PATH is a run's log: wait until its rc line lands (or its "
                        "process group is gone), print the tail, exit with that rc")
    p.add_argument("--timeout", type=int, default=3600,
                   help="seconds --wait waits, or --print/--grep reads (default 3600)")
    p.add_argument("--lane", default=None, metavar="NAME",
                   help="REMOTE_PATH is relative to lane NAME's dir (~/rops/NAME); the lane is "
                        "only named, never checked, synced or built")
    read = p.add_mutually_exclusive_group()
    read.add_argument("--print", action="store_true",
                      help="print REMOTE_PATH to stdout instead of copying it here")
    read.add_argument("--grep", default=None, metavar="PAT",
                      help="print REMOTE_PATH's lines matching the extended regex PAT, with "
                           "their line numbers; exit 1 when none matches")


def run(args: argparse.Namespace) -> int:
    cfg = args.cfg
    if getattr(args, "lane", None):
        cfg = args.cfg = cfg.with_lane(args.lane, "--lane")
    paths, to = list(args.remote_paths), getattr(args, "to", None)
    reading = [f for f, on in (("--wait", getattr(args, "wait", False)),
                               ("--print", getattr(args, "print", False)),
                               ("--grep", getattr(args, "grep", None) is not None)) if on]
    if reading and (len(paths) > 1 or to):
        raise UsageError(f"rops: fetch {reading[0]} reads one path where it lies — name "
                         f"exactly one, and no --to")
    if to and len(paths) > 1:
        raise UsageError(f"rops: fetch --to names where ONE path goes; {len(paths)} given — "
                         f"drop --to to bring each one to its own path here")
    host = hosts.gate(args, need_dir=False)[0]
    remote_dir = cfg.get("ROPS_REMOTE_DIR", "~")

    def far(path: str) -> str:
        return path if path.startswith(("/", "~")) else f"{remote_dir}/{path}"
    if reading:
        if reading[0] == "--wait":
            return wait_for_rc(cfg, host, far(paths[0]), timeout_s=args.timeout)
        return read_in_place(host, far(paths[0]), args.grep, timeout_s=args.timeout)
    if to:
        return copy(host, far(paths[0]), pathlib.Path(to).expanduser(), yes=args.yes)
    if len(paths) == 2 and any(_placeless(x) for x in paths):
        src, dest = paths[0], pathlib.Path(paths[1]).expanduser()
        if dest.is_file() and _kind(src) != _kind(dest.name):
            print(f"!! {paths[1]} is a {_kind(dest.name) or 'suffix-less'} file and {src} a "
                  f"{_kind(src) or 'suffix-less'} one — not overwritten, even with --yes (a "
                  f"second path read as a destination looks like this). To replace it anyway:"
                  f"\n   {_command(args, host, src, to=paths[1], yes=True)}", file=sys.stderr)
            return 2
        return copy(host, far(src), dest, yes=args.yes)
    plan: "dict[str, pathlib.Path]" = {}
    for path in paths:
        rel, dest = repo_dest(cfg, path, many=len(paths) > 1)
        plan.setdefault(rel, dest)
    if len(plan) > 1:
        missing = absent(host, [far(rel) for rel in plan])
        if missing is None:
            return 2
        if len(paths) == 2 and missing == [far(list(plan)[1])]:
            print(f"!! fetch {paths[0]} {paths[1]}: {paths[1]} is not on {host.name}, so it reads "
                  f"two ways — where {paths[0]} goes (the old `SRC DEST` form), or a second lane "
                  f"path. Nothing fetched; type the one you mean:\n"
                  f"   {_command(args, host, paths[0], to=paths[1])}\n"
                  + "\n".join(f"   {_command(args, host, p)}" for p in paths), file=sys.stderr)
            return 2
        if missing:
            print(f"!! {host.name}: no such path there: {', '.join(missing)} — nothing fetched",
                  file=sys.stderr)
            return 2
        if not all(may_overwrite(dest, args.yes) for dest in plan.values()):
            return 2
    rcs = [copy(host, far(rel), dest, yes=args.yes or len(plan) > 1, into_parent=True)
           for rel, dest in plan.items()]
    return next((rc for rc in rcs if rc), 0)


def _command(args, host, *paths: str, to: "str | None" = None, yes: bool = False) -> str:
    """A runnable fetch of `paths` as typed: the host and lane this one read, each word
    shell-quoted, the paths after `--` (a path `-x.json` is no flag)."""
    words = [PROG, "fetch", "--host", host.name]
    if getattr(args, "lane", None):
        words += ["--lane", args.lane]
    if to is not None:
        words += ["--to", to]
    if yes:
        words.append("--yes")
    return " ".join(shlex.quote(w) for w in words + ["--", *paths])


def _placeless(path: str) -> bool:
    """An absolute or `~` path: it has no place in this tree to land at."""
    return path.startswith(("/", "~"))


def absent(host, remotes: "list[str]") -> "list[str] | None":
    """The `remotes` that do not exist on `host`, in one round trip; None, said, when the
    check itself did not run (ssh down): nothing is known, so nothing may be copied."""
    cmd = "; ".join(f"test -e {shell_path(r)} || echo {sq(r)}" for r in remotes)
    r = host.run(cmd, timeout=60)
    if r.returncode:
        print(f"!! {host.name}: could not check what is there (rc {r.returncode}): "
              f"{(r.stderr or '').strip() or 'no output'} — nothing fetched", file=sys.stderr)
        return None
    return [ln for ln in (r.stdout or "").splitlines() if ln]


def repo_dest(cfg, remote_path: str, *, many: bool = False) -> "tuple[str, pathlib.Path]":
    """(`remote_path` normalised, where it lands here): a relative path names the same
    path under `cfg.repo`, since a lane dir and ROPS_REMOTE_DIR mirror the repo tree.
    UsageError for an absolute or `~` path (no place in this tree) and for one that lands
    outside the repo (`..`, the repo itself, a symlink here leading out): never a
    basename in cwd, which is beside the file it was meant to replace."""
    form = f"`{PROG} fetch {remote_path} --to <dest>`"
    if remote_path.startswith(("/", "~")):
        raise UsageError(f"rops: fetch {remote_path}: an absolute or ~ path has no place in "
                         f"this tree to land at — name one: {form}"
                         + (" (several paths are each brought to their own place, so only a "
                            "relative one belongs among them)" if many else ""))
    rel = posixpath.normpath(remote_path)
    repo = pathlib.Path(cfg.repo).resolve()
    dest = repo / rel
    if rel == "." or rel == ".." or rel.startswith("../") or \
            not dest.resolve().is_relative_to(repo) or dest.resolve() == repo:
        raise UsageError(f"rops: fetch {remote_path}: lands outside {repo} (or is the repo "
                         f"itself) — name where it goes: {form}")
    return rel, dest


def may_overwrite(dest: pathlib.Path, yes: bool) -> bool:
    """True when `dest` is free, `yes` was passed, or the user says yes at a terminal."""
    if not dest.exists() or yes:
        return True
    if not sys.stdin.isatty():
        print(f"!! {dest} exists — pass --yes to overwrite", file=sys.stderr)
        return False
    return input(f"{dest} exists. overwrite? [y/N] ").strip().lower() in ("y", "yes")


def _kind(name: str) -> str:
    """A file's suffix, with the `.lane` a printed fetch adds beside a copy left off."""
    name = name.rstrip("/")
    if name.endswith(".lane"):
        name = name[:-len(".lane")]
    return posixpath.splitext(posixpath.basename(name))[1].lower()


def copy(host, remote: str, dest: pathlib.Path, *, yes: bool, into_parent: bool = False) -> int:
    """rsync `host:remote` to `dest`, asking before overwriting unless `yes`.
    `into_parent`: rsync into `dest`'s dir, so a file lands at its name and a dir is
    merged in place rather than nested inside an existing one."""
    if not may_overwrite(dest, yes):
        return 2
    dest.parent.mkdir(parents=True, exist_ok=True)
    target = f"{dest.parent}/" if into_parent else str(dest)
    r = rsync(host, ["-az", "--stats", f"{host.name}:{remote}", target], step="fetch")
    if r.returncode:
        print(r.stderr.strip(), file=sys.stderr)
        return r.returncode
    print(f"fetched {host.name}:{remote} -> {dest}")
    return 0


def shell_path(path: str) -> str:
    """`path` quoted for the remote shell, with a leading `~/` left bare so it still
    expands: a lane's dir is `~/rops/<name>`, and a quoted `~` is a literal one."""
    if path == "~" or path.startswith("~/"):
        return "~/" + sq(path[2:]) if len(path) > 2 else "~"
    return sq(path)


def read_in_place(host, remote: str, pattern: "str | None", *, timeout_s: int = 3600):
    """Print `remote` (or its lines matching `pattern`, numbered) from where it lies.
    Exit 0 printed, 1 no line matched, 2 no such file or a read error, 124 the read
    ran past `timeout_s`. Bytes that are
    not UTF-8 print as U+FFFD (copy the file for its bytes). Returned as an Outcome
    naming what was read, so a file that is itself one JSON object stays the
    envelope's `output` and is never taken for the command's own `data`."""
    from hs_family.cli.contract import Outcome, state_of
    from rops.ropslib.exec import RC_TIMEOUT
    path = shell_path(remote)
    cmd = (f"test -f {path} || exit 3; "
           + (f"grep -n -a -E -e {sq(pattern)} -- {path}" if pattern is not None
              else f"cat -- {path}"))
    r = host.run(cmd, timeout=timeout_s, errors="replace")
    sys.stdout.write(r.stdout or "")
    if r.returncode == 3:
        print(f"!! {host.name}:{remote}: no such file", file=sys.stderr)
        rc = 2
    elif r.returncode == RC_TIMEOUT:
        print(f"!! {host.name}:{remote}: the read timed out after {timeout_s}s — what it "
              f"had printed is lost; raise --timeout, or --grep a narrower pattern",
              file=sys.stderr)
        rc = RC_TIMEOUT
    elif r.returncode == 1 and pattern is not None:
        print(f"{host.name}:{remote}: no line matches {pattern!r}", file=sys.stderr)
        rc = 1
    elif r.returncode:
        print((r.stderr or "").strip() or f"!! {host.name}:{remote}: read failed rc={r.returncode}",
              file=sys.stderr)
        rc = 2
    else:
        rc = 0
    return Outcome(exit_code=rc, state=state_of(rc),
                   data={"read": f"{host.name}:{remote}",
                         "mode": "grep" if pattern is not None else "print"})


def wait_for_rc(cfg, host, log: str, *, timeout_s: float, poll_s: float = 5.0) -> int:
    """A run that outlived its own timeout goes on detached and still writes its rc line:
    the same watch the tmux lane uses, from now on, then the tail and that rc."""
    import time
    from rops.ropslib import tmux
    from rops.ropslib.exec import report
    if not host.ok(f"test -f {log}", timeout=30):
        print(f"!! {host.name}:{log}: no such log", file=sys.stderr)
        return 2
    # A log whose rc had landed before this wait names a group number the machine may
    # since have handed to another job: report, never signal it.
    from rops.ropslib.exec import rc_marker_grep
    done = host.ok(f"grep -q '{rc_marker_grep()}' {log}", timeout=30)
    res = tmux.watch(host, log, timeout_s, int(cfg.get("ROPS_TAIL", "60")),
                     time.perf_counter(), poll_s=poll_s, clear=not done)
    return report(res)

