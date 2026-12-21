"""The language book as packs — one reader, every key checked.

`harness/data/hs-code-languages.yaml` rows become `LanguagePack`s. An unknown key
is an error, not freedom (a mistyped `extentions` would silently read nothing); a
book with no row, two rows owning one suffix, or a row missing its reader or
resolver is broken. The reader and resolver a row names import when first asked
for, so a broken class surfaces where a file of that language is measured.

`enabled(descriptor)` is the set of packs a tree is measured with: the bin packs the
descriptor's `languages:` block names (absent: Python alone), then a `ProjectPack` for
each `adapters:` row naming a `resolver:` (resolved over `lang.resolver_command`).
"""
from __future__ import annotations

import importlib.util
import os
import shlex
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

import re

from types import MappingProxyType

from .base import API_DIFF_DEFAULT, PKGSYNC_DEFAULT, TESTS_CLASSIFY_DEFAULT, CopySpec, Engine, KindImpl, LanguageError, LanguagePack, NpmPackage, VerbImpl, _import
from .. import regex_bound
from .errors import AdapterRefused

#: harness/scripts/codegraph/_core/lang/registry.py -> harness/data/
BOOK = Path(__file__).resolve().parents[4] / "data" / "hs-code-languages.yaml"

_ROW_KEYS = frozenset({"id", "files", "reader", "resolver", "capabilities", "offer", "stamp",
                       "options", "engines", "runners", "checks", "copy", "mutators",
                       "goldens", "verbs", "comments", "defines", "languageservice", "api_diff",
                       "tests_classify", "pkgsync", "workspace_protocol", "kinds", "symbol_uses"})
_COPY_KEYS = frozenset({"manifest", "link", "keep_hidden"})
_ENGINE_KEYS = frozenset({"reader", "requires", "install", "capabilities"})
_REQUIRES_KEYS = frozenset({"python", "node", "npm"})
_NPM_KEYS = frozenset({"name", "version", "integrity", "pin"})
_NODE_FLOOR = re.compile(r">=\d+(\.\d+){0,2}")
#: the seam a test points at a missing wheel; `importlib.util.find_spec` otherwise
find_module = importlib.util.find_spec
_FILES_KEYS = frozenset({"include", "exclude"})
_REF_KEYS = frozenset({"module", "class"})
_VERB_KEY = re.compile(r"[a-z][a-z0-9-]*\.[a-z][a-z0-9-]*")
_VERB_IMPL_KEYS = frozenset({"module", "entry", "engine"})
_KIND_IMPL_KEYS = _VERB_IMPL_KEYS | {"not_applicable"}
_KIND_KEY = re.compile(r"[a-z][a-z0-9_]*")
_LS_LISTS = ("group_options", "jsx_options", "jsx_files", "mock_calls", "output_dirs")
#: `languageservice:` reason books: the keys a verb refuses by, each with its stated reason
_LS_REASONS = {"move_refusals": ("cross_package", "exports_target", "exports_unmapped", "paths_target",
                                  "public_specifier")}
#: `languageservice.build_signals:` what makes a workspace package one that builds: each a
#: glob (or dotted key path) mapped to its reason; an orchestrator file maps to {keys, reason}
_BUILD_SIGNAL_BOOKS = ("scripts", "configs", "manifest_keys")
_BUILD_SIGNAL_ROWS = _BUILD_SIGNAL_BOOKS + ("orchestrators",)
_BUILD_SIGNAL_KEYS = _BUILD_SIGNAL_ROWS + ("own_only", "commands")
#: `build_signals.commands:` how a script's command is read; `tools` rows write one of `_WRITES`
_COMMAND_LISTS = ("wrappers", "script_runners", "command_runners", "dir_changers", "lifecycle")
_COMMAND_KEYS = _COMMAND_LISTS + ("managers", "runners", "tools")
#: a `managers` / `runners` row: its name lists (a `required` one non-empty), its flags
_MANAGER_LISTS, _MANAGER_REQUIRED = ("run", "exec", "each", "all", "select", "cwd", "switches", "options",
                                     "builtins"), ("run", "exec")
_RUNNER_LISTS, _RUNNER_REQUIRED = ("run", "exec", "tasks", "select", "switches", "options", "builtins"), ("run",)
_WRITES = ("none", "own")
#: package.json fields read by their own shapes, never as a `.` entry naming one file
_SHAPED_FIELDS = frozenset({"exports", "bin", "typesVersions", "imports"})
_ORCHESTRATOR_SUFFIXES = (".json", ".yml", ".yaml")
_LS_KEYS = _LS_LISTS + tuple(_LS_REASONS) + ("entry_fields", "build_signals")


def _strings(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) and x for x in v)


def _ref(row: dict, key: str, at: str) -> "tuple[str, str]":
    v = row.get(key)
    if not isinstance(v, dict):
        raise LanguageError("%s: `%s:` must be a mapping {module, class}" % (at, key))
    unknown = sorted(set(v) - _REF_KEYS)
    if unknown:
        raise LanguageError("%s: `%s:` unknown key(s) %s; valid: module, class"
                            % (at, key, ", ".join(unknown)))
    mod, cls = v.get("module"), v.get("class")
    if not (isinstance(mod, str) and mod and isinstance(cls, str) and cls):
        raise LanguageError("%s: `%s:` needs `module:` and `class:`" % (at, key))
    return mod, cls


def _engines(raw: Any, at: str) -> "tuple[Engine, ...]":
    if raw is None:
        return ()
    if not isinstance(raw, dict) or not raw:
        raise LanguageError("%s: `engines:` must be a non-empty mapping of engine name -> "
                            "{reader, requires, install}" % at)
    out = []
    for name, e in raw.items():
        eat = "%s engines.%s" % (at, name)
        if not isinstance(e, dict):
            raise LanguageError("%s must be a mapping {reader, requires, install}" % eat)
        unknown = sorted(set(e) - _ENGINE_KEYS)
        if unknown:
            raise LanguageError("%s: unknown key(s) %s; valid: capabilities, install, reader, "
                                "requires" % (eat, ", ".join(unknown)))
        caps = e.get("capabilities", [])
        if not _strings(caps):
            raise LanguageError("%s: `capabilities:` must be a list of names" % eat)
        req = e.get("requires") or {}
        if not isinstance(req, dict) or set(req) - _REQUIRES_KEYS or not _strings(req.get("python", [])):
            raise LanguageError("%s: `requires:` must be {python: [module, ...], node: '>=X.Y', "
                                "npm: [{name, version, integrity, pin}]}" % eat)
        node = req.get("node", "")
        if not isinstance(node, str) or (node and not _NODE_FLOOR.fullmatch(node)):
            raise LanguageError("%s: `requires.node:` must be a floor like '>=14.17'" % eat)
        npm = _npm(req.get("npm", []), eat)
        install = e.get("install", "")
        if not isinstance(install, str) or (req and not install):
            raise LanguageError("%s: `install:` must be the command that installs what "
                                "`requires:` names" % eat)
        out.append(Engine(str(name), _ref(e, "reader", eat), tuple(req.get("python", [])), install,
                          requires_node=node, requires_npm=npm, capabilities=frozenset(caps)))
    return tuple(out)


def _verbs(raw: Any, at: str, engines: "tuple[Engine, ...]") -> "Mapping[str, VerbImpl]":
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, dict):
        raise LanguageError("%s: `verbs:` must be a mapping of `<domain>.<verb>` -> {} or "
                            "{module, entry, engine}" % at)
    out = {}
    for key, v in raw.items():
        vat = "%s verbs.%s" % (at, key)
        if not isinstance(key, str) or not _VERB_KEY.fullmatch(key):
            raise LanguageError("%s: a key is `<domain>.<verb>` as hs-code spells them, like "
                                "`refactor.move`" % vat)
        if not isinstance(v, dict):
            raise LanguageError("%s: must be a mapping {} or {module, entry, engine}" % vat)
        unknown = sorted(set(v) - _VERB_IMPL_KEYS)
        if unknown:
            raise LanguageError("%s: unknown key(s) %s; valid: engine, entry, module" % (vat, ", ".join(unknown)))
        if not all(isinstance(x, str) and x for x in v.values()):
            raise LanguageError("%s: module, entry and engine are non-empty strings" % vat)
        if "module" in v and "entry" not in v:
            raise LanguageError("%s: a `module:` needs the `entry:` it serves the verb through" % vat)
        if "engine" in v and v["engine"] not in {e.name for e in engines}:
            raise LanguageError("%s: engine %r is not one of this pack's engines (%s)" % (
                vat, v["engine"], ", ".join(e.name for e in engines) or "none"))
        out[key] = VerbImpl(v.get("module"), v.get("entry"), v.get("engine"))
    return MappingProxyType(out)


def _kinds(raw: Any, at: str, engines: "tuple[Engine, ...]") -> "Mapping[str, KindImpl]":
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, dict):
        raise LanguageError("%s: `kinds:` must be a mapping of a rule kind -> {} or "
                            "{module, entry, engine, not_applicable}" % at)
    out = {}
    for key, v in raw.items():
        kat = "%s kinds.%s" % (at, key)
        if not isinstance(key, str) or not _KIND_KEY.fullmatch(key):
            raise LanguageError("%s: a key is a rule kind as `graph rules` spells it, like `file_size`" % kat)
        if not isinstance(v, dict):
            raise LanguageError("%s: must be a mapping {} or {module, entry, engine, not_applicable}" % kat)
        unknown = sorted(set(v) - _KIND_IMPL_KEYS)
        if unknown:
            raise LanguageError("%s: unknown key(s) %s; valid: %s" % (kat, ", ".join(unknown),
                                                                     ", ".join(sorted(_KIND_IMPL_KEYS))))
        refs = {k: x for k, x in v.items() if k != "not_applicable"}
        if not all(isinstance(x, str) and x for x in refs.values()):
            raise LanguageError("%s: module, entry and engine are non-empty strings" % kat)
        if ("module" in v) != ("entry" in v):
            raise LanguageError("%s: `module:` and `entry:` go together" % kat)
        if "engine" in v and "module" not in v:
            raise LanguageError("%s: an `engine:` names what the pack's `module:` parses with" % kat)
        if "engine" in v and v["engine"] not in {e.name for e in engines}:
            raise LanguageError("%s: engine %r is not one of this pack's engines (%s)" % (
                kat, v["engine"], ", ".join(e.name for e in engines) or "none"))
        na = v.get("not_applicable", {})
        if not isinstance(na, dict) or ("not_applicable" in v and not na) or not all(
                isinstance(c, str) and c and isinstance(why, str) and why.strip() for c, why in na.items()):
            raise LanguageError("%s: `not_applicable` maps a cause the kind reports to the reason it "
                                "has no meaning in this language" % kat)
        out[key] = KindImpl(v.get("module"), v.get("entry"), v.get("engine"), MappingProxyType(dict(na)))
    return MappingProxyType(out)


def _symbol_uses(raw: Any, at: str) -> "tuple[str, str] | None":
    if raw is None:
        return None
    if not (isinstance(raw, dict) and set(raw) == {"module", "entry"}
            and all(isinstance(v, str) and v for v in raw.values())):
        raise LanguageError("%s: `symbol_uses:` must be {module, entry}: the context manager "
                            "reading a module's importers (`graph importers --symbol`)" % at)
    return raw["module"], raw["entry"]


def _comments(raw: Any, at: str) -> "Mapping[str, tuple]":
    if raw is None:
        return MappingProxyType({"line": (), "block": ()})
    if not isinstance(raw, dict) or set(raw) - {"line", "block"}:
        raise LanguageError("%s: `comments:` must be {line: [prefix, ...], block: [[open, close], ...]}" % at)
    line, block = raw.get("line", []), raw.get("block", [])
    if not _strings(line):
        raise LanguageError("%s: `comments.line:` must be a list of prefixes" % at)
    if not isinstance(block, list) or not all(_strings(b) and len(b) == 2 for b in block):
        raise LanguageError("%s: `comments.block:` must be a list of [open, close] pairs" % at)
    return MappingProxyType({"line": tuple(line), "block": tuple(tuple(b) for b in block)})


def _defines(raw: Any, at: str) -> "str | None":
    if raw is None:
        return None
    if not isinstance(raw, str) or "{name}" not in raw:
        raise LanguageError("%s: `defines:` must be a regex holding `{name}`, for the name it defines"
                            % at)
    try:
        re.compile(raw.replace("{name}", "x"))
    except re.error as e:
        raise LanguageError("%s: `defines:` is no regular expression: %s" % (at, e)) from None
    return raw


def _languageservice(raw: Any, at: str) -> "Mapping[str, Any]":
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise LanguageError("%s: `languageservice:` must be a mapping of %s" % (at, ", ".join(_LS_KEYS)))
    if set(raw) - set(_LS_KEYS):
        raise LanguageError("%s: `languageservice:` takes only %s, not %s"
                            % (at, ", ".join(_LS_KEYS), ", ".join(sorted(map(str, set(raw) - set(_LS_KEYS))))))
    for k in _LS_LISTS:
        if not _strings(raw.get(k, [])):
            raise LanguageError("%s: `languageservice.%s:` must be a list of names" % (at, k))
    out: "dict[str, Any]" = {k: tuple(raw.get(k, ())) for k in _LS_LISTS}
    for k, keys in _LS_REASONS.items():
        v = raw.get(k, {})
        if not (isinstance(v, dict) and set(v) == (set(keys) if v else set())
                and all(isinstance(x, str) and x.strip() for x in v.values())):
            raise LanguageError("%s: `languageservice.%s:` must map each of %s to its reason"
                                % (at, k, ", ".join(keys)))
        out[k] = MappingProxyType(dict(v))
    v = raw.get("entry_fields", {})
    if not (isinstance(v, dict) and all(isinstance(n, str) and n and isinstance(r, str) and r.strip()
                                        for n, r in v.items())):
        raise LanguageError("%s: `languageservice.entry_fields:` must map each package.json field to its reason" % at)
    if set(v) & _SHAPED_FIELDS:
        raise LanguageError("%s: `languageservice.entry_fields:` %s is read by its own shape, never as one entry file"
                            % (at, ", ".join(sorted(set(v) & _SHAPED_FIELDS))))
    out["entry_fields"] = MappingProxyType(dict(v))
    out["build_signals"] = _build_signals(raw.get("build_signals"), at)
    return MappingProxyType(out)


def _build_signals(raw: Any, at: str) -> "Mapping[str, Any]":
    at = "%s: `languageservice.build_signals" % at
    if raw is None:
        empty: "dict[str, Any]" = {k: MappingProxyType({}) for k in _BUILD_SIGNAL_KEYS + ("builds_when",)}
        return MappingProxyType(dict(empty, commands=_commands(None, at)))
    if not isinstance(raw, dict) or set(raw) - set(_BUILD_SIGNAL_KEYS):
        raise LanguageError("%s:` takes only %s" % (at, ", ".join(_BUILD_SIGNAL_KEYS)))
    reason = lambda v: isinstance(v, str) and bool(v.strip())  # noqa: E731
    out: "dict[str, Any]" = {}
    builds_when: "dict[str, tuple[str, ...]]" = {}
    for k in _BUILD_SIGNAL_BOOKS:
        v = raw.get(k, {})
        if k == "configs" and isinstance(v, dict):
            v = dict(v)
            for n, r in list(v.items()):
                if isinstance(r, dict):
                    if set(r) != {"reason", "builds_when"} or not _strings(r["builds_when"]) or not r["builds_when"]:
                        raise LanguageError("%s.configs:` %s must be a reason, or {reason, builds_when: [regex]}"
                                            % (at, n))
                    for rx in r["builds_when"]:
                        try:
                            regex_bound.compile_bounded(rx)
                        except regex_bound.regex.error as e:
                            raise LanguageError("%s.configs:` %s builds_when %r is no regular expression: %s"
                                                % (at, n, rx, e)) from None
                    builds_when["configs:" + str(n)] = tuple(r["builds_when"])
                    v[n] = r["reason"]
        if not isinstance(v, dict) or not all(isinstance(n, str) and n and reason(r) for n, r in v.items()):
            raise LanguageError("%s.%s:` must map each name to the reason it is a build" % (at, k))
        if k != "configs" and any(not all(v_ for v_ in n.split(".")) for n in v):
            raise LanguageError("%s.%s:` a dotted name has an empty segment" % (at, k))
        if k == "configs" and any("/" in n for n in v):
            raise LanguageError("%s.configs:` names a file at the package root, never a path" % at)
        out[k] = MappingProxyType(dict(v))
    orch = raw.get("orchestrators", {})
    if not isinstance(orch, dict) or not all(
            isinstance(f, str) and "/" not in f and f.endswith(_ORCHESTRATOR_SUFFIXES) and isinstance(e, dict)
            and set(e) == {"keys", "reason"} and _strings(e["keys"]) and e["keys"]
            and all(all(k.split(".")) for k in e["keys"]) and reason(e["reason"]) for f, e in orch.items()):
        raise LanguageError("%s.orchestrators:` must map a %s file at the package root to {keys, reason}"
                            % (at, "/".join(_ORCHESTRATOR_SUFFIXES)))
    out["orchestrators"] = MappingProxyType({f: MappingProxyType({"keys": tuple(e["keys"]), "reason": e["reason"]})
                                             for f, e in orch.items()})
    own = raw.get("own_only", {})
    rows = {"%s:%s" % (b, n) for b in _BUILD_SIGNAL_ROWS for n in out[b]}
    if not isinstance(own, dict) or not all(isinstance(n, str) and n in rows and reason(r) for n, r in own.items()):
        raise LanguageError("%s.own_only:` must map rows of the table (`<book>:<name>`) to the reason none is "
                            "inherited" % at)
    out["own_only"] = MappingProxyType(dict(own))
    out["builds_when"] = MappingProxyType(builds_when)
    out["commands"] = _commands(raw.get("commands"), at)
    return MappingProxyType(out)


def _commands(raw: Any, at: str) -> "Mapping[str, Any]":
    at = "%s.commands" % at
    if raw is None:
        raw = {}
    if not isinstance(raw, dict) or set(raw) - set(_COMMAND_KEYS):
        raise LanguageError("%s:` takes only %s" % (at, ", ".join(_COMMAND_KEYS)))
    out: "dict[str, Any]" = {}
    for k in _COMMAND_LISTS:
        v = raw.get(k, [])
        if not _strings(v) or not all(x.strip() == x and x for x in v):
            raise LanguageError("%s.%s:` must be a list of names" % (at, k))
        out[k] = tuple(v)
    out["managers"] = _command_rows(raw.get("managers", {}), _MANAGER_LISTS, _MANAGER_REQUIRED, {"bare": bool},
                                    "%s.managers" % at, "a package manager")
    out["runners"] = _command_rows(raw.get("runners", {}), _RUNNER_LISTS, _RUNNER_REQUIRED,
                                   {"bare": bool, "scope": str}, "%s.runners" % at, "a task runner")
    tools = raw.get("tools", {})
    if not isinstance(tools, dict) or not all(
            isinstance(n, str) and n and isinstance(e, dict) and set(e) == {"writes", "reason"}
            and e["writes"] in _WRITES and isinstance(e["reason"], str) and e["reason"].strip()
            for n, e in tools.items()):
        raise LanguageError("%s.tools:` must map a tool to {writes: %s, reason}" % (at, "|".join(_WRITES)))
    out["tools"] = MappingProxyType({n: MappingProxyType(dict(e)) for n, e in tools.items()})
    return MappingProxyType(out)


def _command_rows(raw: Any, lists: "Sequence[str]", required: "Sequence[str]", scalars: "Mapping[str, type]",
                  at: str, what: str) -> "Mapping[str, Any]":
    """`{name: {list: (names), scalar: value}}`, each row holding exactly `lists` + `scalars`."""
    keys = set(lists) | set(scalars)
    if not isinstance(raw, dict) or not all(
            isinstance(n, str) and n and isinstance(e, dict) and set(e) == keys
            and all(_strings(e[k]) and all(x.strip() == x and x for x in e[k]) for k in lists)
            and all(e[k] for k in required) and all(isinstance(e[k], t) for k, t in scalars.items())
            for n, e in raw.items()):
        raise LanguageError("%s:` must map %s to {%s} (%s non-empty)"
                            % (at, what, ", ".join(list(lists) + list(scalars)), ", ".join(required)))
    return MappingProxyType({n: MappingProxyType({k: tuple(e[k]) if k in lists else e[k] for k in sorted(keys)})
                             for n, e in raw.items()})


def _api_diff(raw: Any, at: str) -> "Mapping[str, bool]":
    if raw is None:
        return MappingProxyType(dict(API_DIFF_DEFAULT))
    keys = ", ".join(sorted(API_DIFF_DEFAULT))
    if not isinstance(raw, dict) or set(raw) - set(API_DIFF_DEFAULT):
        raise LanguageError("%s: `api_diff:` takes only %s, not %s" % (
            at, keys, ", ".join(sorted(map(str, set(raw) - set(API_DIFF_DEFAULT)))) if isinstance(raw, dict) else raw))
    if not all(isinstance(v, bool) for v in raw.values()):
        raise LanguageError("%s: `api_diff:` values must be true or false (%s)" % (at, keys))
    return MappingProxyType({**API_DIFF_DEFAULT, **raw})


_UNIT_HOMES = ("tests_dir", "unit_dir")


def _tests_classify(raw: Any, at: str) -> "Mapping[str, Any]":
    if raw is None:
        return MappingProxyType(dict(TESTS_CLASSIFY_DEFAULT))
    keys = ", ".join(sorted(TESTS_CLASSIFY_DEFAULT))
    if not isinstance(raw, dict) or set(raw) - set(TESTS_CLASSIFY_DEFAULT):
        raise LanguageError("%s: `tests_classify:` takes only %s, not %s" % (
            at, keys, ", ".join(sorted(map(str, set(raw) - set(TESTS_CLASSIFY_DEFAULT)))) if isinstance(raw, dict) else raw))
    out = {**TESTS_CLASSIFY_DEFAULT, **raw}
    for k in ("io_imports", "live", "helper_globs"):
        if not isinstance(out[k], (list, tuple)) or not all(isinstance(x, str) and x for x in out[k]):
            raise LanguageError("%s: `tests_classify.%s` must be a list of non-empty strings" % (at, k))
        out[k] = tuple(out[k])
    for k, slot in (("marker", None), ("helper_import", "{stem}")):
        if out[k] is None:
            continue
        try:
            groups = re.compile(out[k].replace("{stem}", "x")).groups
        except (re.error, AttributeError, TypeError) as e:
            raise LanguageError("%s: `tests_classify.%s` is not a regex: %s" % (at, k, e)) from None
        if k == "marker" and groups != 1:
            raise LanguageError("%s: `tests_classify.marker` must hold exactly one group (the marker name)" % at)
        if slot and slot not in out[k]:
            raise LanguageError("%s: `tests_classify.%s` must hold %s" % (at, k, slot))
    if out["unit_home"] not in _UNIT_HOMES:
        raise LanguageError("%s: `tests_classify.unit_home` is one of %s" % (at, ", ".join(_UNIT_HOMES)))
    if not isinstance(out["move_command"], str) or not all(x in out["move_command"] for x in ("{src}", "{dst}")):
        raise LanguageError("%s: `tests_classify.move_command` must hold {src} and {dst}" % at)
    return MappingProxyType(out)


def _pkgsync(raw: Any, at: str) -> "Mapping[str, Any]":
    if raw is None:
        return MappingProxyType(dict(PKGSYNC_DEFAULT))
    if not isinstance(raw, dict) or set(raw) - set(PKGSYNC_DEFAULT):
        raise LanguageError("%s: `pkgsync:` takes only %s, not %s" % (
            at, ", ".join(sorted(PKGSYNC_DEFAULT)),
            ", ".join(sorted(map(str, set(raw) - set(PKGSYNC_DEFAULT)))) if isinstance(raw, dict) else raw))
    out = {**PKGSYNC_DEFAULT, **raw}
    na = out["not_applicable"]
    if not isinstance(na, dict) or not all(isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in na.items()):
        raise LanguageError("%s: `pkgsync.not_applicable` maps a law to the reason it has no meaning" % at)
    if not isinstance(out["builtins"], (list, tuple)) or not all(isinstance(x, str) and x for x in out["builtins"]):
        raise LanguageError("%s: `pkgsync.builtins` must be a list of module names" % at)
    if not isinstance(out["implicit_jsx"], bool):
        raise LanguageError("%s: `pkgsync.implicit_jsx` must be true or false" % at)
    return MappingProxyType({"not_applicable": MappingProxyType(dict(na)), "builtins": tuple(out["builtins"]),
                             "implicit_jsx": out["implicit_jsx"]})


def _workspace_protocol(raw: Any, at: str) -> "Mapping[str, str]":
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, dict) or not all(isinstance(k, str) and isinstance(v, str) and v for k, v in raw.items()):
        raise LanguageError("%s: `workspace_protocol:` maps a package manager to the version spec naming a sibling" % at)
    return MappingProxyType(dict(raw))


def _copy(raw: Any, at: str) -> "CopySpec | None":
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise LanguageError("%s: `copy:` must be a mapping {manifest, link, keep_hidden}" % at)
    unknown = sorted(set(raw) - _COPY_KEYS)
    if unknown:
        raise LanguageError("%s: `copy:` unknown key(s) %s; valid: keep_hidden, link, manifest"
                            % (at, ", ".join(unknown)))
    for key in ("manifest", "link"):
        v = raw.get(key)
        if not isinstance(v, str) or not v or "/" in v or v.startswith("."):
            raise LanguageError("%s: `copy.%s:` must be one file or directory name" % (at, key))
    hidden = raw.get("keep_hidden", [])
    if not _strings(hidden) or not all(h.startswith(".") and "/" not in h and h.strip(".") for h in hidden):
        raise LanguageError("%s: `copy.keep_hidden:` must be a list of hidden entry names "
                            "(each starting with `.`)" % at)
    return CopySpec(raw["manifest"], raw["link"], tuple(hidden))


def _npm(raw: Any, at: str) -> "tuple[NpmPackage, ...]":
    if not isinstance(raw, list):
        raise LanguageError("%s: `requires.npm:` must be a list of {name, version, integrity, pin}" % at)
    out = []
    for i, p in enumerate(raw, 1):
        if not isinstance(p, dict) or set(p) != _NPM_KEYS or not all(isinstance(v, str) and v
                                                                    for v in p.values()):
            raise LanguageError("%s: `requires.npm[%d]` must give exactly name, version, integrity "
                                "and pin, each a non-empty string" % (at, i))
        if not p["integrity"].startswith("sha512-"):
            raise LanguageError("%s: `requires.npm[%d].integrity` must be the lockfile's "
                                "`sha512-...` value" % (at, i))
        out.append(NpmPackage(p["name"], p["version"], p["integrity"], p["pin"]))
    return tuple(out)


def _runners_and_checks(row: dict, at: str) -> None:
    """`runners:`, `checks:`, `mutators:` and `goldens:` are owned by `test_runners`,
    `static_checks`, `mutator_specs` and `golden_specs`; each checks every key."""
    import golden_specs
    import mutator_specs
    import static_checks
    import test_runners
    try:
        golden_specs.parse_spec(row.get("goldens"), at)
    except ValueError as e:
        raise LanguageError(str(e)) from None
    try:
        mutator_specs.parse_rows(row.get("mutators"), at, str(row.get("id")))
    except mutator_specs.MutatorError as e:
        raise LanguageError(str(e)) from None
    try:
        test_runners.parse_rows(row.get("runners"), at)
    except test_runners.RunnerError as e:
        raise LanguageError(str(e)) from None
    checks = row.get("checks") or []
    if not isinstance(checks, list):
        raise LanguageError("%s: `checks:` must be a list of check rows" % at)
    try:
        ids = [static_checks.parse_row(c, "%s checks[%d]" % (at, i)).id for i, c in enumerate(checks, 1)]
    except static_checks.CheckSpecError as e:
        raise LanguageError(str(e)) from None
    if len(set(ids)) != len(ids):
        raise LanguageError("%s: `checks:` declares a check id twice" % at)


def parse_rows(raw: Any, where: str) -> "tuple[LanguagePack, ...]":
    if not isinstance(raw, list):
        raise LanguageError("%s: `languages:` must be a list of rows" % where)
    packs: "list[LanguagePack]" = []
    owner: "dict[str, str]" = {}
    for i, r in enumerate(raw, 1):
        at = "%s: languages[%d]" % (where, i)
        if not isinstance(r, dict):
            raise LanguageError("%s must be a mapping" % at)
        rid = r.get("id")
        if not isinstance(rid, str) or not rid:
            raise LanguageError("%s: `id:` must be a non-empty string" % at)
        at = "%s (%s)" % (at, rid)
        unknown = sorted(set(r) - _ROW_KEYS)
        if unknown:
            raise LanguageError("%s: unknown key(s) %s; valid: %s"
                                % (at, ", ".join(unknown), ", ".join(sorted(_ROW_KEYS))))
        files = r.get("files")
        if not isinstance(files, dict):
            raise LanguageError("%s: `files:` must be a mapping {include, exclude}" % at)
        unknown = sorted(set(files) - _FILES_KEYS)
        if unknown:
            raise LanguageError("%s: `files:` unknown key(s) %s; valid: include, exclude"
                                % (at, ", ".join(unknown)))
        inc, exc = files.get("include"), files.get("exclude", [])
        if not _strings(inc) or not inc or not all(Path(g).suffix for g in inc):
            raise LanguageError("%s: `files.include` must be a non-empty list of basename "
                                "globs that end in a suffix, like '*.py'" % at)
        if not isinstance(exc, list) or not all(isinstance(g, str) and g for g in exc):
            raise LanguageError("%s: `files.exclude` must be a list of basename globs" % at)
        caps, stamp, offer = r.get("capabilities", []), r.get("stamp", []), r.get("offer", False)
        options = r.get("options", [])
        if not isinstance(options, list) or not all(isinstance(o, str) and o for o in options):
            raise LanguageError("%s: `options:` must be a list of option names" % at)
        if not isinstance(caps, list) or not all(isinstance(c, str) and c for c in caps):
            raise LanguageError("%s: `capabilities:` must be a list of names" % at)
        if not isinstance(stamp, list) or not all(isinstance(s, str) and s for s in stamp):
            raise LanguageError("%s: `stamp:` must be a list of paths relative to harness/" % at)
        if not isinstance(offer, bool):
            raise LanguageError("%s: `offer:` must be true or false" % at)
        engines = _engines(r.get("engines"), at)
        _runners_and_checks(r, at)
        if ("reader" in r) == bool(engines):
            raise LanguageError("%s: give a `reader:` or `engines:` (one reader per engine), "
                                "not both and not neither" % at)
        if engines and "engine" not in options:
            raise LanguageError("%s: a row with `engines:` must list `engine` in `options:`" % at)
        pack = LanguagePack(id=rid, include=tuple(inc), exclude=tuple(exc),
                            reader_ref=_ref(r, "reader", at) if "reader" in r else None,
                            resolver_ref=_ref(r, "resolver", at),
                            capabilities=frozenset(caps), offer=offer, stamp=tuple(stamp),
                            options=tuple(options), engines=engines, copy=_copy(r.get("copy"), at),
                            verbs=_verbs(r.get("verbs"), at, engines),
                            comments=_comments(r.get("comments"), at), defines=_defines(r.get("defines"), at),
                            languageservice=_languageservice(r.get("languageservice"), at),
                            api_diff=_api_diff(r.get("api_diff"), at),
                            tests_classify=_tests_classify(r.get("tests_classify"), at),
                            pkgsync=_pkgsync(r.get("pkgsync"), at),
                            workspace_protocol=_workspace_protocol(r.get("workspace_protocol"), at),
                            kinds=_kinds(r.get("kinds"), at, engines),
                            symbol_uses=_symbol_uses(r.get("symbol_uses"), at))
        for g, sfx in zip(inc, (Path(g).suffix.lower() for g in inc)):
            if sfx in owner and owner[sfx] != rid:
                raise LanguageError("%s: %s (suffix %s) already belongs to language %r"
                                    % (at, g, sfx, owner[sfx]))
            owner[sfx] = rid
        if any(p.id == rid for p in packs):
            raise LanguageError("%s: language id %r declared twice" % (at, rid))
        packs.append(pack)
    return tuple(packs)


def load(path: Path = BOOK) -> "tuple[LanguagePack, ...]":
    """The bin's packs. A missing, unreadable or row-less book is broken."""
    import yaml_io
    try:
        doc = yaml_io.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml_io.YAMLError) as e:
        raise LanguageError("language book %s unreadable: %s" % (path, e)) from e
    if not isinstance(doc, dict) or doc.get("schema_version") != 1:
        raise LanguageError("language book %s: needs `schema_version: 1` and `languages:`" % path)
    cap = doc.get("guard_backup_max_mb", 64)
    if isinstance(cap, bool) or not isinstance(cap, (int, float)) or cap <= 0:
        raise LanguageError("language book %s: `guard_backup_max_mb:` must be a positive number "
                            "(`dirty_tree_guard`'s cap on the copies it takes)" % path)
    unknown = sorted(set(doc) - {"schema_version", "languages", "guard_backup_max_mb"})
    if unknown:
        raise LanguageError("language book %s: unknown key(s) %s" % (path, ", ".join(unknown)))
    packs = parse_rows(doc.get("languages"), str(path))
    if not packs:
        raise LanguageError("language book %s declares no language: nothing could be read" % path)
    return packs


@lru_cache(maxsize=1)
def packs() -> "tuple[LanguagePack, ...]":
    return load()


def pack(pack_id: str) -> LanguagePack:
    """The book's row for `pack_id`: a pack's own modules read their row by it."""
    for p in packs():
        if p.id == pack_id:
            return p
    raise LanguageError("the language book declares no %r language" % pack_id)


def enabled(descriptor: Any = None) -> "tuple[LanguagePack, ...]":
    """The packs `descriptor`'s tree is measured with, in the book's order: the
    ids its `languages:` names (absent there: Python alone), then the project's own
    languages (`adapters:` rows with a `resolver:`)."""
    want = getattr(descriptor, "languages", None) or {DEFAULT_ID: {}}
    return tuple(p for p in packs() if p.id in want) + project_packs(descriptor)


#: the resolver of every project language, named like a book row's
PROJECT_RESOLVER = ("codegraph._core.lang.resolver_command", "ProjectResolver")


@dataclass(frozen=True)
class ProjectPack(LanguagePack):
    """A language a project declares in `codemap.yaml` `adapters:` with a `resolver:`:
    read by the row's command (the project's adapter rows), resolved by the row's
    resolver command."""

    row: Any = field(default=None, compare=False)

    def resolver(self) -> Any:
        if "resolver" not in self._cache:
            self._cache["resolver"] = _import(self.resolver_ref, "language %r resolver" % self.id)(self.row)
        return self._cache["resolver"]


def project_packs(descriptor: Any) -> "tuple[ProjectPack, ...]":
    """The `ProjectPack` of each `adapters:` row of `descriptor` that names a `resolver:`."""
    return tuple(
        ProjectPack(id=r.id, include=tuple("*" + e for e in r.extensions), exclude=(),
                    reader_ref=None, resolver_ref=PROJECT_RESOLVER,
                    capabilities=frozenset({"snapshot", "where", "importers"}), row=r)
        for r in getattr(descriptor, "adapters", None) or () if getattr(r, "resolver", ()))


def is_project(pack: Any) -> bool:
    """`pack` is a project's own language, read by its `adapters:` command."""
    return isinstance(pack, ProjectPack)


def config_inputs(repo: Path, descriptor: Any) -> "tuple[str, ...]":
    """Every enabled pack's `config_inputs` for `descriptor`'s tree that git can report
    the state of, relative to `repo`: inside the repo, or above it but inside the same
    checkout (`../tsconfig.base.json` of a monorepo's package). A file outside the
    checkout (a tsconfig `extends` climbing out of it) is no part of the dirty scope."""
    import os
    from ..git import GitError, git_text
    try:
        top: "Path | None" = Path(git_text(repo, "rev-parse", "--show-toplevel")).resolve()
    except (GitError, OSError):
        top = None
    here = Path(repo).resolve()
    out = set()
    for x in (x for p in enabled(descriptor) for x in p.config_inputs(repo, descriptor)):
        full = (here / x).resolve()
        if full == here or not (full.is_relative_to(here) or (top is not None and full.is_relative_to(top))):
            continue
        out.add(Path(os.path.relpath(full, here)).as_posix())
    return tuple(sorted(out))


def reader_ref(pack: LanguagePack, descriptor: Any = None,
               repo: "Path | None" = None) -> "tuple[str, str]":
    """The reader `pack` measures `descriptor`'s tree (at `repo`) with: its own, or the
    declared engine's. An engine missing what it needs refuses (`AdapterRefused`,
    exit 3) naming the command that installs it -- never another engine."""
    if pack.reader_ref is not None:
        return pack.reader_ref
    name = engine_name(descriptor, pack.id)
    eng = pack.engine(name)
    if eng is None:
        raise LanguageError("language %r: no engine %r; the book lists: %s"
                            % (pack.id, name, ", ".join(e.name for e in pack.engines)))
    missing = missing_requirements(eng, repo)
    if missing:
        raise AdapterRefused("language %r engine %r needs %s -- install: %s"
                             % (pack.id, eng.name, "; ".join(missing), install_hint(eng)))
    return eng.reader_ref


_PIP = "python3 -m pip install "
_UNSPLITTABLE = re.compile(r"[\s*?\[\]'\"\\]")


def _uv_cache_dirs(env: "Mapping[str, str]") -> "list[Path]":
    home = Path(env.get("HOME") or "~").expanduser()
    out = [Path(env["UV_CACHE_DIR"])] if env.get("UV_CACHE_DIR") else []
    return out + [Path(env.get("XDG_CACHE_HOME") or home / ".cache") / "uv", home / "Library" / "Caches" / "uv"]


def install_hint(eng: Engine, *, executable: "str | None" = None, prefix: "str | None" = None,
                 env: "Mapping[str, str] | None" = None) -> str:
    """`eng.install`, and -- for a pip line -- the same install for the interpreter that
    lacks the wheels (`python3` on PATH may be another one); for a throwaway `uv run`
    environment under uv's cache, which a pip install does not outlive, the `--with`
    arguments its command needs instead."""
    if not eng.install.startswith(_PIP):
        return eng.install
    exe, where = executable or sys.executable, Path(prefix or sys.prefix)
    env = os.environ if env is None else env
    specs = shlex.split(eng.install[len(_PIP):])
    if any(where == c or c in where.parents for c in _uv_cache_dirs(env)):
        withs = " ".join("--with " + shlex.quote(x) for x in specs)
        # the launchers split HARNESS_PYTHON on spaces and glob it, never unquote it: a
        # spec goes in bare, and one that cannot (a space, a glob character) has no line
        bare = None if any(_UNSPLITTABLE.search(x) for x in specs) else " ".join(
            "--with " + x for x in specs)
        given = env.get("HARNESS_PYTHON") or ""
        head, sep, rest = given.partition("uv run ")
        if bare and sep and (not head or head.endswith("/")):
            # uv hands every word after the command to it: the options go right after `uv run`
            return ("%s -- this interpreter (%s) is a throwaway `uv run` environment: set "
                    "HARNESS_PYTHON=%s" % (eng.install, where, shlex.quote("%suv run %s %s" % (head, bare, rest))))
        return ("%s -- this interpreter (%s) is a throwaway `uv run` environment: add %s right "
                "after `uv run` in the command that starts it%s" % (
                    eng.install, where, withs,
                    "; inside HARNESS_PYTHON, which is split on spaces and never unquoted: %s" % bare
                    if bare else ""))
    return "%s -- for this interpreter: %s -m pip install %s" % (
        eng.install, shlex.quote(exe), " ".join(shlex.quote(x) for x in specs))


def missing_modules(eng: Engine) -> "list[str]":
    """The Python modules `eng` needs that this interpreter cannot import."""
    return [m for m in eng.requires_python if find_module(m) is None]


def missing_requirements(eng: Engine, repo: "Path | None" = None) -> "list[str]":
    """What `eng` needs and this machine lacks, one phrase each (empty: it can run)."""
    from . import toolchain
    out = []
    mods = missing_modules(eng)
    if mods:
        out.append("the Python module(s) %s, not installed for %s" % (", ".join(mods), sys.executable))
    if eng.requires_node:
        out += toolchain.node_problems(eng.requires_node, repo)
    for pkg in eng.requires_npm:
        out += toolchain.npm_problems(pkg)
    return out


def runnable_engine(pack: LanguagePack, repo: "Path | None" = None) -> "tuple[Engine | None, list[str]]":
    """The first of `pack`'s engines this machine can run once its pinned npm tools are
    installed (those `hs-code init run --only lang-tools` puts in place), else None and
    one line per engine naming what is missing and its install command."""
    from . import toolchain
    lines = []
    for eng in pack.engines:
        gone = []
        mods = missing_modules(eng)
        if mods:
            gone.append("the Python module(s) %s" % ", ".join(mods))
        if eng.requires_node:
            gone += toolchain.node_problems(eng.requires_node, repo)
        if not gone:
            return eng, []
        lines.append("engine %s: %s -- install: %s" % (eng.name, "; ".join(gone), eng.install or "-"))
    return None, lines


def options_of(descriptor: Any, pack_id: str) -> "dict[str, Any]":
    """What `descriptor` sets under `languages.<pack_id>:` ({} when nothing)."""
    return dict((getattr(descriptor, "languages", None) or {}).get(pack_id) or {})


def engine_name(descriptor: Any, pack_id: str) -> str:
    """The engine `descriptor` declares for `pack_id` (`languages.<id>.engine`). Never a
    default: an engine is chosen by the project, so one that is absent is named."""
    name = options_of(descriptor, pack_id).get("engine")
    if name is None:
        raise LanguageError("languages.%s.engine is not declared -- one is never chosen for you; "
                            "name it in codemap.yaml" % pack_id)
    return str(name)


def verb_impl(pack: LanguagePack, verb: str) -> Any:
    """What serves `verb` (`<domain>.<verb>`) for `pack`: None when the verb's own code
    does (`{}`), else the object its `entry:` names in its `module:` -- imported here, so a
    broken one surfaces where the verb is asked for. A pack not listing `verb` is a
    `LanguageError`."""
    impl = pack.verbs.get(verb)
    if impl is None:
        raise LanguageError("pack %s does not serve %s (hs-code-languages.yaml verbs:)" % (pack.id, verb))
    if impl.module is None:
        return None
    import importlib
    try:
        return getattr(importlib.import_module(impl.module), str(impl.entry))
    except (ImportError, AttributeError) as e:
        raise LanguageError("pack %s verbs.%s: %s.%s does not import: %s"
                            % (pack.id, verb, impl.module, impl.entry, e)) from e


def symbol_uses_of(pack: LanguagePack) -> Any:
    """The entry `pack`'s `symbol_uses:` names (`importer_lines(repo, path, symbol,
    descriptor)`); `LanguageError` when it names none or does not import."""
    if pack.symbol_uses is None:
        raise LanguageError("pack %s names no `symbol_uses:` entry" % pack.id)
    import importlib
    mod, entry = pack.symbol_uses
    try:
        return getattr(importlib.import_module(mod), entry)
    except (ImportError, AttributeError) as e:
        raise LanguageError("pack %s symbol_uses: %s.%s does not import: %s" % (pack.id, mod, entry, e)) from e


def reader_suffixes(module: str, cls: str) -> "frozenset[str]":
    """The suffixes of the bin pack whose engine reads with `module.cls`: a reader's `ext`
    is its pack's `files.include`, one source."""
    found = next((p.suffixes() for p in packs() for e in p.engines if e.reader_ref == (module, cls)), None)
    if not found:
        raise LanguageError("no engine of the language book reads with %s.%s" % (module, cls))
    return frozenset(found)


def capabilities_of(pack: LanguagePack, descriptor: Any) -> "frozenset[str]":
    """What `pack` computes for `descriptor`: its own capabilities and those of the engine
    `descriptor` selects (none for an engine it does not declare)."""
    if not pack.engines:
        return pack.capabilities
    try:
        eng = pack.engine(engine_name(descriptor, pack.id))
    except LanguageError:
        return pack.capabilities
    return pack.capabilities | (eng.capabilities if eng else frozenset())


def pack_for(path: "Path | str", among: "Sequence[LanguagePack]") -> "LanguagePack | None":
    """The pack among `among` owning `path`, or None."""
    return next((p for p in among if p.owns(path)), None)


#: The pack a file no pack owns resolves through: a project's `command:` reader
#: hands back dotted imports, which is this pack's resolution.
DEFAULT_ID = "python"


def default_of(among: "Sequence[LanguagePack]") -> LanguagePack:
    return next((p for p in among if p.id == DEFAULT_ID), among[0])
