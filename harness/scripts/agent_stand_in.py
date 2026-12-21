"""agent_stand_in.py — run an hs agent in a session that never loaded it.

A Claude Code session can lose the hs plugin's agent types (measured: a session
resumed from a compaction summary lists only the built-in agents, and
`subagent_type='hs:code-reviewer'` is refused as unknown), while the definitions sit
intact on disk. The stand-in is the general-purpose agent given that definition:

    subagent_type='general-purpose', model=<the agent's model>, prompt=
        hs-stand-in: <name>
        <the whole body of harness/plugins/hs/agents/<name>.md, after its frontmatter>
        <the task>

A spawn of that shape is read as `hs:<name>` where the harness asks which agent ran:
the model bound (`model_guard`; an agent with no bound of its own leaves the
catch-all's) and the spawn ledger the cook attestation reads. The
definition is what makes it that agent, so the body must be there whole -- whitespace
may be rewrapped, nothing cut; a spawn that only names the agent stays a
general-purpose one under the catch-all's own bound. It carries the agent's text, not
its tool list: the general-purpose agent keeps every tool.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional

MARKER = "hs-stand-in:"
_CATCH_ALL = "general-purpose"
_AGENTS = Path(__file__).resolve().parents[1] / "plugins" / "hs" / "agents"
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _name(agent: str) -> Optional[str]:
    name = agent.strip()
    name = name[3:] if name.startswith("hs:") else name
    return name if _NAME.match(name) else None


def definition(agent: str) -> "Optional[tuple[str, str, Path]]":
    """(model, body, file) of an hs agent, or None when there is no such agent."""
    name = _name(agent)
    path = _AGENTS / ("%s.md" % name) if name else None
    if path is None or not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n") or "\n---\n" not in text[4:]:
        return None
    head, body = text[4:].split("\n---\n", 1)
    m = re.search(r"^model:\s*(\S+)\s*$", head, re.M)
    return (m.group(1) if m else ""), body, path


def _squash(text: str) -> str:
    return " ".join(text.split())


def untyped_is_catch_all(data: Any) -> bool:
    """An Agent/Task call naming no type starts Claude Code's general-purpose agent. A
    runtime the dispatcher translates (`hs_runtime`) sends its own spawn tool as Task
    too, and what that one starts is not this runtime's fact."""
    return (isinstance(data, dict) and not data.get("hs_runtime")
            and data.get("tool_name") in ("Agent", "Task"))


def stood_in(tool_input: Any, untyped: bool = True) -> Optional[str]:
    """`hs:<name>` when this spawn input is a stand-in for that agent, else None.
    `untyped`: whether a spawn naming no type is the catch-all (`untyped_is_catch_all`)."""
    if not isinstance(tool_input, dict):
        return None
    kind = tool_input.get("subagent_type") or tool_input.get("agent_type")
    if kind in (None, ""):
        if not untyped:
            return None
    elif str(kind).strip().lower() != _CATCH_ALL:
        return None
    prompt = tool_input.get("prompt")
    if not isinstance(prompt, str):
        return None
    first, _, rest = prompt.lstrip().partition("\n")
    if not first.startswith(MARKER):
        return None
    found = definition(first[len(MARKER):])
    if found is None or not _squash(found[1]) or _squash(found[1]) not in _squash(rest):
        return None
    return "hs:%s" % _name(first[len(MARKER):])


def short_of(tool_input: Any, untyped: bool = True) -> Optional[str]:
    """Why a spawn that would stand in for an agent once it carried that agent's whole
    definition does not, else None: the body after the marker is missing or cut."""
    if not isinstance(tool_input, dict) or not isinstance(tool_input.get("prompt"), str):
        return None
    first = tool_input["prompt"].lstrip().partition("\n")[0].strip()
    found = definition(first[len(MARKER):]) if first.startswith(MARKER) else None
    if found is None or stood_in(tool_input, untyped):
        return None
    if not stood_in(dict(tool_input, prompt="%s\n%s" % (first, found[1])), untyped):
        return None
    return ("This spawn opens with `%s` but does not carry the whole body of %s after its "
            "frontmatter (whitespace may be rewrapped, nothing cut), so it is held to the "
            "catch-all's bound. Paste that whole body after the first line and re-spawn: a "
            "stand-in needs no override." % (first, found[2]))


def fallback(subagent_type: str) -> "Optional[dict[str, str]]":
    """How to spawn a stand-in for `subagent_type`, or None when it is no hs agent."""
    if not isinstance(subagent_type, str) or not subagent_type.startswith("hs:"):
        return None
    found = definition(subagent_type)
    if found is None:
        return None
    model, _body, path = found
    name = _name(subagent_type)
    first = "%s %s" % (MARKER, name)
    return {
        "agent": "hs:%s" % name, "subagent_type": _CATCH_ALL, "model": model,
        "file": str(path), "first_line": first,
        "how": ("If Task refuses subagent_type='hs:%s' as unknown (this session did not load "
                "the hs plugin's agents; restarting Claude Code loads them), spawn "
                "subagent_type='%s'%s with a prompt that opens with the line `%s`, then the "
                "whole body of %s after its frontmatter, then the task. The harness reads that "
                "spawn as hs:%s for its model bound and its spawn record; it keeps every tool."
                % (name, _CATCH_ALL, (", model='%s'" % model) if model else "", first, path,
                   name)),
    }
