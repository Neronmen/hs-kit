"""Where a project's own tool (its vitest, jest, tsc, eslint) runs: in this tree, or on a
remote lane through hs-rops (`hs-code test run|check run --rops [--lane NAME]`). Only the
process moves: the scope, the digests, the verdict and the ledger line stay here.

Here (`Local`)
    `project_tool.find_bin` / `child_env`, the tool a child process of this one.
On a lane (`Lane`)
    Each call is one `hs-rops run --lane L` started from this tree's git top, so hs-rops
    brings the lane to this tree first (HEAD plus every uncommitted file it carries) and
    prints a `tree:` line; the last one must read `== local`. hs-rops checks that before
    it takes the lane's lock, so the script checks it again under the lock: the lane's
    fingerprint (`rops.ropslib.tree.fp_script`, the one hs-rops compares) must equal this
    tree's, else the lane moved in between and nothing is run. What a push never carries
    (the lane's excludes: `.env` at any depth, a credentials file, a kept data dir) is
    outside both fingerprints, so a run whose inputs (the manifest its digest reads)
    hold such a tracked file uncommitted here is refused before anything runs: the lane
    would test HEAD's. On the lane the tool is looked up
    the way `find_bin` looks here (the unit's `node_modules/.bin`, then each parent up to
    the root, never a package manager) and runs under the same installer guards and
    `timeout`. Paths are translated both ways on path boundaries: an argument under this
    git top or the run's scratch directory names the lane's, and what the tool wrote back
    -- stdout, stderr, the files it left in the scratch directory, fetched per call --
    names this tree again. The lane's tree is read before and after the tool (`git
    ls-files -m -o -d --exclude-standard`, each file's blob id): a run that changed it (a
    snapshot written, a declaration emitted) is refused naming the files, as the
    dirty-tree guard refuses it here. A light step (a version, a file list) skips the cpu
    queue; the run itself waits its turn. The lane's scratch is removed by a detached
    hs-rops call (`close`), so no ledger line waits on the lane's lock.
Which lane
    `--lane NAME`, else what `rops_route.lane_name` reads from hs-rops's configuration;
    whether a routed command carries `--rops` at all is `rops_route.remote_args`.
"""
from __future__ import annotations

import json
import math
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Sequence

import hs_family
import process_group
from rops_route import git_top as _top, lane_name

#: what a lane run may wait beyond the tool's own timeout: the cpu queue and the sync
QUEUE_MARGIN_S = 3600
#: the queue's share of it, named to hs-rops: its give-up (rc 75) then still comes back
#: inside the call's `--timeout`, while a wait read off that timeout would leave the tool
#: no time of its own and read 124
QUEUE_WAIT_S = 1800
_CTL = ".hs-exec-"
_PATHCH = r"[\w.\-]"
#: a path starts at a boundary, or right after a `file://` scheme (an ESM stack frame)
_LEFT = r"(?:(?<=file://)|(?<![\w.\-/]))"
#: a remote scratch directory older than this is a run that never cleaned up (killed)
_STALE_MIN = 1440
#: how long the detached clean-up's client stays: the remote `rm` outlives it (measured)
_CLEANUP_WAIT_S = "30"


class LaneError(Exception):
    """The lane did not run the tool on this tree: hs-rops failed, or the lane's tree is
    not this one."""


class LaneMoved(Exception):
    """The tool changed the lane's tree."""

    def __init__(self, lane: str, paths: "list[str]") -> None:
        self.paths = paths
        super().__init__("the run changed the lane %s's tree: %s -- a run proves only the tree "
                         "it started on; gitignore what it writes, or name it in the tool's "
                         "`outputs`" % (lane, ", ".join(paths)))


def add_arguments(sp: Any) -> None:
    sp.add_argument("--rops", action="store_true",
                    help="run the tool on a remote lane through hs-rops; the verdict is read here")
    sp.add_argument("--lane", metavar="NAME",
                    help="the hs-rops lane (implies --rops; default ROPS_LANE, else hs-rops's own)")


def where_for(root: Path, args: Any) -> str:
    """`rops:<lane>` when `args` runs the tool on a lane, else ''."""
    if getattr(args, "rops", False) or getattr(args, "lane", None):
        return "rops:%s" % lane_name(root, getattr(args, "lane", None))
    return ""


def open_for(root: Path, args: Any, inputs: "Callable[[], Mapping[str, str]]",
             scratch: "Optional[Path]" = None, outputs: Iterable[str] = ()) -> "Local | Lane":
    """The executor `args` asks for (`--rops` / `--lane`). `inputs`: the run's input
    manifest (git-top-relative path -> blob id, `harness_checks.input_blobs`), asked once,
    on a lane only; `outputs` relative to `root`."""
    if getattr(args, "rops", False) or getattr(args, "lane", None):
        return Lane(root, lane_name(root, getattr(args, "lane", None)), inputs, scratch, outputs)
    return Local(root)


class Local:
    where = ""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def bin(self, unit: str, name: str) -> str:
        from codegraph._core.lang import project_tool
        return str(project_tool.find_bin(self.root, unit, name))

    def env(self, unit: str) -> "dict[str, str]":
        from codegraph._core.lang import project_tool
        return project_tool.child_env(self.root, unit)

    def run(self, argv: Sequence[str], cwd: Path, env: "Dict[str, str]", timeout: float,
            light: bool = False) -> "subprocess.CompletedProcess":
        return process_group.run(list(argv), cwd=str(cwd), env=env, capture_output=True, text=True,
                                 timeout=timeout)

    def close(self) -> None:
        return None


class _LaneBin(str):
    """A tool looked up on the lane when it runs: `unit`'s `node_modules/.bin` walk."""
    unit: str
    name: str

    def __new__(cls, unit: str, name: str) -> "_LaneBin":
        s = str.__new__(cls, posixpath.join(unit, "node_modules", ".bin", name))
        s.unit, s.name = unit, name
        return s


class Lane:
    def __init__(self, root: Path, lane: str, inputs: "Callable[[], Mapping[str, str]]",
                 scratch: "Optional[Path]" = None, outputs: Iterable[str] = ()) -> None:
        self.root = Path(root).resolve()
        self.top = _top(self.root)
        self.lane = lane
        self.where = "rops:%s" % lane
        self._own = scratch is None
        self.scratch = Path(scratch) if scratch is not None else Path(tempfile.mkdtemp(prefix="hs-exec-"))
        self.remote = "/tmp/hs-exec-%s" % uuid.uuid4().hex[:16]
        under = self._rel(self.root)
        self.outputs = [posixpath.normpath(posixpath.join(under, o)) for o in outputs]
        self.exe = os.environ.get("HARNESS_ROPS_BIN") or str(Path(__file__).resolve().parents[1] / "bin" / "hs-rops")
        self.n = 0
        self._inputs = inputs
        self._carried_checked = False

    # ---------------------------------------------------------------- the seam

    def bin(self, unit: str, name: str) -> str:
        from codegraph._core.lang import project_tool
        project_tool.refuse_pnp(self.root, unit, name)
        return _LaneBin(unit, name)

    def env(self, unit: str) -> "dict[str, str]":
        from codegraph._core.lang import project_tool
        return dict(project_tool.INSTALLER_GUARDS)

    def run(self, argv: Sequence[str], cwd: Path, env: "Dict[str, str]", timeout: float,
            light: bool = False) -> "subprocess.CompletedProcess":
        exe = argv[0]
        if not isinstance(exe, _LaneBin):
            raise ValueError("a lane runs only a tool its bin() named, not %r" % exe)
        if not self._carried_checked:
            self._refuse_uncarried()
            self._carried_checked = True
        n, self.n = self.n, self.n + 1
        fp = self._local_fp()
        out = self._call(self._script(n, exe, argv[1:], Path(cwd), env, timeout, fp), timeout, light, exe.name)
        ctl = self._fetch(n)
        if "stale" in ctl:
            if self._local_fp() != fp:
                raise LaneError("this tree changed while the lane %s was brought to it, so the lane "
                                "holds a later version than the one this run reads -- nothing was run; "
                                "run again once the tree is still" % self.lane)
            raise LaneError("the lane %s moved between hs-rops's tree check and the run (another run "
                            "on it, under its lock): it reads %s, this tree %s -- nothing was run; run "
                            "again" % (self.lane, ctl["stale"].strip() or "?", fp.replace("\n", " ")))
        if "missing" in ctl:
            from codegraph._core.lang import project_tool
            raise hs_family.RefusedError(
                "%s is not installed for %s on the lane %s: no %s there -- install the project's "
                "dependencies on the lane (hs-rops run --lane %s -- <its install command>), then run "
                "again; nothing run" % (exe.name, exe.unit, self.lane, ", ".join(
                    posixpath.join(self._rel(d), exe.name) for d in project_tool.bin_dirs(self.root, exe.unit)),
                    self.lane))
        if "rc" not in ctl:
            raise LaneError("the lane %s ran no tool (no exit status came back): %s" % (self.lane, _tail(out)))
        moved = self._moved(ctl.get("before", ""), ctl.get("after", ""))
        if moved:
            raise LaneMoved(self.lane, moved)
        rc = int(ctl["rc"].strip() or 1)
        if rc == 124:
            raise subprocess.TimeoutExpired(list(argv), timeout)
        if rc == 137:
            raise LaneError("%s was killed on the lane %s (SIGKILL): past the timeout's kill grace, or "
                            "out of memory there" % (exe.name, self.lane))
        return subprocess.CompletedProcess(list(argv), rc, ctl.get("out", ""), ctl.get("err", ""))

    def close(self) -> None:
        # no `--lane`: nothing to rebuild for an `rm` (`--stale-ok`). Detached, never
        # waited on: the call queues on the lane's dir lock behind any run there, and a
        # ledger line must not wait with it. Past its short timeout the client leaves and
        # the `rm` goes on queued over there, so runs in a row hold no ssh client each
        # while the lane is busy. A scratch this misses (the call refused, the host gone)
        # is swept by a later run's script once it is a day old.
        if self.n:
            try:
                # the wait named: one read off a 30 s timeout would give up before the run
                # holding the lane ends, and the `rm` exists to outlive its client
                subprocess.Popen([self.exe, "run", "--stale-ok", "--timeout", _CLEANUP_WAIT_S,
                                  "--lock-wait", str(QUEUE_WAIT_S), "--skip-queue",
                                  "remove a tool run's scratch", "--",
                                  "rm -rf %s %s" % (shlex.quote(self.remote), shlex.quote(self.remote + ".out"))],
                                 cwd=str(self.top), env={**os.environ, "ROPS_LANE": self.lane},
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError:
                pass
        if self._own:
            shutil.rmtree(self.scratch, ignore_errors=True)

    # ---------------------------------------------------------------- this side

    def _rel(self, p: "Path | str") -> str:
        """`p` relative to the git top (the lane mirrors the top, not the project root)."""
        full = Path(p) if os.path.isabs(str(p)) else self.root / p
        return Path(os.path.relpath(os.path.normpath(full), self.top)).as_posix()

    def _local_fp(self) -> str:
        from rops.ropslib import tree
        r = subprocess.run(["bash", "-c", tree.fp_script(tree.fp_excludes_for(self.top))], cwd=str(self.top),
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise LaneError("this tree's fingerprint could not be read: %s" % _tail(r.stderr))
        return r.stdout.rstrip("\n")

    def _refuse_uncarried(self) -> None:
        """A tracked input of this run uncommitted here (edited, staged, deleted) that a
        push leaves out (the lane's excludes) would leave the lane on HEAD's version while
        both fingerprints read equal. An untracked file there is the machine's own, as
        hs-rops reads it (`tree.lane_excludes_for`): a linked `node_modules`, an IDE's
        state, a worktree."""
        from rops.ropslib import tree
        from rops.verbs import lane as lane_verb
        import rops_route
        inputs = dict(self._inputs())
        try:
            # a path is bytes to git: read every one, as `input_blobs` does
            listed = subprocess.run(["git", "-C", str(self.top), "ls-tree", "-r", "-z", "--full-tree", "HEAD"],
                                    capture_output=True, text=True, errors="surrogateescape", check=True).stdout
            head = {rec.split("\t", 1)[1]: rec.split()[2] for rec in listed.split("\0") if "\t" in rec}
            index = set(subprocess.run(["git", "-C", str(self.top), "ls-files", "-z", "-c"],
                                       capture_output=True, text=True, errors="surrogateescape",
                                       check=True).stdout.split("\0"))
            moved = [p for p, b in inputs.items() if head.get(p) != b and (p in head or p in index)]
            left = tree.uncarried(self.top, moved, lane_verb.lane_excludes(rops_route._cfg(self.top)))
        except subprocess.CalledProcessError as e:
            raise LaneError("could not tell which files the lane %s receives: git: %s"
                            % (self.lane, _tail(e.stderr or ""))) from None
        if left:
            raise hs_family.RefusedError(
                "the lane %s never receives %s (hs-rops leaves it out of every push), so a run there "
                "would read HEAD's version of an input this run reads -- commit it, or run here "
                "(without --rops); nothing run"
                % (self.lane, ", ".join(left[:10]) + (" ..." if len(left) > 10 else "")))

    # ---------------------------------------------------------------- the remote side

    def _word(self, a: str) -> str:
        """`a` for the lane's shell: this git top and the scratch directory become `$R`/`$T`."""
        pat = "%s(%s)(?!%s)" % (_LEFT, "|".join(re.escape(x) for x in sorted(
            (str(self.scratch), str(self.top)), key=len, reverse=True)), _PATHCH)
        out = []
        for i, piece in enumerate(re.split(pat, a)):
            if i % 2:
                out.append('"$T"' if piece == str(self.scratch) else '"$R"')
            elif piece:
                out.append(shlex.quote(piece))
        return "".join(out) or "''"

    def _script(self, n: int, exe: _LaneBin, args: Sequence[str], cwd: Path, env: "Dict[str, str]",
                timeout: float, fp: str) -> str:
        from codegraph._core.lang import project_tool
        from rops.ropslib import tree
        f = lambda what: '"$T"/%s%d.%s' % (_CTL, n, what)  # noqa: E731
        # the walk stops at the project root, as `find_bin`'s does; paths are the git top's
        walk = " ".join(shlex.quote(self._rel(d)) for d in project_tool.bin_dirs(self.root, exe.unit))
        here = Path(os.path.relpath(Path(cwd).resolve(), self.root)).as_posix()
        path = ":".join('"$R"/%s' % shlex.quote(self._rel(d)) for d in project_tool.bin_dirs(self.root, here))
        assigns = " ".join("%s=%s" % (k, self._word(v)) for k, v in sorted(env.items()) if k != "PATH")
        name = shlex.quote(exe.name)
        snap = ('(cd "$R" && git ls-files -z -m -o -d --exclude-standard | sort -zu | '
                'while IFS= read -r -d "" p; do if [ -e "$p" ]; then printf "%s\\t%s\\n" "$p" '
                '"$(git hash-object -- "$p")"; else printf "%s\\t-\\n" "$p"; fi; done)')
        out = '"$T".out/%d' % n
        return "; ".join([
            "R=$PWD", "T=%s" % shlex.quote(self.remote), 'mkdir -p "$T" %s' % out,
            "find /tmp -maxdepth 1 -name 'hs-exec-*' -mmin +%d -exec rm -rf {} + 2>/dev/null" % _STALE_MIN,
            'printf "%%s\\n%%s\\n" "$PWD" "$(pwd -P)" > %s/%sroot' % (out, _CTL),
            # hs-rops compared the trees before it took the lane's lock; this runs under it
            # `before` first: what moves after it shows in `after`, what moved before it in F
            "%s > %s" % (snap, f("before")),
            'F=$(bash -c %s)' % shlex.quote(tree.fp_script(tree.fp_excludes_for(self.top))),
            'if [ "$F" != %s ]; then printf "%%s" "$F" > %s; else X=; ' % (shlex.quote(fp), f("stale"))
            + 'for d in %s; do if [ -x "$R/$d/"%s ]; then X="$R/$d/"%s; break; fi; done; ' % (walk, name, name)
            + 'if [ -z "$X" ]; then : > %s; else : > %s; (cd "$R"/%s && env %s PATH=%s:"$PATH" '
              'timeout -k 10 %d "$X" %s > %s 2> %s; echo $? > %s); fi; '
            % (f("missing"), f("start"), shlex.quote(self._rel(cwd)), assigns, path,
               max(1, int(math.ceil(timeout))), " ".join(self._word(a) for a in args), f("out"), f("err"), f("rc"))
            + "%s > %s; " % (snap, f("after"))
            + '(cd "$T" && find . -type f -newer %s ! -name %s -print0 | xargs -0 -r cp --parents -t %s); '
            % (f("start"), shlex.quote(_CTL + "*"), out)
            + "fi",
            'cp "$T"/%s%d.* %s/ 2>/dev/null; true' % (_CTL, n, out),
        ])

    def _call(self, script: str, timeout: float, light: bool, what: str) -> str:
        argv = [self.exe, "run", "--lane", self.lane, "--timeout", str(int(timeout) + QUEUE_MARGIN_S),
                "--lock-wait", str(QUEUE_WAIT_S), "--label", "hs-code"]
        if light:
            argv += ["--skip-queue", "a short %s step, one process" % what]
        argv += ["--", "bash -c %s" % shlex.quote(script)]
        try:
            r = process_group.run(argv, cwd=str(self.top), capture_output=True, text=True,
                                  timeout=timeout + QUEUE_MARGIN_S + 120)
        except subprocess.TimeoutExpired:
            raise LaneError("hs-rops on the lane %s did not return in %gs" % (self.lane, timeout + QUEUE_MARGIN_S))
        except OSError as e:
            raise LaneError("hs-rops could not be started (%s): %s" % (self.exe, e))
        output = ""
        import text_lines
        for line in text_lines.lines(r.stdout):
            try:
                doc = json.loads(line)
            except ValueError:
                continue
            if isinstance(doc, dict) and doc.get("cli") == "hs-rops":
                output = str(doc.get("output") or "")
                break
        if r.returncode != 0 and "is not a lane checkout" in output + r.stderr:
            raise LaneError("~/rops/%s on the host is a plain directory, not a lane (a `sync` dir "
                            "ROPS_REMOTE_DIR may name): a tool run needs a lane checkout -- set "
                            "ROPS_LANE (or pass --lane NAME) to a name no sync dir uses" % self.lane)
        if r.returncode != 0:
            raise LaneError("hs-rops run on the lane %s did not complete (rc %d): %s"
                            % (self.lane, r.returncode, _tail(output + "\n" + r.stderr)))
        trees = re.findall(r"^tree: .*$", output, re.M)
        if not trees or "== local" not in trees[-1]:
            raise LaneError("the lane %s does not mirror this tree, so its run proves another one: %s"
                            % (self.lane, trees[-1] if trees else "hs-rops printed no `tree:` line"))
        return output

    def _fetch(self, n: int) -> "dict[str, str]":
        """Bring call `n`'s files back: its control files as text (by `<what>`), the files
        the tool wrote into the scratch directory, with the lane's paths made local."""
        stage = Path(tempfile.mkdtemp(prefix="hs-exec-fetch-"))
        try:
            r = process_group.run([self.exe, "fetch", "--lane", self.lane, "%s.out/%d/" % (self.remote, n),
                                   str(stage), "--yes"], cwd=str(self.top), capture_output=True, text=True,
                                  timeout=900)
            if r.returncode != 0:
                raise LaneError("could not fetch the run's files from the lane %s (rc %d): %s"
                                % (self.lane, r.returncode, _tail(r.stdout + "\n" + r.stderr)))
            roots = [x for x in _read(stage / (_CTL + "root")).splitlines() if x.strip()]
            mine = "%s%d." % (_CTL, n)
            ctl: "dict[str, str]" = {}
            for p in sorted(stage.rglob("*")):
                if not p.is_file():
                    continue
                rel = p.relative_to(stage)
                if rel.name.startswith(_CTL) and len(rel.parts) == 1:
                    if rel.name.startswith(mine):
                        ctl[rel.name[len(mine):]] = self._back(_read(p), roots)
                    continue
                dest = self.scratch / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                raw = p.read_bytes()
                try:
                    dest.write_text(self._back(raw.decode("utf-8"), roots), encoding="utf-8")
                except UnicodeDecodeError:
                    dest.write_bytes(raw)
            return ctl
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    def _back(self, text: str, roots: "list[str]") -> str:
        """The lane's scratch and root, as this side names them."""
        pairs = [(self.remote, str(self.scratch))] + [(r, str(self.top)) for r in roots]
        for remote, local in sorted(pairs, key=lambda x: len(x[0]), reverse=True):
            text = re.sub(_LEFT + re.escape(remote) + "(?!%s)" % _PATHCH, lambda _m: local, text)
        return text

    def _moved(self, before: str, after: str) -> "list[str]":
        def table(text: str) -> "dict[str, str]":
            return dict(line.split("\t", 1) for line in text.splitlines() if "\t" in line)
        b, a = table(before), table(after)
        return sorted(p for p in set(b) | set(a) if b.get(p) != a.get(p)
                      and not any(p == o or p.startswith(o + "/") for o in self.outputs))


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _tail(text: str, n: int = 12) -> str:
    return " | ".join(x for x in text.strip().splitlines()[-n:] if x.strip())
