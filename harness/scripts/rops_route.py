"""Whether a harness-run project tool (`hs-code test run|check run`) runs here or on an
hs-rops lane, and which lane: hs-rops's own configuration decides, read as hs-rops reads
it (`rops.ropslib.config.load`: the main checkout's `.rops.env` under a linked
worktree's, then the environment). A host (`ROPS_HOST`) makes `remote_args` hand every
routed command `--rops`, unless `ROPS_HS_CODE=local` keeps the tools here (a host kept
for benchmarks only). The lane is the one given, else `ROPS_LANE`, else the one
`ROPS_REMOTE_DIR` names, else hs-rops's own default (`detect.tree_name`). Kept apart
from `tool_exec` (the executor, which reads the code map's tool lookup) so a command
router imports no codegraph."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Optional


def git_top(root: Path) -> Path:
    r = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(r.stdout.strip()).resolve() if r.returncode == 0 and r.stdout.strip() else Path(root).resolve()


def _cfg(root: Path) -> Any:
    from rops.ropslib import config
    return config.load(git_top(root), detect=False)


def configured(root: Path) -> bool:
    """Whether harness-run tools of `root` run on an hs-rops host."""
    cfg = _cfg(root)
    return bool(cfg.get("ROPS_HOST")) and cfg.get("ROPS_HS_CODE", "remote").strip().lower() != "local"


def remote_args(root: Path) -> "list[str]":
    """What a routed `hs-code test run` / `check run` command carries for `root`."""
    return ["--rops"] if configured(root) else []


def lane_name(root: Path, given: "Optional[str]" = None) -> str:
    """`given`, else `ROPS_LANE`, else the lane `ROPS_REMOTE_DIR` names (`~/rops/<name>`,
    as hs-rops reads it), else this tree's own (`detect.tree_name`)."""
    if given:
        return given
    from rops.ropslib import detect
    cfg = _cfg(root)
    if cfg.get("ROPS_LANE"):
        return cfg.get("ROPS_LANE")
    rd = (cfg.get("ROPS_REMOTE_DIR") or "").rstrip("/")
    if rd.startswith(detect.REMOTE_ROOT + "/") and "/" not in rd[len(detect.REMOTE_ROOT) + 1:]:
        return rd[len(detect.REMOTE_ROOT) + 1:]
    return detect.tree_name(cfg.repo)
