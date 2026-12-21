"""React facts of one symbol, read off its tree-sitter node by the closed table
(`react_rules.json`, column `tree-sitter`).

    component   a function named like one (or `default`) with at least one `return` of
                its OWN -- not one inside a nested function, method, accessor or class --
                or a concise body, whose value is JSX or `null` through parentheses, a
                ternary's branches, `&&`'s right side and `as`; a call to a wrapper
                (`memo`, `forwardRef`, by the last segment of the callee, nested wrappers
                unwrapped) whatever its argument; a class extending `Component` /
                `PureComponent` (bare or `React.`)
    hook        a function named `use` / `useX` / `use1...` that is no component
    props       the first parameter's annotation (`this` skipped): a named type -> its
                name, any other type -> `props_inline`; a destructured first parameter ->
                `keys` (the property names; a computed key is skipped) and `rest`. With no
                annotation: `forwardRef`'s props type argument, then a declared `FC<P>`,
                then a class's first heritage type argument

A function with no body (an overload, a `declare`) carries no fact, and neither does
anything the table leaves out (`||`, `??`, a sequence, `createElement`, `satisfies`, `!`,
an array, an identifier returned). The reader asks only on a file with no blocking
problem.
"""
from __future__ import annotations

from typing import Any

import regex

from .. import react_rules
from ....regex_bound import PATTERN_TIMEOUT_SECONDS

_CLASSES = frozenset({"class", "class_declaration", "abstract_class_declaration"})
_ENGINE = "tree-sitter"


def _match(pattern: str, text: str) -> bool:
    """The table's patterns are data: matched with a bound, like every pattern not in the source."""
    return regex.match(pattern, text, timeout=PATTERN_TIMEOUT_SECONDS) is not None


def _col(concept: str) -> "list[str]":
    return react_rules.load()["concepts"][concept][_ENGINE]


def _is(node: Any, concept: str) -> bool:
    """`node` is one of the concept's node types; `type:op` also checks the operator."""
    if node is None:
        return False
    for entry in _col(concept):
        kind, _, op = entry.partition(":")
        if node.type == kind:
            if not op:
                return True
            operator = node.child_by_field_name("operator")
            if operator is not None and operator.type == op:
                return True
    return False


def _text(node: Any) -> str:
    return node.text.decode("utf-8", "replace")


def _first(node: Any) -> Any:
    return next((c for c in node.named_children if c.type != "comment"), None)


def _unparen(node: Any) -> Any:
    while node is not None and _is(node, "paren"):
        node = _first(node)
    return node


def _jsx(node: Any) -> bool:
    if node is None:
        return False
    if _is(node, "jsx_value"):
        return True
    if _is(node, "paren") or _is(node, "as"):
        return _jsx(_first(node))
    if _is(node, "ternary"):
        return _jsx(node.child_by_field_name("consequence")) or _jsx(node.child_by_field_name("alternative"))
    if _is(node, "and_right"):
        return _jsx(node.child_by_field_name("right"))
    return False


def _returns_jsx(fn: Any) -> bool:
    body = fn.child_by_field_name("body")
    if body is None:
        return False
    if body.type != "statement_block":
        return _jsx(body)
    stack = list(body.named_children)
    while stack:
        n = stack.pop()
        if _is(n, "fn_boundary"):
            continue
        if n.type == "return_statement" and _jsx(_first(n)):
            return True
        stack.extend(n.named_children)
    return False


def _type_props(type_node: Any) -> dict:
    """A type annotation's node -> `{props: name}` or `{props_inline: True}`."""
    if type_node is None:
        return {}
    if _is(type_node, "type_reference"):
        name = type_node.child_by_field_name("name") if type_node.type == "generic_type" else None
        return {"props": _text(name if name is not None else type_node)}
    return {"props_inline": True}


def _annotation(holder: Any) -> Any:
    ann = holder.child_by_field_name("type") if holder is not None else None
    return _first(ann) if ann is not None else None


def _keys(pattern: Any) -> dict:
    keys, rest = [], False
    for c in pattern.named_children:
        if c.type == "shorthand_property_identifier_pattern":
            keys.append(_text(c))
        elif c.type == "object_assignment_pattern":
            keys.append(_text(c.child_by_field_name("left")))
        elif c.type == "pair_pattern":
            key = c.child_by_field_name("key")
            if key.type == "computed_property_name":
                continue
            keys.append("".join(_text(x) for x in key.named_children if x.type == "string_fragment")
                        if key.type == "string" else _text(key))
        elif c.type == "rest_pattern":
            rest = True
    return {"keys": keys, "rest": rest}


def _params_props(fn: Any) -> dict:
    params = fn.child_by_field_name("parameters")
    if params is None:
        return {}
    plist = [c for c in params.named_children if c.type in ("required_parameter", "optional_parameter")]
    if plist and _is(plist[0].child_by_field_name("pattern"), "this_param"):
        plist = plist[1:]
    if not plist:
        return {}
    out = _type_props(_annotation(plist[0]))
    pattern = plist[0].child_by_field_name("pattern")
    if pattern is not None and pattern.type == "object_pattern":
        out.update(_keys(pattern))
    return out


def _type_args(node: Any) -> "list[Any]":
    args = node.child_by_field_name("type_arguments") if node is not None else None
    return [c for c in args.named_children if c.type != "comment"] if args is not None else []


def _fc_props(decl_type: Any) -> dict:
    rules = react_rules.load()
    if decl_type is None or decl_type.type != "generic_type":
        return {}
    name = decl_type.child_by_field_name("name")
    args = _type_args(decl_type)
    if name is None or not args or not _match(rules["fc_types"], _text(name)):
        return {}
    return _type_props(args[0])


def _component(props: dict) -> tuple:
    return react_rules.pairs({"role": "component", **props})


def _class_fact(cls: Any) -> tuple:
    bases = react_rules.load()["component_bases"]
    for heritage in (c for c in cls.named_children if c.type == "class_heritage"):
        for ext in (c for c in heritage.named_children if c.type == "extends_clause"):
            value = ext.child_by_field_name("value")
            if value is not None and _match(bases, _text(value)):
                args = _type_args(ext)
                return _component(_type_props(args[0]) if args else {})
    return ()


def _wrapper_fact(call: Any, decl_type: Any) -> tuple:
    rules = react_rules.load()
    ref_args: "list[Any]" = []
    seen = False
    node = call
    while node is not None and node.type == "call_expression":
        callee = node.child_by_field_name("function")
        tail = _text(callee).rsplit(".", 1)[-1] if callee is not None else ""
        if tail not in rules["wrapper_names"]:
            break
        seen = True
        if tail == "forwardRef":
            ref_args = _type_args(node)
        args = node.child_by_field_name("arguments")
        node = _unparen(_first(args)) if args is not None and args.type == "arguments" else None
    if not seen:
        return ()
    props = _params_props(node) if node is not None and _is(node, "function_value") else {}
    if "props" not in props and "props_inline" not in props:
        i = rules["forward_ref_props_arg"]
        fallback = _type_props(ref_args[i]) if len(ref_args) > i else _fc_props(decl_type)
        props = {**fallback, **props}
    return _component(props)


def _function_fact(name: str, fn: Any, decl_type: Any) -> tuple:
    rules = react_rules.load()
    if fn.child_by_field_name("body") is None:
        return ()
    if (_match(rules["component_name"], name) or name == rules["default_name"]) and _returns_jsx(fn):
        props = _params_props(fn)
        if "props" not in props and "props_inline" not in props:
            props = {**_fc_props(decl_type), **props}
        return _component(props)
    if _match(rules["hook_name"], name):
        return react_rules.pairs({"role": "hook"})
    return ()


def fact(name: str, node: Any, what: str) -> tuple:
    """The `SymbolInfo.react` pairs of symbol `name`. `what`: `variable` (`node` is the
    declarator), `overload` (none), or anything else (`node` is the declaration or the
    value itself: a function, a class, a default export's value, a CommonJS value)."""
    if what == "overload" or node is None:
        return ()
    decl_type = None
    if what == "variable":
        decl_type = _annotation(node)
        node = node.child_by_field_name("value")
    node = _unparen(node)
    if node is None:
        return ()
    if node.type in _CLASSES:
        return _class_fact(node)
    if node.type == "call_expression":
        return _wrapper_fact(node, decl_type)
    if _is(node, "function_value"):
        return _function_fact(name, node, decl_type)
    return ()


def blocked(problems: "tuple[dict, ...]") -> bool:
    """A problem the table marks blocking: the file's facts are not read at all."""
    return any(p.get("kind") in _col("blocking_problem") for p in problems)
