"""The closed React table both TypeScript engines read: what makes a symbol a component
or a hook, and its props.

`react_rules.json`, one column per engine for every concept -- the tree-sitter node types
and the TypeScript compiler's `SyntaxKind` names of the same thing -- so the two engines
answer alike. `not_taken` lists what is deliberately left out (`||`, `??`, a sequence,
`createElement`, an identifier, `satisfies`, `!`, an array): eslint's `isJSXValue` takes
some of them, and adding one to ONE engine "to match eslint" is how the engines would
come apart. `NOT_TAKEN` below says what each is called in each grammar; `load()` refuses
a table where any of them reaches a column.

    load()            the shipped table, checked once per process
    validate(doc, w)  the same checks on any dict; LanguageError names the key
    pairs(d)          a fact dict -> the `SymbolInfo.react` tuple, in its one key order
    column(engine)    the table as one engine reads it (what the Node bridge is sent)

A node in a column written `type:operator` (`binary_expression:&&`) matches that type
with that operator token only: tree-sitter shares one node for `&&`, `||` and `+`.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..base import LanguageError

RULES = Path(__file__).resolve().parent / "react_rules.json"
ENGINES = ("tree-sitter", "typescript")
CONCEPTS = ("jsx_value", "paren", "ternary", "and_right", "as", "fn_boundary", "function_value",
            "type_reference", "this_param", "blocking_problem")
_PATTERNS = ("component_name", "hook_name", "component_bases", "fc_types")
_KEYS = frozenset(("version", "default_name", "wrapper_names", "forward_ref_props_arg", "concepts",
                   "not_taken") + _PATTERNS)
NOT_TAKEN = {
    "||": {"tree-sitter": "binary_expression:||", "typescript": "BinaryExpression:BarBarToken"},
    "??": {"tree-sitter": "binary_expression:??",
           "typescript": "BinaryExpression:QuestionQuestionToken"},
    "sequence": {"tree-sitter": "sequence_expression", "typescript": "BinaryExpression:CommaToken"},
    "createElement": {"tree-sitter": "call_expression", "typescript": "CallExpression"},
    "identifier": {"tree-sitter": "identifier", "typescript": "Identifier"},
    "satisfies": {"tree-sitter": "satisfies_expression", "typescript": "SatisfiesExpression"},
    "non_null": {"tree-sitter": "non_null_expression", "typescript": "NonNullExpression"},
    "array": {"tree-sitter": "array", "typescript": "ArrayLiteralExpression"},
}
#: the one order a fact's keys take, whichever engine computed it
ORDER = ("role", "props", "props_inline", "keys", "rest")


def _names(v: Any) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(x, str) and x for x in v)


def validate(doc: Any, where: str) -> dict:
    """`doc` when it is a well-formed table; LanguageError naming the first bad key."""
    if not isinstance(doc, dict):
        raise LanguageError("%s: the React table must be a mapping" % where)
    extra, missing = set(doc) - _KEYS, _KEYS - set(doc)
    if extra or missing:
        raise LanguageError("%s: React table keys: unknown %s, missing %s"
                            % (where, sorted(extra), sorted(missing)))
    for key in _PATTERNS:
        try:
            re.compile(doc[key])
        except (re.error, TypeError) as e:
            raise LanguageError("%s: %s is not a regular expression (%s)" % (where, key, e)) from None
    if not isinstance(doc["default_name"], str) or not doc["default_name"]:
        raise LanguageError("%s: default_name must be a name" % where)
    if not _names(doc["wrapper_names"]):
        raise LanguageError("%s: wrapper_names must be a list of names" % where)
    if type(doc["forward_ref_props_arg"]) is not int or doc["forward_ref_props_arg"] < 0:
        raise LanguageError("%s: forward_ref_props_arg must be a type-argument index" % where)
    if doc["not_taken"] != list(NOT_TAKEN):
        raise LanguageError("%s: not_taken must list %s" % (where, list(NOT_TAKEN)))
    concepts = doc["concepts"]
    if not isinstance(concepts, dict) or set(concepts) != set(CONCEPTS):
        got = set(concepts) if isinstance(concepts, dict) else set()
        raise LanguageError("%s: concepts: unknown %s, missing %s"
                            % (where, sorted(got - set(CONCEPTS)), sorted(set(CONCEPTS) - got)))
    for name in CONCEPTS:
        cols = concepts[name]
        for engine in ENGINES:
            if not isinstance(cols, dict) or not _names(cols.get(engine)):
                raise LanguageError("%s: concepts.%s.%s must be a non-empty list of node names"
                                    % (where, name, engine))
            for token, by_engine in NOT_TAKEN.items():
                if by_engine[engine] in cols[engine]:
                    raise LanguageError("%s: concepts.%s.%s holds %r, which is %s -- on the "
                                        "not_taken list" % (where, name, engine, by_engine[engine],
                                                            token))
        if set(cols) - set(ENGINES):
            raise LanguageError("%s: concepts.%s: unknown engine %s"
                                % (where, name, sorted(set(cols) - set(ENGINES))))
    return doc


_loaded: "dict | None" = None


def load() -> dict:
    global _loaded
    if _loaded is None:
        _loaded = validate(json.loads(RULES.read_text(encoding="utf-8")), RULES.name)
    return _loaded


def pairs(d: "dict[str, Any]") -> "tuple[tuple[str, Any], ...]":
    """A fact as `SymbolInfo.react` holds it: `ORDER`, empty and false values dropped,
    lists as tuples (hashable)."""
    return tuple((k, tuple(d[k]) if isinstance(d[k], list) else d[k])
                 for k in ORDER if d.get(k) not in (None, False, "", [], ()))


def column(engine: str) -> dict:
    """The table as `engine` reads it: every key, each concept narrowed to its column."""
    if engine not in ENGINES:
        raise LanguageError("React table: unknown engine %r (known: %s)" % (engine, ", ".join(ENGINES)))
    rules = load()
    return {**{k: v for k, v in rules.items() if k != "concepts"},
            "concepts": {name: list(cols[engine]) for name, cols in rules["concepts"].items()}}
