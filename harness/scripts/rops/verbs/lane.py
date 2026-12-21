"""lane — a REAL git worktree of this tree on the remote: bare repo + push + rsync.

Why this exists (measured 260906, three lanes independently): `hs-rops sync` copies the
working tree but not `.git/` — and for a linked worktree `.git` is a FILE pointing at a
gitdir that does not exist over there. The remote then answers `git ls-files` with
rc=128, so every repo gate that enumerates the tree through git went red (60/60 on the
main tree, 61/61 on obs-int, 28 on docs-rev) while the same tree was 0 red locally.
Worse than "no git": gates that `skipif` on the existence of `.git` saw the pointer
file, did not skip, and ran red.

What `lane` does, in order:
  1. `git init --bare` ROPS_BARE on the remote once (default `~/rops/di.git`).
  2. `git push --force` the local HEAD to `refs/heads/lane/<name>` in that bare repo.
  2a. A lane remembers the tree that built it (`~/rops/.lane-src/<name>`: host +
     path). A build from any other tree refuses by name before step 2 — a `run
     --lane` from the main checkout once reset a linked worktree's lane to the main
     checkout's HEAD without a word — unless `--rebind` hands the lane over. An owner
     that cannot be read refuses too, and so does a lane checkout with no record (built
     before owners were recorded) until one `--rebind` from the tree it belongs to.
  3. Make `~/rops/<name>` a worktree of the bare repo at that commit (`worktree add`
     the first time; `reset --hard` afterwards). A pre-existing plain directory is
     moved aside and everything in LANE_KEEP (the venvs, `logs/`) carried over, so
     nothing is rebuilt.
  4. rsync the working tree OVER the checkout with `--delete` — uncommitted edits and
     gitignored inputs (`plans/`, which the repo gates read) arrive; `.git`, the venvs,
     `logs/` and caches are excluded, and excluded paths are never deleted. `.rops.env*`
     is hidden from the sender only, so it never travels and a stale copy is deleted.
  4b. the HOST checkout's untracked/ignored `plans/` (a linked worktree has none).
  4c. the lane's index is made to mirror the LOCAL index (staged adds/moves/deletes).
  5. `uv sync` there (ROPS_LANE_SYNC_CMD, default `uv sync --frozen --group dev
     --all-extras`) — skipped, saying why, where the repo owns no `uv.lock` and no
     command was set.
  5b. node deps: one install per dir of the repo holding a lockfile (`ropslib/nodedeps.py`:
     `pnpm-lock.yaml` -> `pnpm install --frozen-lockfile`, `package-lock.json` -> `npm ci`,
     yarn, bun), at any depth; ROPS_LANE_NODE `off` or a dir list. A dir whose lock and
     command match its last rc-0 install, with that install still there, is skipped (its
     record is cleared before an install runs); a linked `node_modules` is never
     installed over; a tool the host lacks skips an `auto` dir, refuses a declared one.
  6. ROPS_LANE_SETUP, when declared: the repo's own idempotent setup (a database the
     lane's ROPS_ENV names, a fixture corpus), run in the lane with ROPS_ENV exported.
     A per-lane ROPS_ENV value ({lane}/{lane_id}) that neither it nor ROPS_ENV_CHECK
     covers is warned about (`envcheck.unmanaged_note`).

The remote tree ends up as: tracked files at HEAD + your local modifications on top
+ your local untracked files, with a real index — exactly what the gates measure here.
"""
from __future__ import annotations

import argparse
import base64
import os
import pathlib
import posixpath
import re
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Callable

from rops.ropslib import detect, envcheck, hosts, nodedeps
from rops.ropslib import tree as tree_mod
from rops.ropslib.exec import (LOCK_WAIT_S, dir_scope, lock_wait, report, run_remote, wait_for_dir,
                               waited_for, with_lock_wait)
from rops.ropslib.transport import rsync, sq
from rops.ropslib.prog import PROG
from rops.ropslib.tree import (NODE_INSTALL_EXCLUDES, PLANS_OVERLAY, _manifest, _x_of, fp_excludes_for,
                               lane_excludes_for, linkable_twins, manifest_script,
                               fetch_commands, uncommitted_note)
from hs_family import UsageError


#: Remote-only directories, in the three layers `ROPS_RSYNC_EXCLUDES` already uses:
#: a floor that is always kept, whatever the repo's own commands name (`venvs_in`), and
#: ROPS_LANE_KEEP for what detection cannot reach (a model cache, a fixture corpus).
#: Nothing repo-specific is baked in — `.venv-ci` is THIS repo's spelling and reaches
#: rops through its `.rops.env`, never through this file.
KEEP_FLOOR = (".venv", "logs")


def keep_names(cfg) -> list[str]:
    """Floor + detected + declared, de-duplicated, order stable; a name is a path from the
    lane root, however it is written (`data`, `/data`, `data/`, `./data`)."""
    out = list(KEEP_FLOOR)
    for n in detect.venvs_in(cfg) + [posixpath.normpath(k).strip("/") for k in cfg.csv("ROPS_LANE_KEEP")]:
        if n and n != "." and n not in out:
            out.append(n)
    return out


def lane_excludes(cfg) -> list[str]:
    """The rsync excludes for a lane: the shared list, plus every kept name.

    DERIVED from `keep_names`, not maintained beside it. Measured 260910: the keep list
    and the exclude list were two hand-written lists, `.venv-ci` was missing from both,
    and each miss destroyed the same 457 M venv by a different route — `rm -rf` of the
    moved-aside tree on a rebuild, `--delete` as a stray on every run after.
    """
    out = list(lane_excludes_for(cfg.repo))
    out += anchored_keeps(cfg, out)
    return out


def anchored_keeps(cfg, patterns) -> list[str]:
    """Each kept name no pattern already names, anchored at the lane's root (`/logs/`): a
    kept directory is the lane's own, and a source directory of the same name deeper in
    the tree (`app/logs/`) is carried like any other."""
    return ["/%s/" % n for n in keep_names(cfg) if not any(e.strip("/") == n for e in patterns)]


#: `.rops.env` (and the `.bak` doctor keeps beside it) is local config, never part of
#: the tree. `-s` hides it from the SENDER only: a plain `--exclude` would also PROTECT
#: the receiver's copy from `--delete`, so a copy an older lane run carried over would
#: sit there for good as `?? .rops.env` — one dirty path on every lane report.
ROPS_ENV_FILTER = ("--filter", "-s /.rops.env*")


def perishable(patterns) -> list[str]:
    """rsync excludes for a push with `--delete`, each perishable (`-p`): it protects the
    receiver's copy in a directory the sender still has, and nothing in one the sender no
    longer has. A plain exclude kept such a directory alive -- measured after a dist
    rename, the old dir stayed on the lane holding only `__pycache__/`, an importable
    namespace package of the old name. A root-anchored or root-level path (`/.git`, the
    lane's venv) sits in the root, which is never deleted, so it is protected as before."""
    out: list[str] = []
    for e in patterns:
        out += ["--filter", "-p " + e]
    return out


def tree_rsync_args(cfg) -> list[str]:
    """Step 4's filter/exclude flags, in rsync order (first match wins). A kept name stays
    a plain exclude, never perishable: it is protected from `--delete` wherever its
    pattern matches -- at the lane root (`/logs/`, `/.cache/huggingface/` inside a
    directory only the lane has) when only the keep list names it, at any depth when the
    shared list does. The shared excludes are the perishable ones."""
    return list(ROPS_ENV_FILTER) + pushed_excludes(cfg, lane_excludes(cfg))


def pushed_excludes(cfg, patterns) -> list[str]:
    """A push's excludes: a kept name (`keep_names`) plain -- protected from `--delete`
    wherever its pattern matches -- every other pattern perishable. An install directory
    the far side may link in (`tree.LINKABLE`) also goes without its slash
    (`tree.linkable_twins`): the one twin set the fingerprint lists too, so a kept name
    outside it (`logs`) is a directory pattern on both sides, and a tracked file of that
    name still reaches the far side. A carve-out (`!/<path>`, `tree.lane_excludes_for`) is
    an include, ahead of them all: rsync's first match wins."""
    kept = set(keep_names(cfg)) | {e.strip("/") for e in NODE_INSTALL_EXCLUDES}
    out = [x for e in patterns if e.startswith("!") for x in ("--include", e[1:])]
    for e in (e for e in patterns if not e.startswith("!")):
        for x in linkable_twins([e]):
            out += ["--exclude", x] if e.strip("/") in kept else perishable([x])
    return out


def _staged(repo) -> tuple[list[str], list[str]]:
    """(paths to add, paths to drop): the local index against HEAD, a rename split into
    delete + add (`--no-renames`), `.rops.env*` never included."""
    r = _local(repo, "diff", "--cached", "--no-renames", "--name-status", "-z", "HEAD")
    if r.returncode != 0:
        return [], []
    parts = r.stdout.split("\0")
    add: list[str] = []
    drop: list[str] = []
    for status, path in zip(parts[0::2], parts[1::2]):
        if not path or posixpath.basename(path).startswith(".rops.env"):
            continue
        (drop if status.startswith("D") else add).append(path)
    return add, drop


def _intent_to_add(repo) -> list[str]:
    """Paths `git add -N` put in the index with no content staged: `diff --cached` never
    names them while `ls-files` lists them, so they are mirrored on their own."""
    r = _local(repo, "diff", "--no-renames", "--name-only", "-z", "--diff-filter=A")
    if r.returncode != 0:
        return []
    return [p for p in r.stdout.split("\0") if p and not posixpath.basename(p).startswith(".rops.env")]


def _b64_nul(paths: list[str]) -> str:
    return base64.b64encode("".join(p + "\0" for p in paths).encode()).decode()


def index_mirror_cmd(repo, lane_dir: str) -> str | None:
    """The remote command that makes the lane's index say what the LOCAL index says,
    or None when nothing is staged here.

    Step 4 moves bytes, never the index, so the lane's index stays at HEAD: a staged
    `git mv`/`git add`/`git rm` here is a path `git ls-files` lists here and not there,
    and every gate that enumerates the tree through git went red over there only.
    Mirroring the local index (not `git add -A`) keeps an UNSTAGED new file untracked on
    both sides: the same path set either side, nothing more -- an intent-to-add entry
    (`git add -N`) included, which `diff --cached` never names. A staged path the lane does
    not have (rsync-excluded) is skipped rather than aborting the mirror. The fingerprint
    (ropslib/tree.py) is index-independent by design, and the dirty count reads
    `git status`, where a staged path still differs from HEAD — both keep their meaning.
    Paths travel base64-encoded and NUL-separated: no quoting of any byte in a name.
    """
    add, drop = _staged(repo)
    ita = _intent_to_add(repo)
    if not add and not drop and not ita:
        return None
    script = f"""set -e
cd {lane_dir}
A=$(mktemp) D=$(mktemp) I=$(mktemp)
trap 'rm -f "$A" "$D" "$I"' EXIT
present() {{ while IFS= read -r -d '' f; do
  if [ -e "$f" ] || [ -L "$f" ]; then printf '%s\\0' "$f"; fi
done; }}
printf %s {sq(_b64_nul(add))} | base64 -d | present > "$A"
printf %s {sq(_b64_nul(drop))} | base64 -d > "$D"
printf %s {sq(_b64_nul(ita))} | base64 -d | present > "$I"
if [ -s "$A" ]; then git add -f --pathspec-from-file="$A" --pathspec-file-nul; fi
if [ -s "$D" ]; then git rm -q --cached --ignore-unmatch --pathspec-from-file="$D" --pathspec-file-nul; fi
if [ -s "$I" ]; then git add -f -N --pathspec-from-file="$I" --pathspec-file-nul; fi
"""
    return f"bash -c {sq(script)}"


def _expand_home(path: str, home: str) -> str:
    p = path.strip()
    if home:
        if p == "~" or p.startswith("~/"):
            p = home + p[1:]
        elif p == "$HOME" or p.startswith("$HOME/"):
            p = home + p[len("$HOME"):]
    return posixpath.normpath(p) if p else p


_PLACED = "rops-placed"


def _sh_path(p: str) -> str:
    """A remote path for the host's shell: a leading `~` its home, the rest quoted."""
    if p == "~":
        return '"$HOME"'
    return '"$HOME"/' + sq(p[2:]) if p.startswith("~/") else sq(p)


def lane_of(host, remote: str) -> "str | None":
    """The lane `remote` is — `~/rops/<name>` however it is spelled (relative to the home,
    as rsync and ssh read it; absolute; through a symlink, the last component's too; a
    `..`; a trailing `/`, a `./`) — else ""; None when the host did not say where it
    lands. Only `~/rops/<name>` with no `..` is read without asking. `$HOME` is refused:
    rsync takes it literally (measured: rsync 3.4.1, `host:$HOME/d/` ends code 11 and
    writes nothing)."""
    p = remote.strip()
    if "$HOME" in p or "${HOME}" in p:
        raise UsageError(f"rops: ROPS_REMOTE_DIR={remote!r}: rsync takes `$HOME` literally — "
                         f"write it {re.sub(r'[$][{]HOME[}]|[$]HOME', '~', p)!r}")
    p = p if p.startswith(("/", "~")) else "~/" + p
    if ".." not in p.split("/"):
        # without a `..`, folding `.` and `//` cannot cross a symlink
        p = posixpath.normpath(p)
        parent, name = posixpath.split(p)
        if parent == "~/rops" and _LANE_NAME.match(name):
            return name
    p = p.rstrip("/") or p
    parent, name = posixpath.split(p)
    # the host walks the path physically (`cd -P`: zsh's `cd` reads `..` by the letter),
    # as rsync's kernel calls will: the leaf resolved -- a symlink to a lane is that lane --
    # or the parent -- a lane dir moved behind `~/rops/<name>` is still lane <name>
    r = host.run(f'printf "%s\\n" "$(cd -P "$HOME"/rops 2>/dev/null && pwd -P)" '
                 f'"$(cd -P {_sh_path(p)} 2>/dev/null && pwd -P)" '
                 f'"$(cd -P {_sh_path(parent or "/")} 2>/dev/null && pwd -P)" {_PLACED}', timeout=30)
    lines = (r.stdout or "").split("\n")
    if r.returncode or len(lines) < 4 or lines[3].strip() != _PLACED:
        return None
    rops, leaf, at = (s.strip() for s in lines[:3])
    if not rops:
        return ""
    if leaf and posixpath.dirname(leaf) == rops and _LANE_NAME.match(posixpath.basename(leaf)):
        return posixpath.basename(leaf)
    return name if at == rops and _LANE_NAME.match(name) else ""


def lane_note(cfg, name: str, lane: str, home: str) -> str | None:
    """The closing advice, or None when run/test already land in this lane.

    Compared after expanding `~`/`$HOME` against the REMOTE home: `/home/u/rops/x` and
    `~/rops/x` are one directory. The advice never carries a `~` path — pasted unquoted,
    it expands on THIS machine, to this machine's home.
    """
    current = cfg.get("ROPS_REMOTE_DIR")
    if current and _expand_home(current, home) == _expand_home(lane, home):
        return None
    if cfg.get("ROPS_LANE") == name:
        return (f"note: ROPS_LANE is already {name!r}, but ROPS_REMOTE_DIR={current!r} "
                f"[{cfg.source('ROPS_REMOTE_DIR')}] outranks it — unset ROPS_REMOTE_DIR "
                f"so run/test land in the lane")
    return (f"note: run/test read ROPS_REMOTE_DIR={current or 'unset'!r}, not this lane — "
            f"set ROPS_LANE={name} so they land in it")


def keep_fragment(names) -> str:
    """The `mv $OLD/<x> $L/<x>` lines, generated from the list so a name cannot be added
    to one place and forgotten in the other."""
    return "\n".join(
        f'[ -d "$OLD/{n}" ] && mv "$OLD/{n}" "$L/{n}" && echo "kept {n}"' for n in names)




def add_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--name", default=None,
                   help="lane name → remote ~/rops/<name> and branch lane/<name> "
                        "(default: ROPS_LANE, else the local directory name)")
    p.add_argument("--no-sync", action="store_true", help="skip the dependency steps (the uv sync and the node installs)")
    p.add_argument("--force", action="store_true",
                   help="rebuild even while processes are running inside the lane (they will read a tree that no longer exists)")
    p.add_argument("--rebind", action="store_true",
                   help="rebuild a lane another tree built, from this one (the lane then "
                        "belongs to this tree)")
    p.add_argument("--discard-lane-edits", action="store_true",
                   help="rebuild over paths changed on the lane since rops last wrote it "
                        "(ROPS_LANE_EDITS=discard); without it such a rebuild refuses by name")
    p.add_argument("--lock-wait", default=None, metavar="S",
                   help=f"seconds the build waits for the runs holding the lane dir, and each "
                        f"step for the lane's locks, before it gives up (default ROPS_LOCK_WAIT, "
                        f"else {LOCK_WAIT_S}); a step's own time comes on top")


def _local(repo, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *argv], text=True, capture_output=True)


def plans_tracked_excludes(repo: pathlib.Path) -> list[str]:
    """rsync `--exclude` patterns for every path tracked, in `repo`, under `plans/`.

    Step 4 already rsynced the local worktree (tracked HEAD + local edits) over the
    lane, so its `plans/` already matches. Step 4b's job is only what a linked
    worktree's own `plans/` cannot carry -- untracked or ignored content that lives
    solely in the HOST checkout. Measured 260925: without this, step 4b re-copied the
    host's own version of every tracked `plans/` file over what step 4 had just
    gotten right, so the lane went dirty and its fingerprint stopped matching local
    even though nothing about the local tree was wrong.

    `git ls-files` lists index paths regardless of whether they still exist on disk,
    which is exactly what is wanted here: a path tracked at HEAD is step 4's to carry,
    present or deleted, never step 4b's to reintroduce.
    """
    r = _local(repo, "ls-files", "-z", "--", "plans")
    if r.returncode != 0 or not r.stdout:
        return []
    out = []
    for raw in r.stdout.split("\0"):
        if not raw:
            continue
        rel = raw[len("plans/"):] if raw.startswith("plans/") else raw
        if rel:
            out.append(rel)
    return out


#: The default lane sync. `--frozen` makes uv refuse anywhere the repo carries no
#: `uv.lock` — that refusal is a fact about the repo, decidable here, so it is decided
#: here rather than discovered by the remote dying after every earlier step was right.
DEFAULT_SYNC_CMD = "uv sync --frozen --group dev --all-extras"


def sync_plan(cfg, local_root: pathlib.Path) -> tuple[str | None, str]:
    """The sync command this lane should run, or None with the reason it should not.

    An operator-set ROPS_LANE_SYNC_CMD always wins — it is the "force one" answer to
    both skips below. Otherwise: a lock is syncable as frozen; a `pyproject.toml`
    without a lock is the measured sdlc-harness case (`--frozen` refuses on the
    remote and the lane returned rc!=0); neither file means uv has nothing to sync
    at all, which the old code still tried to run.
    """
    custom = cfg.get("ROPS_LANE_SYNC_CMD")
    if custom:
        return custom, "operator-set sync cmd"
    if (local_root / "uv.lock").is_file():
        return DEFAULT_SYNC_CMD, "locked"
    if (local_root / "pyproject.toml").is_file():
        return (None, "sync: skipped — no uv.lock here, --frozen would refuse; "
                      "set ROPS_LANE_SYNC_CMD to force one")
    return (None, "sync: skipped — no pyproject.toml and no uv.lock here, uv has "
                  "nothing to sync; set ROPS_LANE_SYNC_CMD to force one")


def package_count_cmd(cmd: str) -> str:
    """Which command counts installed packages after `cmd` synced the venv.

    `uv pip list` only answers for uv's OWN venv. A declared, non-uv
    `ROPS_LANE_SYNC_CMD` (the operator's answer for a repo with no `uv.lock` —
    R3/R4, a plain `pip install`) populates whatever interpreter `python3`
    resolves to under the same PATH; `uv pip list` there reports on a DIFFERENT
    venv than the one just synced (measured: `venv: 1 packages` after a real
    install of dozens). Keep `uv pip list` only where the sync itself IS uv's.
    """
    first = cmd.split()[0] if cmd.split() else ""
    return ("uv pip list 2>/dev/null | tail -n +3 | wc -l" if first == "uv"
            else "python3 -m pip list --format=freeze 2>/dev/null | wc -l")


#: Prints, one per line, every installed dist that is editable but has no working
#: import hook: no `.pth` in its RECORD, or a `.pth` whose every path line names a
#: dir that does not exist. A dist whose source dir holds no code (a meta dist: a
#: pyproject and docs, tests alone, or nothing yet) has nothing to hook and is not
#: printed; a source dir that does not exist still is. The walk follows symlinked dirs
#: (each dir once, by device and inode) and does not enter a subdir that is another
#: dist: no __init__.py, and a setup.py, a setup.cfg with [metadata], or a pyproject
#: with [project], [tool.poetry] or [build-system] (one holding only tool config is
#: none), so a workspace root's members do not lend it code. Dirs are visited
#: cheapest first: a dir costs its parent's cost, plus one, plus its rank among its
#: sibling dirs by name, so neither a wide nor a deep data dir next to the code dir
#: is walked through before it. A dir past DIR_ENTRIES entries is cut short; the walk
#: reads at most BUDGET dirs and ENTRY_BUDGET entries, and the whole script stops
#: walking DEADLINE_S seconds after it starts, well inside the probe's timeout. A walk
#: that ends without finding code but did not see everything (a budget or the
#: deadline ran out, a dir was cut short, or a dir or entry could not be read) answers
#: neither: it prints `walk-incomplete NAME`, so a large data tree can neither time
#: the probe out into silence nor raise a false alarm. A broken or looping symlink is
#: skipped. Run with the lane venv's interpreter.
EDITABLE_CHECK = """\
import errno, heapq, json, os, time
from importlib.metadata import distributions
from itertools import islice
from urllib.parse import unquote, urlparse
CODE = (".py", ".pyx", ".so", ".pyd")
SKIP = {"tests", "test", "__pycache__", "node_modules"}
BUDGET = 5000
ENTRY_BUDGET = 200000
DIR_ENTRIES = 5000
DEADLINE_S = 60
END = time.monotonic() + DEADLINE_S
GONE = (errno.ENOENT, errno.ELOOP)
def has_code(url):
    src = unquote(urlparse(url or "").path)
    if not src or not os.path.isdir(src):
        return True
    seen, heap, pushed, whole = set(), [(0, 0, src)], 0, True
    dirs_left, entries_left = BUDGET, ENTRY_BUDGET
    while heap:
        cost, _, top = heapq.heappop(heap)
        try:
            st = os.stat(top)
        except OSError as e:
            whole = whole and e.errno in GONE
            continue
        if (st.st_dev, st.st_ino) in seen or (top != src and is_dist(top)):
            continue
        seen.add((st.st_dev, st.st_ino))
        if dirs_left == 0 or entries_left == 0 or time.monotonic() > END:
            return None
        dirs_left -= 1
        cap = min(entries_left, DIR_ENTRIES)
        try:
            with os.scandir(top) as it:
                entries = list(islice(it, cap + 1))
        except OSError:
            whole = False
            continue
        if any(e.name.endswith(CODE) and kind(e, "file") for e in entries):
            return True
        if len(entries) > cap:
            whole = False
        entries_left -= min(len(entries), cap)
        subs = []
        for e in entries:
            if e.name.startswith(".") or e.name in SKIP:
                continue
            d = kind(e, "dir")
            if d is None:
                whole = False
            elif d:
                subs.append(e)
        for rank, e in enumerate(sorted(subs, key=lambda e: e.name)):
            pushed += 1
            heapq.heappush(heap, (cost + 1 + rank, pushed, e.path))
    return False if whole else None
def kind(entry, what):
    try:
        return entry.is_file() if what == "file" else entry.is_dir()
    except OSError as e:
        return False if e.errno in GONE else None
def is_dist(path):
    if os.path.isfile(os.path.join(path, "__init__.py")):
        return False
    if os.path.isfile(os.path.join(path, "setup.py")):
        return True
    for name, marks in (("setup.cfg", ("[metadata]",)),
                        ("pyproject.toml", ("[project]", "[tool.poetry]", "[build-system]"))):
        try:
            with open(os.path.join(path, name), encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        if any(m in text for m in marks):
            return True
    return False
for d in distributions():
    try:
        du = json.loads(d.read_text("direct_url.json") or "{}")
    except ValueError:
        continue
    if not (du.get("dir_info") or {}).get("editable"):
        continue
    hooks = [f for f in (d.files or []) if str(f).endswith(".pth")]
    live = False
    for f in hooks:
        try:
            lines = open(d.locate_file(f), encoding="utf-8", errors="replace").read().splitlines()
        except OSError:
            continue
        for ln in lines:
            ln = ln.strip()
            if ln and not ln.startswith("#") and (ln.startswith("import") or os.path.isdir(ln)):
                live = True
    if live:
        continue
    code = has_code(du.get("url"))
    if code is None:
        print("walk-incomplete", d.metadata["Name"])
    elif code:
        print("no-import-hook", d.metadata["Name"])
"""


_DIST_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def unhooked(probe_out: str, tag_wanted: str = "no-import-hook") -> list[str]:
    """The dist names EDITABLE_CHECK printed under `tag_wanted`; any other line on
    stdout is not one."""
    names = []
    for line in (probe_out or "").splitlines():
        tag, _, name = line.strip().partition(" ")
        if tag == tag_wanted and _DIST_NAME.fullmatch(name):
            names.append(name)
    return names


def repair_editables(cfg, host, lane: str, path: str, cmd: str) -> int:
    """Reinstall, by name, every editable dist the sync left without an import hook.

    uv builds a workspace member's editable once. Built while the member's code dir
    was still empty, it carries no hook, and a later `uv sync` sees the member
    installed and leaves it: `No module named ...` with the dist-info present. Only a
    uv sync is checked — `--reinstall-package` is uv's flag.
    """
    if not cmd.split()[:2] == ["uv", "sync"]:
        return 0
    probe = (f"cd {lane} && export PATH={path}:$PATH && "
             f"uv run --no-sync python -c {sq(EDITABLE_CHECK)} 2>/dev/null")
    first = host.out(probe, timeout=120)
    unknown = unhooked(first, "walk-incomplete")
    if unknown:
        print(f"editable: {', '.join(unknown)} — no hook, and the walk of its dir did not "
              f"finish (too many files, or a dir it cannot read), so whether there is "
              f"code to hook is unknown; not reinstalled")
    bad = unhooked(first)
    if not bad:
        return 0
    print(f"editable: {', '.join(bad)} installed with no import hook "
          f"(built before its code existed) — reinstalling")
    again = " ".join(f"--reinstall-package {b}" for b in bad)
    rc = report(run_remote(cfg, host, f"cd {lane} && export PATH={path}:$PATH && {cmd} {again}",
                           timeout_s=_step_timeout(cfg), tail=3, label="lane-editable-reinstall"))
    if rc:
        return rc
    still = unhooked(host.out(probe, timeout=120))
    if still:
        print(f"!! editable: still no import hook for {', '.join(still)} — "
              f"its imports will fail on this lane")
    return 0


def run(args: argparse.Namespace) -> int:
    cfg = args.cfg
    if getattr(args, "lock_wait", None) is not None:
        cfg = with_lock_wait(cfg, args.lock_wait)
    host = hosts.gate(args, need_dir=False)[0]
    name = args.name or cfg.get("ROPS_LANE") or detect.tree_name(cfg.repo)
    with dir_scope():  # the lane is held from its wait to the build's end
        return build(cfg, host, name, no_sync=args.no_sync, force=args.force,
                     rebind=getattr(args, "rebind", False),
                     discard_lane_edits=getattr(args, "discard_lane_edits", False))


# What a dependency tool says when it refuses: `error:`/`hint:` lines (uv, pip, npm
# ERR!, pnpm ERR_), and uv's own lockfile advice, which is the fix itself.
# One spelling for Python `re` and GNU `grep -E` alike: a `]` inside a bracket
# expression is not one (GNU read `[:\] ]` as `[:\]` then ` ]`, and matched nothing).
_CAUSE = r"(^|[^A-Za-z])(error|fatal|hint|ERR!|ERR_[A-Z_]+)([: ]|\])|to update the lockfile|needs to be updated"


def sync_failed(host, res, cmd: str, step: str = "step 5, dependency sync") -> int:
    """Step 5 failed: name the step and quote the cause lines of its log. A three-line
    tail ending in a traceback, and then `bringing lane up ended rc=2`, named neither
    (measured: `uv sync --frozen` refused a stale uv.lock and only the rc came back)."""
    log = getattr(res, "log", "")
    cause = host.out(f"grep -E -i -- {sq(_CAUSE)} {log} 2>/dev/null | tail -n 5",
                     timeout=60).strip() if log else ""
    print(f"!! {step}: `{cmd}` in the lane ended rc={res.rc}"
          + (":\n" + "\n".join("   " + ln for ln in cause.splitlines()) if cause
             else f" — its log: {getattr(res, 'host', '')}:{log}"))
    return res.rc


def install_node(cfg, host, lane: str, name: "str | None", steps, run=None) -> int:
    """Step 5b: each lockfile dir's install (`nodedeps.plan`), after the Python sync.
    Every tool is asked for first: one a declared dir needs refuses before anything
    installs, one only `auto` found skips that dir with a note. `name` keys the record of
    what the lane last installed; None (a throwaway worktree) installs every step."""
    if not steps:
        return 0
    run = run or run_remote
    path = cfg.get("ROPS_PATH_PREPEND", "$HOME/.local/bin")
    probed = nodedeps.read_probe(host.out(nodedeps.probe_script(lane, path, steps), timeout=120),
                                 len(steps))
    if probed is None:
        print(f"!! step 5b, node deps: the host did not say which tools and installs lane "
              f"{name or lane} holds — nothing installed")
        return 2
    missing = [s for s, (tool, linked, _p) in zip(steps, probed) if not tool and not linked]
    for s in missing:
        print(f"{'!! step 5b, ' if s.required else 'note: '}node deps in {s.dir} ({s.lock}): "
              f"`{s.tool}` is not on the host's PATH (ROPS_PATH_PREPEND={path}) — "
              + ("install it there, or leave the dir out of " + nodedeps.KEY if s.required else
                 f"skipped; install it there, or name the dirs to install ({nodedeps.KEY})"))
    if any(s.required for s in missing):
        return 3
    rec = name or ""
    old = nodedeps.read_record(host.out(f"cat {nodedeps.record_path(rec)} 2>/dev/null",
                                        timeout=60)) if rec else {}
    live = {s.dir: old[s.dir] for s in steps if isinstance(old.get(s.dir), dict)}
    if rec and live != old and not _save_record(host, rec, live):
        return 2
    for i, (s, (_tool, linked, present)) in enumerate(zip(steps, probed)):
        where = f"{s.dir} ({s.lock})"
        if s in missing:
            continue
        if linked:
            print(f"node deps: {where}: node_modules is a link on the lane — left as it is")
            continue
        if present and nodedeps.unchanged(s, live):
            print(f"node deps: {where}: unchanged since its last install — skipped")
            continue
        # The install changes node_modules whatever it ends with (pnpm links what it got to
        # before failing, its marker kept): until it ends rc 0, nothing vouches for the dir --
        # written whether or not this call read an entry for it (a read that timed out reads
        # as none, while the host still holds one).
        live.pop(s.dir, None)
        if rec and not _save_record(host, rec, live):
            return 2
        res = run(cfg, host, f"cd {lane}/{sq(s.dir)} && export PATH={path}:$PATH && "
                  f"export CI=1 && {s.cmd}",
                  timeout_s=_step_timeout(cfg), tail=3, label=f"lane-{name or 'at'}-node-{i}")
        if report(res):
            return sync_failed(host, res, s.cmd, f"step 5b, node deps in {where}")
        print(f"node deps: {where}: rc=0 ({s.cmd})")
        if rec:
            live[s.dir] = s.entry()
            if not _save_record(host, rec, live):
                print(f"note: could not record lane {name}'s install in {s.dir} — the next "
                      f"build installs it again")
    return 0


def _save_record(host, name: str, record: dict) -> bool:
    r = host.run(nodedeps.write_record_cmd(name, record), timeout=60)
    if r.returncode:
        print(f"!! step 5b, node deps: could not write lane {name}'s install record "
              f"({(r.stderr or r.stdout or '').strip()}) — nothing installed past this point")
    return r.returncode == 0


def run_setup(cfg, host, lane: str, name: str) -> int:
    """Step 6: `ROPS_LANE_SETUP` in the lane, after its sync. The repo declares it and
    owns its idempotence; rops only runs it, through the same runner as the sync
    (ROPS_ENV exported, the lane's locks held), and says how it ended."""
    cmd = cfg.get("ROPS_LANE_SETUP")
    if not cmd:
        return 0
    path = cfg.get("ROPS_PATH_PREPEND", "$HOME/.local/bin")
    rc = report(run_remote(cfg, host, f"cd {lane} && export PATH={path}:$PATH && {cmd}",
                           timeout_s=_step_timeout(cfg), tail=5, label=f"lane-{name}-setup"))
    if rc:
        print(f"!! setup failed rc={rc} (ROPS_LANE_SETUP: {cmd}) — the lane is synced but "
              f"what the setup provides is not there")
    else:
        print(f"setup: rc=0 (ROPS_LANE_SETUP: {cmd})")
    return rc


def _step_timeout(cfg, work_s: int = 900) -> int:
    """A rebuild step waits on the lane's own locks as long as any lock wait may, and
    then gets its own `work_s`: ssh cut at 900 s while the step still queued read as a
    failed rebuild (rc 124) and left the step running detached."""
    return work_s + (lock_wait(cfg) if cfg is not None else LOCK_WAIT_S)


def _rebuild_cfg(cfg, lane: "str | None" = None):
    """The call's config without its `--lock`/`ROPS_LOCK` names and its cpu seats:
    those are the command's, for the command's life. A rebuild before it queued on them — the suite
    lock another session held — and the command never ran. With `lane`, the remote dir is
    the lane being built: a `lane --name X` from a checkout whose own dir is another ran
    its sync under that dir's `cd`, which failed before the step's `cd` to the lane. The
    lane's name moves with it: the env exported there is the one declared for that lane."""
    for key in ("ROPS_LOCK", "ROPS_CORES", "ROPS_QUEUE_SKIP"):
        if cfg.get(key):
            cfg = cfg.override(key, "", "lane rebuild")
    if lane is not None and cfg.get("ROPS_REMOTE_DIR") != lane:
        cfg = cfg.override("ROPS_REMOTE_DIR", lane, "lane rebuild")
        if lane.startswith(f"{detect.REMOTE_ROOT}/"):
            cfg = cfg.override("ROPS_LANE", posixpath.basename(lane), "lane rebuild")
    return cfg


def wait_cfg(cfg):
    """`_rebuild_cfg` for the wait on the lane dir: no `ROPS_LOCK_ENV` seat either — the
    wait is for this lane's own runs, and a DB another lane's run holds is no reason to
    queue (the wait holds nothing after it returns)."""
    cfg = _rebuild_cfg(cfg)
    return cfg.override("ROPS_LOCK_ENV", "", "lane wait") if cfg.get("ROPS_LOCK_ENV") else cfg


def lane_source(cfg) -> str:
    """How a lane names the tree that built it: this host and this checkout's path."""
    return f"{socket.gethostname()}:{cfg.repo.resolve()}"


def lane_identity(cfg) -> str:
    """This checkout's own id, kept in its git dir (one per worktree): a hostname that
    changes, or a path spelled another way, is still the same tree. "" when unreadable."""
    r = _local(cfg.repo, "rev-parse", "--git-path", "rops-lane-id")
    if r.returncode or not r.stdout.strip():
        return ""
    path = cfg.repo / r.stdout.strip()
    try:
        found = path.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[0-9a-f]{32}", found):
            return found
    except OSError:
        pass
    new = uuid.uuid4().hex
    try:
        path.write_text(new + "\n", encoding="utf-8")
    except OSError:
        return ""
    return new


#: One path segment under ~/rops/ that needs no quoting in the remote commands: letters
#: (any script), digits, `.`, `_`, `+`, `@`, `-`; never `.`/`..`, a leading `.` or `-`.
_LANE_NAME = re.compile(r"^[^\W][\w.+@-]*$")


def _lane_owner(host, name: str) -> "tuple[int, str, str, bool]":
    """(rc of the read, the recorded owner or "" — an empty record is none, the lane
    checkout's HEAD or "" when there is no checkout, whether `~/rops/<name>` exists
    but is no checkout at all)."""
    r = host.run(f"f=~/rops/.lane-src/{name}; L=~/rops/{name}; "
                 f"[ -f \"$f\" ] && printf 'lane-src %s\\n' \"$(cat \"$f\")\"; "
                 f"[ -e \"$L/.git\" ] && printf 'lane-head %s\\n' "
                 f"\"$(git -C \"$L\" rev-parse --short HEAD 2>/dev/null)\"; "
                 f"[ -e \"$L\" ] && [ ! -e \"$L/.git\" ] && echo 'lane-kind not-lane'; true",
                 timeout=60)
    found = {"lane-src": "", "lane-head": "", "lane-kind": ""}
    for line in (r.stdout or "").splitlines():
        key, _, value = line.partition(" ")
        if key in found:
            found[key] = value.strip()
    head = found["lane-head"] or ("unknown" if "lane-head" in (r.stdout or "") else "")
    return r.returncode, found["lane-src"], head, found["lane-kind"] == "not-lane"


def _owned_by(owner: str, here: str, tree_id: str) -> bool:
    """A record is `<host:path>[TAB<id>]`: the id decides when both sides have one, the
    label does otherwise (records written before ids, a checkout whose id is unreadable)."""
    label, _, oid = owner.partition("\t")
    return label == here or bool(oid and tree_id and oid == tree_id)


def _trees_holding(repo, short: str) -> list:
    """Local worktrees whose HEAD's history holds commit `short`."""
    full = _local(repo, "rev-parse", "--verify", "--quiet", f"{short}^{{commit}}").stdout.strip()
    if not full:
        return []
    out = _local(repo, "worktree", "list", "--porcelain").stdout
    held = []
    for block in out.strip().split("\n\n"):
        fields = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
        path, head = fields.get("worktree"), fields.get("HEAD")
        if path and head and _local(repo, "merge-base", "--is-ancestor", full, head).returncode == 0:
            held.append(str(pathlib.Path(path).resolve()))
    return held


def _owner_refusal(name: str, here: str, rc: int, owner: str, lane_head: str,
                   rebind: bool, tree_id: str = "", repo=None) -> "str | None":
    """Why this tree may not rebuild lane `name`, or None. Fail-closed: an owner that
    could not be read (ssh timeout, dropped link) is not an owner that is absent."""
    if rc:
        return (f"could not read lane {name}'s owner (rc={rc}) — nothing pushed or reset; "
                f"retry when the host answers")
    if rebind or (owner and _owned_by(owner, here, tree_id)):
        return None
    if owner:
        label = owner.partition("\t")[0]
        return (f"lane {name} was built from {label}, not from {here} — rebuilding it here "
                f"would reset that tree's lane to this HEAD. Run from "
                f"{label.split(':', 1)[-1]}, pick another --name/--lane, or pass --rebind "
                f"to hand the lane to this tree")
    if lane_head:
        mine = _local(repo, "rev-parse", "--short", "HEAD").stdout.strip() if repo else ""
        held = _trees_holding(repo, lane_head) if repo and lane_head != "unknown" else []
        return (f"lane {name} has a checkout (HEAD {lane_head}) but no recorded owner — it "
                f"was built before lanes recorded one; this tree's HEAD {mine or '?'} ({here}). "
                f"Local worktrees whose history holds {lane_head}: "
                f"{', '.join(held) if held else 'none'}. Rebuild it once with --rebind from "
                f"the tree it belongs to; from any other tree that resets it to this HEAD")
    return None


#: what the plans/ carry takes: the text gates read. Measured 261103: a repo's ignored
#: plans/ held 1.6 GB, 1.4 GB of it png/xml/log from e2e runs nothing on the lane reads.
PLANS_TEXT = ("*.md", "*.json", "*.jsonl", "*.yaml", "*.yml", "*.txt")


def plans_globs(cfg) -> tuple:
    """`PLANS_TEXT` plus `ROPS_PLANS_EXTRA` (globs split on commas or whitespace, e.g.
    `*.py` for a plan's own tools). A glob that takes every file (`*`, `**`) is refused:
    it brings back the media the text list exists to leave behind."""
    extra = tuple(t for t in re.split(r"[,\s]+", cfg.get("ROPS_PLANS_EXTRA") or "") if t)
    wide = [t for t in extra if t.strip("*/") == ""]
    if wide:
        raise UsageError(f"rops: ROPS_PLANS_EXTRA {wide[0]!r} takes every file under plans/ "
                         f"(e2e png/log/xml too); name the suffixes to add, e.g. *.py")
    return PLANS_TEXT + tuple(t for t in extra if t not in PLANS_TEXT)


def carry_plans(cfg) -> bool:
    """`ROPS_CARRY_PLANS`: `on` (default) or `off` (a repo whose lane runs read no plan)."""
    v = (cfg.get("ROPS_CARRY_PLANS") or "on").strip().lower()
    if v not in ("on", "off"):
        raise UsageError(f"rops: ROPS_CARRY_PLANS must be on or off, got {v!r}")
    return v == "on"


def carry_host_plans(cfg, host, lane: str, *, locked: bool = True) -> int:
    """`plans/` lives ONLY in the host tree: a linked worktree has none (the harness
    fences plans/ to the host), so rsync from the worktree carries nothing and the
    gates that read plan files SKIP — which reads exactly like green. Take it from the
    host on every `run --lane`, not only on a rebuild: a plan file added at the same
    HEAD never reached the lane. Whatever the LOCAL worktree itself tracks under plans/,
    the tree rsync already carried (HEAD + local edits) — the host's own copy of a
    tracked path never lands back on top of it (it did, and the lane went dirty).

    `locked=False` (a run that did not rebuild, so holds no lane lock): a dry run
    first, and nothing differing writes nothing; a difference waits on the lane's
    lock as a rebuild does, since a suite running there reads plans/. As with a
    rebuild, the wait ends when no run holds the lane, not with a hold of its own: a
    run admitted between the two can see the copy land. Only `PLANS_TEXT` and the globs
    `ROPS_PLANS_EXTRA` adds travel, and nothing with `ROPS_CARRY_PLANS=off`."""
    if not carry_plans(cfg):
        if locked:
            print("plans/: not carried (ROPS_CARRY_PLANS=off)")
        return 0
    globs = plans_globs(cfg)
    dst = f"{host.name}:{lane.removeprefix('~/')}/"
    common = _local(cfg.repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    host_root = pathlib.Path(common).parent if common else cfg.repo
    plans_src = host_root / "plans"
    if plans_src.is_dir():
        ex = ["--exclude", "__pycache__/", "--exclude", "*.py[cod]"]
        for p in plans_tracked_excludes(cfg.repo):
            ex += ["--exclude", p]
        ex += ["--include", "*/", *(a for t in globs for a in ("--include", t)),
               "--exclude", "*", "--prune-empty-dirs"]
        # no dir times: a lane's checkout touches them, and a dry run would then always differ
        args = ["--omit-dir-times", *ex, str(plans_src) + "/", dst + "plans/"]
        if not locked:
            dry = rsync(host, ["-azn", "--itemize-changes", *args], step="plans/ dry run")
            if dry.returncode:
                print(dry.stderr.strip(), file=sys.stderr)
                return dry.returncode
            if not dry.stdout.strip():
                return 0
            rc = wait_for_dir(wait_cfg(cfg), host, lane)
            if rc:
                return rc
        r = rsync(host, ["-az", *args], step="plans/ from the host checkout")
        if r.returncode:
            print(r.stderr.strip(), file=sys.stderr)
            return r.returncode
    elif not locked:
        return 0
    n_plans = host.out(f"ls {lane}/plans 2>/dev/null | wc -l", timeout=60)
    print(f"plans/: {n_plans} entries on the lane (untracked/ignored plan files copied from the "
          f"host checkout {plans_src}: a linked worktree has none, and the gates read them; "
          f"only {' '.join(globs)} travel — ROPS_PLANS_EXTRA adds more, e.g. *.py)")
    return 0


def _built_record(name: str) -> str:
    return f"~/rops/.lane-src/{name}.built"


def build_cut_short(host, name: str) -> bool:
    """A build removes its record first and writes it last, after the sync and the
    setup: a lane with no record is one whose last build stopped between the two. A host
    that does not answer is not that."""
    rec = _built_record(name)
    return host.out(f"test -e {rec} && echo built || echo none", timeout=60).strip() == "none"


_NO_TREE = "no-tree"


def _lane_manifest_script(cfg) -> str:
    """What a rebuild can destroy, per path (`<blob> <path>`, `D <path>`; NUL-separated):
    every tracked path off HEAD — `reset --hard` reaches all of them, excludes or not —
    and every untracked, unignored path outside the excludes and the kept names, which
    `rsync --delete` would remove. Ignored files (caches, build output) and `plans/` (the
    host checkout's, carried on every run) are left to the rebuild: a kept name
    (`ROPS_LANE_KEEP`) is how an output outlives it."""
    x = _x_of(tuple(fp_excludes_for(cfg.repo)) + tuple(f"/{n}/" for n in keep_names(cfg))
              + PLANS_OVERLAY)
    return (
        "export LC_ALL=C; "
        "git diff HEAD --no-renames --name-only -z --diff-filter=D -- . | "
        "while IFS= read -r -d '' f; do printf 'D %s\\0' \"$f\"; done; "
        "{ git diff HEAD --no-renames --name-only -z --diff-filter=d -- .; "
        f"git ls-files -o --exclude-standard -z {x}; }} | sort -z -u | "
        "while IFS= read -r -d '' f; do "
        "printf '%s %s\\0' \"$(git hash-object -- \"$f\" 2>/dev/null || echo '?')\" \"$f\"; done"
    )


def _state_cmd(lane: str, script: str) -> str:
    """`HEAD <sha>` then the lane's manifest, NUL-separated, base64 (a path need not be
    UTF-8); `no-tree` when there is no work tree to read (an empty answer is a host that
    did not answer)."""
    return (f"cd {lane} 2>/dev/null && git rev-parse --is-inside-work-tree >/dev/null 2>&1 "
            f"|| {{ echo {_NO_TREE}; exit 0; }}; "
            f"{{ printf 'HEAD %s\\0' \"$(git rev-parse HEAD)\"; bash -c {sq(script)}; }} | base64 | tr -d '\\n'")


def _state(text: str) -> "tuple[str, dict] | None":
    try:
        raw = base64.b64decode(text.strip(), validate=True).decode("utf-8", "surrogateescape")
    except ValueError:  # `no-tree`, an empty answer, a record cut short
        return None
    head, _, rest = raw.partition("\0")
    return (head[5:], _manifest(rest)) if head.startswith("HEAD ") else None


def record_built(cfg, host, name: str, lane: str) -> int:
    """Keep the lane as this build left it, for the next build to diff against. Written
    last, after the sync and the setup: what they leave is the build's, not the lane's."""
    rec = _built_record(name)
    r = host.run(f"mkdir -p ~/rops/.lane-src && {{ {_state_cmd(lane, _lane_manifest_script(cfg))}"
                 f"; }} > {rec}.tmp && mv {rec}.tmp {rec}", timeout=120)
    if r.returncode:
        print(f"note: could not record what lane {name} holds ({(r.stderr or r.stdout or '').strip()}"
              f") — the next rebuild reads it against the local tree instead")
    return r.returncode


def record_synced(cfg, host, name: str, lane: str) -> None:
    """After `sync` onto a lane. A path the lane now holds with this tree's bytes — what
    the sync carried, read off the files themselves, excludes and all — is rops' from
    here on; one it holds otherwise keeps its old entry: `sync` without --delete leaves
    a lane-only file in place, and a later rebuild must still name it.

    None stays none (what a cut-short build left is not the lane's own edit). The record
    keeps the HEAD it was made at: a sync never moves the lane's HEAD, and a commit made
    there since is still the next rebuild's to name. A record that cannot be brought
    forward stays as it was — it names more as the lane's than it must, never less."""
    old = _state(host.out(f"cat {_built_record(name)} 2>/dev/null", timeout=60))
    if old is None:
        return
    now = _state(host.out(_state_cmd(lane, _lane_manifest_script(cfg)), timeout=120))
    err = "the lane could not be read after the sync" if now is None else ""
    if now is not None:
        lane_m = now[1]
        mine = _file_blobs(cfg.repo, sorted(p for p, t in lane_m.items() if t != "D"))
        new = {p: t for p, t in lane_m.items() if t == "D" or t == mine.get(p)}
        new.update({p: t for p, t in old[1].items() if p not in new and p in lane_m})
        err = _write_record(host, name, f"HEAD {old[0]}\0" + "".join(
            f"{t} {p}\0" for p, t in sorted(new.items())))
    if err:
        print(f"note: could not record what lane {name} holds ({err}) — the record from "
              f"before this sync stays: a path it carried may read as changed on the lane "
              f"until the next build")


def _write_record(host, name: str, raw: str) -> str:
    """Put a record on the host as a file, never through argv (one argument stops at
    128 KiB, and a lane far from HEAD lists thousands of paths); "" or what failed."""
    rec = _built_record(name)
    with tempfile.NamedTemporaryFile("wb", prefix="rops-built-", delete=False) as f:
        pass
    try:
        pathlib.Path(f.name).write_bytes(base64.b64encode(raw.encode("utf-8", "surrogateescape")))
        r = host.run("mkdir -p ~/rops/.lane-src", timeout=60)
        if r.returncode:
            return (r.stderr or r.stdout or "mkdir failed").strip()
        r = rsync(host, ["-a", f.name, f"{host.name}:{rec.removeprefix('~/')}.tmp"],
                  step="the lane's built record")
        if r.returncode:
            return (r.stderr or f"rsync rc={r.returncode}").strip()
        r = host.run(f"mv {rec}.tmp {rec}", timeout=60)
        return (r.stderr or r.stdout or "mv failed").strip() if r.returncode else ""
    finally:
        pathlib.Path(f.name).unlink(missing_ok=True)


def _file_blobs(repo, paths: "list[str]") -> dict:
    """{path: blob} of the files as they sit in this tree, for the paths that are files
    here — `git hash-object`, the command the lane's manifest hashes with."""
    files = [p for p in paths if (pathlib.Path(repo) / p).is_file()]
    batch = [p for p in files if "\n" not in p]
    out: "dict[str, str]" = {}
    if batch:
        r = subprocess.run(["git", "-C", str(repo), "hash-object", "--stdin-paths"],
                           input="\n".join(batch) + "\n", text=True, errors="surrogateescape",
                           capture_output=True)
        if r.returncode == 0:
            out.update(zip(batch, r.stdout.split()))
    for p in files:
        if p not in out:
            r = subprocess.run(["git", "-C", str(repo), "hash-object", "--", p],
                               text=True, errors="surrogateescape", capture_output=True)
            if r.returncode == 0:
                out[p] = r.stdout.strip()
    return out


def _shown(path: str) -> str:
    """A path as text any terminal takes: bytes that are not UTF-8 as `\\xNN`."""
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


def _local_bytes(cfg) -> "tuple[dict, Callable[[list[str]], dict]] | None":
    """(this tree's manifest, `paths -> {path: blob}` of what this tree would put at each:
    its edit, else HEAD's, else None); None when the local tree could not be read."""
    r = subprocess.run(["bash", "-c", manifest_script(fp_excludes_for(cfg.repo))],
                       cwd=str(cfg.repo), text=True, errors="surrogateescape",
                       capture_output=True)
    if r.returncode:
        return None
    here = _manifest(r.stdout)
    cache: dict = {}

    def blob(paths):
        missing = [p for p in paths if p not in here and p not in cache]
        cache.update(dict.fromkeys(missing))
        cache.update(_blobs_at_head(cfg.repo, missing))
        return {p: (None if here[p] == "D" else here[p]) if p in here else cache.get(p)
                for p in paths}
    return here, blob


def lane_edits(cfg, host, name: str, lane: str, *, kept_when_absent_here: bool = False,
               commits: bool = True) -> "list[str] | None":
    """`path (why)` for each path changed ON the lane since rops last wrote it (a build,
    or a `sync` since) that a rebuild from this tree would destroy, sorted; None when the
    lane could not be read. A HEAD moved there is read against the record still (a
    commit made there is a row of its own). With no record to read against (a lane
    built before records, a build cut short) the lane is read against this tree alone: a
    path the lane holds bytes for that this tree leaves at HEAD (an edit here and an edit
    there cannot be told apart without one). Deleted there is no loss — the rebuild
    brings it back. `commits=False` (a sync, which never moves the lane's HEAD): no row
    for a commit made there, and a record at another HEAD is still read — it says what
    rops wrote at each path, and that a commit since does not change."""
    text = host.out(_state_cmd(lane, _lane_manifest_script(cfg)), timeout=120)
    if text.strip() == _NO_TREE:
        return []
    now = _state(text)
    if now is None:
        return None
    head, lane_m = now
    built = _state(host.out(f"cat {_built_record(name)} 2>/dev/null", timeout=60))
    rows = []
    why = ("changed on the lane since rops last wrote it" if built is not None else
           "on the lane, not in this tree — no record of what rops last wrote there to "
           "read it against")
    if built is not None and built[0] != head and commits:
        # the record still says what rops wrote at each path: read against it, so an
        # edit there to a path edited here too is still named
        n = host.out(f"cd {lane} && git rev-list --count {built[0]}..HEAD 2>/dev/null",
                     timeout=60).strip()
        if n != "0":
            rows.append(f"HEAD ({n or '?'} commit(s) made on the lane since it was built: "
                        f"{built[0][:8]} -> {head[:8]})")
        why = (f"changed on the lane since rops last wrote it — the lane's HEAD moved since "
               f"({built[0][:8]} -> {head[:8]})")
    local = _local_bytes(cfg)
    if local is None:
        return None
    here, blob = local
    cands = sorted(p for p, tag in lane_m.items() if tag != "D" and (
        built[1].get(p) != tag if built is not None else p not in here))
    mine = blob(cands)
    picked = [p for p in cands
              if mine[p] != lane_m[p] and not (kept_when_absent_here and mine[p] is None)]
    edited_here = _edited_here(cfg, here, built, mine, picked)
    rows += [EditRow(f"{_shown(p)} ({why})", p, p in edited_here) for p in picked]
    return rows


def _edited_here(cfg, here: dict, built, mine: dict, paths: "list[str]") -> "set[str]":
    """The `paths` this tree changed too, read off the BYTES on disk, not only git's
    manifest (`here`), which skips a file ignored here (`.git/info/exclude`,
    `core.excludesFile`): a path in `here`, or a file here whose bytes differ from what
    rops last wrote at it (the built record), else from HEAD's blob; HEAD lacking it and
    no record of it, the file being here at all is enough. Fetching over any of them
    would lose this tree's copy."""
    out = {p for p in paths if p in here}
    rest = [p for p in paths if p not in here]
    on_disk = _file_blobs(cfg.repo, rest)
    for p in rest:
        if p not in on_disk:
            if os.path.lexists(pathlib.Path(cfg.repo) / p):  # here, not a hashable file (a dangling link too)
                out.add(p)
            continue
        wrote = built[1].get(p) if built is not None else None
        ref = (None if wrote == "D" else wrote) if wrote is not None else mine[p]
        if on_disk[p] != ref:
            out.add(p)
    return out


class EditRow(str):
    """A `lane_edits` row that names one path (`.path`, as git names it): the refusal
    prints a fetch for it. `.here_too`: this tree changed it as well (edited, untracked,
    deleted, or a file ignored here whose bytes differ from what rops wrote: `_edited_here`)
    -- fetching over it would lose that. A commit row is a plain `str`."""
    path: str
    here_too: bool

    def __new__(cls, text: str, path: str, here_too: bool = False) -> "EditRow":
        row = super().__new__(cls, text)
        row.path, row.here_too = path, here_too
        return row


def _blobs_at_head(repo, paths: "list[str]") -> dict:
    if not paths:
        return {}
    r = subprocess.run(["git", "-C", str(repo), "ls-tree", "-z", "HEAD", "--", *paths],
                       text=True, errors="surrogateescape", capture_output=True)
    out = {}
    for rec in r.stdout.split("\0"):
        meta, _, path = rec.partition("\t")
        if path:
            out[path] = meta.split()[-1]
    return out


_LANE_EDITS = ("refuse", "discard")


def discards_lane_edits(cfg, flag: bool) -> bool:
    mode = (cfg.get("ROPS_LANE_EDITS") or "refuse").strip().lower()
    if mode not in _LANE_EDITS:
        raise UsageError(f"rops: ROPS_LANE_EDITS={mode!r}: refuse or discard")
    return flag or mode == "discard"


def lane_edits_refusal(cfg, host, name: str, lane: str, discard: bool, *,
                       doing: str = "a rebuild from this tree", over: str = "rebuild",
                       kept_when_absent_here: bool = False) -> "str | None":
    """The refusal to print, or None to go ahead (listing what `discard` throws away).
    `over`: what going ahead does (`rebuild`, `sync`); only a rebuild has a --stale-ok
    to offer, and only a rebuild resets a commit made on the lane away."""
    if over not in ("rebuild", "sync"):
        raise ValueError(f"over={over!r}: rebuild or sync")
    rows = lane_edits(cfg, host, name, lane, kept_when_absent_here=kept_when_absent_here,
                      commits=over == "rebuild")
    if rows is None:
        return None if discard else (
            f"could not read what lane {name} holds — nothing pushed or reset; retry when "
            f"the host answers, or pass --discard-lane-edits to {over} without reading it")
    if not rows:
        return None
    shown = "\n".join(f"   {r}" for r in rows[:10]) + (
        f"\n   ... {len(rows) - 10} more" if len(rows) > 10 else "")
    if discard:
        print(f"discarding {len(rows)} path(s) changed on lane {name}:\n{shown}")
        return None
    as_is = " run on the lane as it is with --stale-ok," if over == "rebuild" else ""
    edits = [r for r in rows if isinstance(r, EditRow)]
    at_head = [r.path for r in edits if not r.here_too]
    both = [r.path for r in edits if r.here_too]
    bring = ""
    if at_head:
        bring += ("bring each one here first — it lands at its own path in this tree, which "
                  "leaves it at HEAD, so --yes overwrites nothing of yours:\n" + "\n".join(
                      f"   {c}" for c in fetch_commands(name, at_head, host=host.name)) + "\n!! ")
    if both:
        bring += ("edited on both sides — fetched beside the copy here, never over it; "
                  "compare the two before overwriting yours:\n" + "\n".join(
                      f"   {c}" for c in fetch_commands(name, both, host=host.name,
                                                      beside=pathlib.Path(cfg.repo))) + "\n!! ")
    if not edits:
        bring = (f"bring each one here first (`{PROG} fetch --lane {name} -- <path>...` lands each at its own path, `--to <dest> -- <path>` elsewhere; it "
                 f"will not overwrite a local file without --yes),")
    return (f"lane {name} holds {len(rows)} path(s) changed there that {doing} "
            f"would destroy — nothing pushed or reset:\n{shown}\n!! {bring}{as_is} or pass "
            f"--discard-lane-edits (ROPS_LANE_EDITS=discard) to {over} over them\n!! a file "
            f"only the lane needs can be written outside its synced tree ($TMPDIR/...) and "
            f"fetched by its absolute path (`{PROG} fetch --lane {name} -- /abs/path dest`)")


def _owner_check(cfg, host, name: str, here: str, tree_id: str, rebind: bool) -> "tuple[int, str, str]":
    """`(rc, owner, lane HEAD)`: rc 2 or 3 refuses the build, said here."""
    read_rc, owner, lane_head, not_lane = _lane_owner(host, name)
    if not read_rc and not_lane:
        print(f"!! ~/rops/{name} exists and is not a lane checkout (no .git) — a build "
              f"moves it aside and deletes it; pick another --name/--lane", file=sys.stderr)
        return 2, owner, lane_head
    refusal = _owner_refusal(name, here, read_rc, owner, lane_head, rebind, tree_id, cfg.repo)
    if refusal:
        print("!! " + refusal, file=sys.stderr)
        return 3, owner, lane_head
    return 0, owner, lane_head


def build(cfg, host, name: str, *, no_sync: bool = False, force: bool = False,
          rebind: bool = False, discard_lane_edits: bool = False,
          unless_current: bool = False) -> int:
    """The steps `lane` runs from the CLI, as a callable other verbs can drive
    directly — `run --lane NAME` (R5) rebuilds a lane inline through this SAME
    sequence rather than re-implementing it, so the two never drift apart.

    `unless_current`: a lane another run had while this one waited, and left at this
    tree with its build finished, is not rebuilt -- the reset would have named what that
    run's command wrote there as lane edits and refused.
    """
    bare = cfg.get("ROPS_BARE", "~/rops/di.git")
    if not _LANE_NAME.match(name or "") or name == posixpath.basename(bare.rstrip("/")):
        print(f"!! {name!r} is not a lane name: one segment of letters, digits, '.', '_', "
              f"'+', '@' or '-', not starting with '.' or '-', and not the bare repo's "
              f"name", file=sys.stderr)
        return 2
    lane = f"~/rops/{name}"
    branch = f"lane/{name}"
    _rebuild_cfg(cfg, lane).get("ROPS_ENV")  # an env declared for another lane refuses here
    discard_lane_edits = discards_lane_edits(cfg, discard_lane_edits)
    # 2a. whose lane this is — before waiting on its lock (a build about to be refused
    #     must not wait out ROPS_LOCK_WAIT first) and before the push, which alone
    #     already moves `lane/<name>` under the tree that owns it.
    here, tree_id = lane_source(cfg), lane_identity(cfg)
    rc, owner, lane_head = _owner_check(cfg, host, name, here, tree_id, rebind)
    if rc:
        return rc
    rc = wait_for_dir(wait_cfg(cfg), host, lane)
    if rc:
        return rc
    if waited_for(lane):  # what was read before the wait is another run's lane by now
        rc, owner, lane_head = _owner_check(cfg, host, name, here, tree_id, rebind)
        if rc:
            return rc
    if unless_current and waited_for(lane) and not build_cut_short(host, name) \
            and not tree_mod.check(_rebuild_cfg(cfg, lane), host, rebuilding=True):
        print(f"lane {name}: another run had it while this one waited, and left it at this "
              f"tree — not rebuilt")
        return carry_host_plans(cfg, host, lane)
    # 2b. what the lane holds that this tree does not — before the push moves
    #     `lane/<name>` and the reset throws the lane's own edits away. `wait_for_dir`
    #     waited the lane's runs out but holds nothing: a run started from here on can
    #     still write the lane before the reset (the busy check below names it on a
    #     `lane` call; `run --lane` passes force, and skips it).
    refusal = lane_edits_refusal(cfg, host, name, lane, discard_lane_edits) if lane_head \
        else None
    if refusal:
        print("!! " + refusal, file=sys.stderr)
        return 3

    head = _local(cfg.repo, "rev-parse", "HEAD").stdout.strip()
    if not head:
        print(f"!! {cfg.repo} is not a git tree; lane needs a HEAD to push", file=sys.stderr)
        return 2
    # 5b's plan, before anything moves: a declared dir it refuses refuses here
    node_steps: list = []
    if not no_sync:
        try:
            node_steps, node_note = nodedeps.plan(cfg, lane_excludes(cfg))
        except RuntimeError as e:
            print(f"!! node deps: could not list this tree's lockfiles ({e})", file=sys.stderr)
            return 2
        if node_note:
            print(node_note)

    # 1. bare repo, once. `command -v git` first: "not a git tree" and "no git binary"
    #    are different diagnoses and the second one is a one-line apt away.
    r = host.run(f"command -v git >/dev/null || {{ echo no-git; exit 3; }}; "
                 f"test -d {bare} || git init -q --bare {bare}; echo bare-ok", timeout=60)
    if r.returncode:
        print(f"!! remote: {r.stdout.strip() or r.stderr.strip()}", file=sys.stderr)
        return r.returncode

    # 2. push HEAD. The ssh alias carries port/key from ~/.ssh/config, so the url is
    #    scp-like and relative to the remote home. `--no-verify`: the pre-push hook
    #    (`scripts/local_ci_gates.py`) is the gate for the REAL remote; here it ran the
    #    whole local CI before a single object moved (measured: 325 s, 12K transferred)
    #    and the lane exists precisely so those gates run over there instead.
    url = f"{host.name}:{bare.removeprefix('~/')}"
    t = time.perf_counter()
    r = _local(cfg.repo, "push", "-q", "--force", "--no-verify", url, f"HEAD:refs/heads/{branch}")
    if r.returncode:
        print(r.stderr.strip(), file=sys.stderr)
        return r.returncode
    print(f"push {head[:8]} → {url} {branch} {time.perf_counter() - t:.1f}s")

    # 3. worktree at that commit. Detached on purpose: `reset --hard` later moves HEAD
    #    without caring which branch the checkout thinks it is on.
    # Busy check FIRST. Both paths below mutate the tree under a running process —
    # `mv` aside on the first build, `reset --hard` + rsync --delete afterwards — and
    # pytest does not die from that: it keeps reading through old inodes and prints a
    # summary for a tree that no longer exists, indistinguishable from a valid run
    # (dev5, 260906: a full suite at 30 % inside the lane while `lane` was re-run).
    keep = keep_fragment(keep_names(cfg))
    script = f"""
set -e
L={lane}; B={bare}
LP=$(cd "$L" 2>/dev/null && pwd -P || true)
if [ -n "$LP" ]; then
  BUSY=$(for p in /proc/[0-9]*; do c=$(readlink "$p/cwd" 2>/dev/null) || continue; case "$c" in "$LP"|"$LP"/*) echo "${{p#/proc/}} $(tr '\\0' ' ' < "$p/cmdline" | cut -c1-80)";; esac; done)
  if [ -n "$BUSY" ] && [ "{int(bool(force))}" != "1" ]; then
    echo "!! lane busy — processes with cwd inside $L (pass --force to rebuild anyway):"; echo "$BUSY" | head -8; exit 4
  fi
fi
# the lane changes from here: a build cut short must not leave the last build's record,
# or the next one reads this tree's own synced bytes as lane edits
rm -f {_built_record(name)}
if [ -e "$L/.git" ] && git -C "$L" rev-parse --is-inside-work-tree >/dev/null 2>&1 \\
   && [ "$(git -C "$L" rev-parse --git-common-dir 2>/dev/null | xargs -I{{}} sh -c 'cd {{}} && pwd -P')" = "$(cd $B && pwd -P)" ]; then
  git -C "$L" reset -q --hard {head}
  echo "worktree-reset $L"
else
  if [ -e "$L" ]; then OLD="$L.pre-lane-$(date +%s)"; mv "$L" "$OLD"; echo "moved-aside $OLD"; fi
  git -C "$B" worktree prune
  git -C "$B" worktree add -q --detach "$L" {head}
  if [ -n "$OLD" ]; then
{keep}
    rm -rf "$OLD"
  fi
  echo "worktree-add $L"
fi
git -C "$L" rev-parse --short HEAD
"""
    r = host.run(f"bash -c {sq(script)}", timeout=300)
    print(r.stdout.strip())
    if r.returncode:
        print(r.stderr.strip(), file=sys.stderr)
        return r.returncode
    record = f"{here}\t{tree_id}" if tree_id else here
    if owner != record:
        r = host.run(f"mkdir -p ~/rops/.lane-src && printf '%s\\n' {sq(record)} "
                     f"> ~/rops/.lane-src/{name}", timeout=60)
        if r.returncode:
            print(f"!! could not record {here} as lane {name}'s tree: "
                  f"{(r.stderr or r.stdout or '').strip()}", file=sys.stderr)
            return r.returncode
        was = owner.partition("\t")[0]
        if was != here:
            print(f"lane {name} belongs to {here}" + (f" (was {was})" if was else ""))

    # 4. rsync over the checkout. --delete so files removed locally vanish there; the
    #    excludes are protected (rsync never deletes an excluded path without
    #    --delete-excluded), so the pointer `.git`, the venv and the logs survive.
    dst = f"{host.name}:{lane.removeprefix('~/')}/"
    t = time.perf_counter()
    r = rsync(host, ["-az", "--delete", "--stats", *tree_rsync_args(cfg),
                     str(cfg.repo).rstrip("/") + "/", dst], step="the tree over the lane")
    for line in r.stdout.splitlines():
        if line.startswith(("Number of files:", "Total transferred")):
            print(line)
    print(f"rsync {time.perf_counter() - t:.2f}s rc={r.returncode}")
    if r.returncode:
        print(r.stderr.strip(), file=sys.stderr)
        return r.returncode

    # 4b. `plans/` from the host checkout (`carry_host_plans`).
    rc = carry_host_plans(cfg, host, lane)
    if rc:
        return rc

    # 4c. the index. Step 4 moved bytes; the lane's index still says HEAD.
    mirror = index_mirror_cmd(cfg.repo, lane)
    if mirror:
        add, drop = _staged(cfg.repo)
        ita = _intent_to_add(cfg.repo)
        r = host.run(mirror, timeout=120)
        if r.returncode:
            print(f"!! index mirror failed: {(r.stderr or r.stdout or '').strip()}", file=sys.stderr)
            return r.returncode
        print(f"index: {len(add)} staged add/modify, {len(drop)} staged delete"
              + (f", {len(ita)} intent-to-add" if ita else "") + " mirrored from local")

    # 5. the remote index now describes the same tree the gates would see here.
    dirty = host.out(f"cd {lane} && git status --porcelain | wc -l && git ls-files | wc -l", timeout=120)
    n_dirty, n_tracked = (dirty.split() + ["?", "?"])[:2]
    print(f"remote {lane}: HEAD {head[:8]}, {n_tracked} tracked, {n_dirty} dirty path(s)")
    note = uncommitted_note(cfg.repo)
    if note:
        print(note)

    if not no_sync:
        # `--all-extras` by default: a bare `uv sync` PRUNES what the extras carry
        # (langfuse, and with it urllib3/wrapt), and every `importorskip` on it turns
        # into a SKIP — 22 obs tests went quiet and the run read as "7282 passed, better
        # than baseline" while measuring less (dev5, 260906). The venv is echoed as a
        # count so a narrow and a full sync no longer print the same thing.
        cmd, why = sync_plan(cfg, cfg.repo)
        if cmd is None:
            # Nothing was sent, so there is no venv to count either: a package count
            # over an unsynced venv is a number that reads like evidence.
            print(why)
        else:
            path = cfg.get("ROPS_PATH_PREPEND", "$HOME/.local/bin")
            res = run_remote(_rebuild_cfg(cfg, lane), host,
                             f"cd {lane} && export PATH={path}:$PATH && {cmd}",
                             timeout_s=_step_timeout(cfg), tail=3, label=f"lane-{name}-sync")
            rc = report(res)
            if rc:
                return sync_failed(host, res, cmd)
            rc = repair_editables(_rebuild_cfg(cfg, lane), host, lane, path, cmd)
            if rc:
                return rc
            n_pkg = host.out(f"cd {lane} && export PATH={path}:$PATH && {package_count_cmd(cmd)}",
                             timeout=120)
            print(f"venv: {n_pkg} packages (sync cmd: {cmd})")
        rc = install_node(_rebuild_cfg(cfg, lane), host, lane, name, node_steps)
        if rc:
            return rc

    rc = run_setup(_rebuild_cfg(cfg, lane), host, lane, name)
    if rc:
        return rc
    record_built(cfg, host, name, lane)
    note = envcheck.unmanaged_note(_rebuild_cfg(cfg, lane))
    if note:
        print(f"!! env: {note}")

    if cfg.get("ROPS_REMOTE_DIR") != lane:
        note = lane_note(cfg, name, lane, host.out('printf %s "$HOME"', timeout=30))
        if note:
            print(note)
    return 0
