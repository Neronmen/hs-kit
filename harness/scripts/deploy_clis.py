"""deploy_clis.py — the deploy-command table, read once for the detector and the docs.

`harness/data/deploy-clis.yaml` classifies every shell command hs:deploy teaches. This
module turns its live rows (deploy / rollback / stop) into stage patterns for
`stage_detector`, and answers whether a line is one of its inert rows.

The patterns are armed only when the gate is on: `HARNESS_DEPLOY_CLI_GATE=on|off` wins,
else the table's own `gate:` (shipped `off`). An unreadable table arms nothing, which
leaves detection exactly as it is without this file.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

TABLE_PATH = Path(__file__).resolve().parents[1] / "data" / "deploy-clis.yaml"
ENV = "HARNESS_DEPLOY_CLI_GATE"
LIVE_VERBS = ("deploy", "rollback", "stop")

_ARG = r"[^\s;&|<>()]"
_WORD_END = r"(?![\w-])"


def load(path=None) -> dict:
    import yaml_io
    data = yaml_io.safe_load(Path(path or TABLE_PATH).read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or not isinstance(data.get("platforms"), dict):
        raise ValueError("deploy-clis: `platforms` must be a mapping")
    return data


def gate_on(table: dict) -> bool:
    env = (os.environ.get(ENV) or "").strip().lower()
    if env in ("on", "off"):
        return env == "on"
    return str(table.get("gate", "off")).strip().lower() == "on"


def _word(w: str) -> str:
    if "*" in w:
        return "".join(_ARG + "*" if part == "*" else re.escape(part)
                       for part in re.split(r"(\*)", w) if part)
    return re.escape(w) + _WORD_END


def row_regex(cmd: str, head: str) -> str:
    """`head` (where a command may start) + the row's tool + its words in order."""
    words = cmd.split()
    tool = re.escape(words[0]) + _WORD_END
    if len(words) == 1:   # the tool with no subcommand: only flags until the command ends
        return head + tool + r"(?:\s+-" + _ARG + r"*)*\s*(?:$|[;&|)\n])"
    gap = r"(?:\s+" + _ARG + r"+)*?\s+"
    return head + tool + "".join(gap + _word(w) for w in words[1:])


def live_rows(table: dict) -> list:
    return [cmd for row in (table.get("platforms") or {}).values() if isinstance(row, dict)
            for verb in LIVE_VERBS for cmd in (row.get(verb) or ())]


def armed_specs(head: str) -> "tuple[list, set]":
    """([("deploy", regex), ...], {tool, ...}) when the gate is on; ([], set()) when it is
    off or the table cannot be read."""
    try:
        table = load()
    except Exception:  # noqa: BLE001 — an unreadable table arms nothing (fail toward today)
        return [], set()
    if not gate_on(table):
        return [], set()
    rows = live_rows(table)
    return ([("deploy", row_regex(cmd, head)) for cmd in rows],
            {cmd.split()[0] for cmd in rows})


def _matches_words(line_words, row_words) -> bool:
    if len(line_words) < len(row_words):
        return False
    import fnmatch
    return all(lw == rw or ("*" in rw and fnmatch.fnmatchcase(lw, rw))
               for lw, rw in zip(line_words, row_words))


def is_inert(line: str, table: dict) -> bool:
    words = line.split()
    return any(_matches_words(words, cmd.split())
               for row in (table.get("platforms") or {}).values() if isinstance(row, dict)
               for cmd in (row.get("inert") or ()))


def example(cmd: str) -> str:
    """A command the row matches, for tests and docs: `*` stands for any text."""
    return cmd.replace("*", "x")
