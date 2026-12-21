"""A lane's node dependencies: one install per lockfile dir of the repo.

Measured: a fresh lane synced Python only (`uv sync`), and `pnpm run typecheck` in a
nested package dir found no `node_modules`; every script on it carried its own install
guard. The lockfile was a pnpm workspace root of its own, under `packages/.../web`, not
at the repo root — so lockfiles are found at any depth, one step per dir that holds one.

What a lockfile installs is one table (`LOCKS`), not code: its command, the marker an
install leaves, the files an install writes beside the lock (the lane's own, never carried
from here), and the runner `detect` names for the repo's scripts. Which dirs:
ROPS_LANE_NODE — unset/`auto` every carried lockfile dir, a tool the host lacks skipped
with a note; `off` none; else a comma-separated list of dirs (`dir` or `dir=command`, `\\,`
for a comma inside the command), each required: holding a lockfile the table knows, carried
by the lane push, its tool on the host.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import posixpath
import subprocess
from dataclasses import dataclass

from hs_family import UsageError
from rops.ropslib.transport import sq
from rops.ropslib.tree import YARN_BERRY_WRITES, uncarried

KEY = "ROPS_LANE_NODE"


@dataclass(frozen=True)
class Lock:
    """One lockfile shape: `name` in a dir (holding `holds` in its text, if set) installs
    with `cmd`; `marker`, relative to the dir, exists once an install there finished;
    `writes`, relative to the dir, is what an install writes beside the lock."""
    name: str
    tool: str
    cmd: str
    marker: str
    holds: str = ""
    writes: tuple = ()

    @property
    def runner(self) -> str:
        """`bun test`/`bun build` are bun's own test runner and bundler, ahead of any
        script of that name: bun, like npm, runs a script through `run`."""
        return self.tool + " run" if self.tool in ("npm", "bun") else self.tool


#: Precedence first: a dir holding two lockfiles installs with the first, and `detect` names
#: the first one's runner. Markers measured (pnpm 10, npm 11). A yarn berry lock is told
#: from a classic one by its text (`__metadata:`), not by a `.yarnrc.yml` it may lack.
LOCKS = (
    Lock("pnpm-lock.yaml", "pnpm", "pnpm install --frozen-lockfile --prefer-offline",
         "node_modules/.modules.yaml"),
    Lock("yarn.lock", "yarn", "yarn install --immutable", ".yarn/install-state.gz",
         holds="__metadata:", writes=YARN_BERRY_WRITES),
    Lock("yarn.lock", "yarn", "yarn install --frozen-lockfile", "node_modules/.yarn-integrity"),
    Lock("bun.lockb", "bun", "bun install --frozen-lockfile", "node_modules"),
    Lock("bun.lock", "bun", "bun install --frozen-lockfile", "node_modules"),
    Lock("package-lock.json", "npm", "npm ci", "node_modules/.package-lock.json"),
    Lock("npm-shrinkwrap.json", "npm", "npm ci", "node_modules/.package-lock.json"),
)
NAMES = tuple(dict.fromkeys(lk.name for lk in LOCKS))


@dataclass(frozen=True)
class Step:
    dir: str
    lock: str
    tool: str
    cmd: str
    marker: str
    sha: str
    required: bool = False

    def entry(self) -> dict:
        return {"lock": self.lock, "sha": self.sha, "cmd": self.cmd}


class Tree:
    """The lockfiles a tree holds and their bytes: the working tree (what a lane push
    carries), or one commit (`rev`, what `run --at` checks out). Raises RuntimeError when
    git cannot answer."""

    def __init__(self, repo, rev: str = "", excludes=()):
        self.repo, self.rev, self.excludes = pathlib.Path(repo), rev, list(excludes)
        if rev:   # ls-tree takes no glob pathspec: the whole tree, read by name
            listed = {p for p in self._git("ls-tree", "-r", "-z", "--name-only", rev).split("\0")
                      if posixpath.basename(p) in NAMES}
        else:
            listed = {p for p in self._git("ls-files", "-z", "-c", "-o", "--exclude-standard", "--",
                                           *(f":(glob)**/{n}" for n in NAMES)).split("\0") if p}
        self.locks = sorted(p for p in listed if rev or (self.repo / p).is_file())

    def _git(self, *argv) -> str:
        r = subprocess.run(["git", "-C", str(self.repo), *argv], capture_output=True, text=True,
                           errors="surrogateescape")
        if r.returncode:
            raise RuntimeError(f"git {argv[0]}: {(r.stderr or '').strip() or r.returncode}")
        return r.stdout

    def read(self, rel: str) -> bytes:
        if not self.rev:
            return (self.repo / rel).read_bytes()
        r = subprocess.run(["git", "-C", str(self.repo), "show", f"{self.rev}:{rel}"], capture_output=True)
        if r.returncode:
            raise RuntimeError(f"git show {self.rev}:{rel}: {r.stderr.decode(errors='replace').strip()}")
        return r.stdout

    def left_out(self, paths) -> set:
        """Of `paths`, those the lane push leaves out (at `rev`: those it would leave out of
        that commit, so a `run --at` installs where a lane would)."""
        if not paths or not self.excludes:
            return set()
        try:
            return set(uncarried(self.repo, paths, self.excludes, self.rev))
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"git ls-files -i: {(e.stderr or '').strip() or e.returncode}") from None

    def lock_in(self, d: str) -> "Lock | None":
        at = {posixpath.basename(p) for p in self.locks if (posixpath.dirname(p) or ".") == d}
        for lk in LOCKS:
            if lk.name in at and (not lk.holds or lk.holds.encode() in self.read(_join(d, lk.name))):
                return lk
        return None

    def dirs(self) -> list[str]:
        """Dirs holding a lockfile the tree declares (tracked, or untracked and not
        ignored) that reach the far side."""
        out = self.left_out(self.locks)
        return sorted({posixpath.dirname(p) or "." for p in self.locks if p not in out})


def _join(d: str, name: str) -> str:
    return name if d == "." else f"{d}/{name}"


def _step(tree: Tree, d: str, lk: Lock, cmd: str = "", required: bool = False) -> Step:
    cmd = cmd or lk.cmd
    tool = next((w for w in cmd.split() if "=" not in w), lk.tool)
    sha = hashlib.sha256(tree.read(_join(d, lk.name))).hexdigest()
    return Step(d, lk.name, tool, cmd, lk.marker, sha, required)


def runner(repo) -> "str | None":
    """The script runner the lockfile at the repo root names (`pnpm`, `npm run`, ...)."""
    root = pathlib.Path(repo)
    for lk in LOCKS:
        f = root / lk.name
        if f.is_file() and (not lk.holds or lk.holds.encode() in f.read_bytes()):
            return lk.runner
    return None


def _declared(spec: str) -> "list[tuple[str, str]]":
    """`dir[=cmd]` items, split at each comma `\\` does not escape."""
    out: list = []
    items = [p.replace("\0", ",").strip() for p in spec.replace("\\,", "\0").split(",")]
    for item in items:
        if not item:
            continue
        d, _, cmd = item.partition("=")
        raw = d.strip()
        norm = posixpath.normpath(raw) if raw else ""
        if not norm or norm.startswith("/") or norm == ".." or norm.startswith("../"):
            raise UsageError(f"rops: {KEY}: {raw!r} is not a dir inside the repo")
        if norm in (x for x, _ in out):
            raise UsageError(f"rops: {KEY}: {norm} is named twice")
        out.append((norm, cmd.strip()))
    if not out:
        raise UsageError(f"rops: {KEY}={spec!r} names no dir (`off` for none, `auto` for every one)")
    return out


def plan(cfg, excludes, rev: str = "") -> "tuple[list[Step], str | None]":
    """(steps, a note to print) for a lane build -- or, with `rev`, for that commit checked
    out whole. Refuses (UsageError) a declared dir holding no lockfile the table knows, or
    one the lane push leaves out; RuntimeError when git cannot list the tree."""
    spec = (cfg.get(KEY) or "auto").strip()
    if spec.lower() == "off":
        return [], f"node deps: skipped ({KEY}=off)"
    tree = Tree(cfg.repo, rev, excludes)
    if spec.lower() == "auto":
        return [_step(tree, d, lk) for d in tree.dirs() for lk in [tree.lock_in(d)] if lk], None
    steps, absent = [], []
    for d, cmd in _declared(spec):
        lk = tree.lock_in(d)
        if lk is None and rev:   # a commit from before the dir: a bisect walks through it
            absent.append(d)
            continue
        if lk is None:
            raise UsageError(f"rops: {KEY}: {d} holds no lockfile rops installs from "
                             f"({', '.join(NAMES)})")
        if tree.left_out([_join(d, lk.name)]):
            raise UsageError(f"rops: {KEY}: the lane push leaves {_join(d, lk.name)} out "
                             f"(an exclude names it), so the lane cannot install from it")
        steps.append(_step(tree, d, lk, cmd, required=True))
    return steps, (f"node deps: {', '.join(absent)} hold(s) no lockfile at {rev[:12]} — skipped"
                   if absent else None)


PROBE_END = "rops-node-probe"


def probe_script(lane: str, path: str, steps) -> str:
    """One line per step, `node <i> <tool|notool> <linked|own> <present|absent>`, then
    PROBE_END (what names the probe); nothing when the lane is not there."""
    lines = [f"cd {lane} 2>/dev/null || exit 0", f"export PATH={path}:$PATH"]
    for i, s in enumerate(steps):
        d = sq(s.dir)
        lines.append(
            f'printf "node %s %s %s %s\\n" {i} '
            f'"$(command -v {sq(s.tool)} >/dev/null 2>&1 && echo tool || echo notool)" '
            f'"$([ -L {d}/node_modules ] && echo linked || echo own)" '
            f'"$([ -e {d}/{sq(s.marker)} ] && echo present || echo absent)"')
    lines.append(f"echo {PROBE_END}")
    return "\n".join(lines)


def read_probe(text: str, n: int) -> "list[tuple[bool, bool, bool]] | None":
    """[(tool on PATH, node_modules is a link, install marker present)] per step, or None
    when any step's row is missing (no answer, or one cut short)."""
    rows: dict = {}
    for ln in (text or "").splitlines():
        parts = ln.split()
        if len(parts) == 5 and parts[0] == "node" and parts[1].isdigit():
            rows[int(parts[1])] = (parts[2] == "tool", parts[3] == "linked", parts[4] == "present")
    return [rows[i] for i in range(n)] if all(i in rows for i in range(n)) else None


def record_path(name: str) -> str:
    return f"~/rops/.lane-src/{name}.deps"


def read_record(text: str) -> dict:
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def unchanged(step: Step, record: dict) -> bool:
    e = record.get(step.dir)
    return isinstance(e, dict) and e.get("sha") == step.sha and e.get("cmd") == step.cmd


def write_record_cmd(name: str, record: dict) -> str:
    import base64
    rec = record_path(name)
    b64 = base64.b64encode(json.dumps(record, sort_keys=True).encode()).decode()
    return (f"mkdir -p ~/rops/.lane-src && printf %s {sq(b64)} | base64 -d > {rec}.tmp "
            f"&& mv {rec}.tmp {rec}")
