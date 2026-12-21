"""Where a refactor may write: a path inside the repo reached through no symlink.

A tree's own listing (`git ls-files`) holds symlinks, and `open(repo / rel, "w")` follows
one -- a tracked `link.ts -> ../outside/x.ts` had its target rewritten while `git status`
stayed clean. Every path is checked before the first write, so a refusal writes nothing.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Iterable, List, Mapping


class WriteRefused(Exception):
    """A path the refactor would write is outside the repo or reached through a symlink."""


def blocked(repo: Path, paths: "Iterable[str]", new: "Iterable[str]" = ()) -> "List[Dict[str, str]]":
    """`[{path, why}]` for each path that may not be written; `[]` when all may. Read as
    written (`..` folded by the letter), then each step checked: a symlink anywhere on the
    way -- inside the repo or not -- is where a write would leave the path it names. A path
    in `new` must not exist yet (a dangling symlink exists)."""
    root = Path(repo).resolve()
    fresh = set(new)
    out = []
    for rel in sorted(set(paths) | fresh):
        lexical = Path(os.path.normpath(root / rel))
        try:
            parts = lexical.relative_to(root).parts
        except ValueError:
            out.append({"path": rel, "why": "outside the repo: nothing is written"})
            continue
        if rel in fresh and os.path.lexists(lexical):
            out.append({"path": rel, "why": "already exists: nothing is written"})
            continue
        at = root
        for part in parts:
            at = at / part
            if at.is_symlink():
                where = at.relative_to(root).as_posix()
                out.append({"path": rel, "why": ("a symlink" if at == lexical else "reached through the symlink "
                                                 + where) + ": nothing is written"})
                break
    return out


def write_all(repo: Path, files: "Mapping[str, str]") -> "List[str]":
    """Write every `{rel: text}` (newlines as given), or none when any path is blocked. Each
    is written at the path `blocked` checked (`..` folded first, never after a symlink); an
    error midway puts back what was written and re-raises."""
    bad = blocked(repo, files)
    if bad:
        raise WriteRefused("; ".join("%s: %s" % (b["path"], b["why"]) for b in bad))
    root = Path(repo).resolve()
    done: "List[tuple]" = []
    try:
        for rel, text in sorted(files.items()):
            at = Path(os.path.normpath(root / rel))
            made = [d for d in reversed(at.parents) if not d.exists()]
            before = at.read_bytes() if at.exists() else None
            done.append((at, before, made))
            at.parent.mkdir(parents=True, exist_ok=True)
            with open(at, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
    except BaseException:
        for at, before, made in reversed(done):
            try:
                if before is None:
                    at.unlink(missing_ok=True)
                    for d in reversed(made):
                        d.rmdir()
                else:
                    at.write_bytes(before)
            except OSError:
                pass
        raise
    return sorted(files)
