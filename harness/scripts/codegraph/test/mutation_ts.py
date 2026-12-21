"""codegraph.test.mutation_ts -- the TypeScript/JavaScript builtin mutator of `hs-code test
mutation`: candidates, sites and byte surgery over the tree-sitter TS reader's own parser
(`treesitter.reader.parser_for`), whichever engine the snapshot is measured with.

CANDIDATES
    Module-level functions of the copy's own file list (`copy_runner.listed_files`: git's
    view, minus the `copy.link` dirs -- a gitignored `dist/` bundle is never one) under the
    target, files the TypeScript pack owns, no test or story (`tests.role_of`), no `*.d.ts`:
    a function declaration (generator too), a `const`/`let`/`var` bound to an arrow or a
    function expression, each bare or exported, and `export default function`. Richest first
    (statements in the body).

SITES -- one mutant per operator per function, the first site by byte
    compare_swap   `<`<->`<=`, `>`<->`>=`, `==`<->`!=`, `===`<->`!==`
    logic_swap     `&&`<->`||`
    bool_flip      `true`<->`false`
    not_drop       `!x` -> `x` (a non-null `x!` is no site)
    arith_swap     `+`<->`-`, `*`<->`/`, `%`->`*`; none when a side is a string or a template
    return_none    `return v` -> `return undefined as any` (`.ts .tsx .mts .cts`), `undefined`
    const_bump     a plain decimal: `n` -> `n+1`, `n.m` -> `(n+1).m`; never hex, octal, binary,
                   `1_000`, `1e3`, `.5`, a bigint (marked `equivalent_prone`)
    Not entered: types (`type_annotation`, `type_arguments`, `type_parameters`, `literal_type`,
    `predefined_type`, type aliases, interfaces, enums, `declare`), imports, decorators, JSX
    attributes; of `x as T` / `x satisfies T` the expression side only, and nothing of
    `... as const`. Arid: a `console.*` call; a number given straight to `setTimeout` /
    `setInterval`. The `number` keyword of a type is a token of the same name as the
    literal; its text is no decimal, so `const_bump` passes it by.

SURGERY
    The site's bytes are replaced; the file is parsed again, and a mutant that parses with
    an error the original does not have is `invalid` ("the mutant does not parse").
"""
from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Sequence

import mutator_specs

OPERATORS = mutator_specs.BUILTIN["typescript"]
LANGUAGE = "typescript"
ENGINE = "tree-sitter"

_TS_SUFFIXES = (".ts", ".tsx", ".mts", ".cts")
_BLOCK = frozenset({"type_annotation", "type_arguments", "type_parameters", "literal_type",
                    "predefined_type", "type_alias_declaration", "interface_declaration",
                    "enum_declaration", "ambient_declaration", "import_statement", "decorator",
                    "jsx_attribute"})
_COMPARE = {"<": "<=", "<=": "<", ">": ">=", ">=": ">", "==": "!=", "!=": "==",
            "===": "!==", "!==": "==="}
_LOGIC = {"&&": "||", "||": "&&"}
_ARITH = {"+": "-", "-": "+", "*": "/", "/": "*", "%": "*"}
_STRINGY = frozenset({"string", "template_string"})
_ARID_CALLS = frozenset({"setTimeout", "setInterval"})
_INT = re.compile(r"\d+")
_DEC = re.compile(r"(\d+)\.(\d+)")
_FN_VALUES = frozenset({"arrow_function", "function_expression", "function", "generator_function"})
_FN_DECLS = frozenset({"function_declaration", "generator_function_declaration"})


@dataclass(frozen=True)
class TsFunction:
    rel: str
    name: str
    node: Any
    grammar: str
    size: int


@dataclass(frozen=True)
class Site:
    operator: str
    start: int
    end: int
    replacement: str
    line: int
    description: str

    @property
    def equivalent_prone(self) -> bool:
        return self.operator == "const_bump"


def require_parser() -> None:
    """`RefusedError` naming the engine's install line when its wheels are missing: sites
    and surgery read the tree-sitter grammar whatever engine the snapshot is measured with."""
    import hs_family
    from codegraph._core.lang import registry
    pack = registry.pack(LANGUAGE)
    engine = pack.engine(ENGINE)
    missing = [m for m in (engine.requires_python if engine else ()) if registry.find_module(m) is None]
    if missing:
        raise hs_family.RefusedError(
            "test mutation: the TypeScript builtin mutator reads the tree-sitter grammar; %s not "
            "installed -- %s" % (", ".join(missing), engine.install if engine else "(no install line)"))


def _parser(grammar: str) -> Any:
    from codegraph._core.lang.typescript.treesitter.reader import parser_for
    return parser_for(grammar)


def grammar_for(rel: str) -> str:
    from codegraph._core.lang.typescript.treesitter.reader import grammar_for as g
    return g(rel)


def _text(node: Any) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _body_size(fn: Any) -> int:
    body = fn.child_by_field_name("body")
    if body is None:
        return 0
    if body.type != "statement_block":
        return 1
    return sum(1 for c in body.named_children if c.type != "comment")


def _unparen(node: Any) -> Any:
    while node is not None and node.type == "parenthesized_expression" and node.named_children:
        node = node.named_children[0]
    return node


def _top_functions(root: Any) -> "Iterator[tuple[str, Any]]":
    for st in root.named_children:
        default = st.type == "export_statement" and any(c.type == "default" for c in st.children)
        node = st
        if st.type == "export_statement":
            node = next((c for c in st.named_children if c.type != "comment"), None)
            if node is None:
                continue
        if node.type in _FN_DECLS:
            name = node.child_by_field_name("name")
            yield (_text(name) if name is not None else "default"), node
        elif default and _unparen(node).type in _FN_VALUES:
            yield "default", _unparen(node)
        elif node.type in ("lexical_declaration", "variable_declaration"):
            for d in node.named_children:
                if d.type != "variable_declarator":
                    continue
                value = _unparen(d.child_by_field_name("value"))
                name = d.child_by_field_name("name")
                if value is not None and value.type in _FN_VALUES and name is not None \
                        and name.type == "identifier":
                    yield _text(name), value


def _owned(rel: str, options: "dict[str, Any]") -> bool:
    from codegraph._core.lang import registry
    from codegraph._core.lang.typescript import tests
    pack = registry.pack(LANGUAGE)
    name = rel.rsplit("/", 1)[-1]
    if not pack.owns(rel) or fnmatch.fnmatchcase(name, "*.d.ts"):
        return False
    return tests.role_of(rel, options) is None


def under(rel: str, target: str) -> bool:
    t = target.strip("/")
    return t in ("", ".") or rel == t or rel.startswith(t + "/")


def files_under(listed: "Sequence[str]", target: str, options: "dict[str, Any]") -> "list[str]":
    """The source files of the pack under `target` -- from the copy's own list."""
    return [r for r in listed if under(r, target) and _owned(r, options)]


def find_functions(root: Path, target: str, listed: "Sequence[str]", *, limit: int,
                   options: "dict[str, Any] | None" = None) -> "list[TsFunction]":
    out: "list[TsFunction]" = []
    for rel in files_under(listed, target, options or {}):
        try:
            data = (Path(root) / rel).read_bytes()
        except OSError:
            continue
        grammar = grammar_for(rel)
        tree = _parser(grammar).parse(data)
        for name, fn in _top_functions(tree.root_node):
            out.append(TsFunction(rel, name, fn, grammar, _body_size(fn)))
    out.sort(key=lambda f: (-f.size, f.rel, f.node.start_byte))
    return out[:limit]


def _op(node: Any) -> "tuple[Any, str]":
    op = node.child_by_field_name("operator")
    return op, (op.type if op is not None else "")


def _site(node: Any, rel: str, out: "list[Site]") -> None:
    t, line = node.type, node.start_point[0] + 1
    if t == "binary_expression":
        op, sym = _op(node)
        if op is None:
            return
        if sym in _COMPARE:
            out.append(Site("compare_swap", op.start_byte, op.end_byte, _COMPARE[sym], line,
                            "%s -> %s" % (sym, _COMPARE[sym])))
        elif sym in _LOGIC:
            out.append(Site("logic_swap", op.start_byte, op.end_byte, _LOGIC[sym], line,
                            "%s -> %s" % (sym, _LOGIC[sym])))
        elif sym in _ARITH:
            sides = (node.child_by_field_name("left"), node.child_by_field_name("right"))
            if not any(s is not None and s.type in _STRINGY for s in sides):
                out.append(Site("arith_swap", op.start_byte, op.end_byte, _ARITH[sym], line,
                                "%s -> %s" % (sym, _ARITH[sym])))
    elif t in ("true", "false"):
        flip = "false" if t == "true" else "true"
        out.append(Site("bool_flip", node.start_byte, node.end_byte, flip, line, "%s -> %s" % (t, flip)))
    elif t == "unary_expression":
        _, sym = _op(node)
        arg = node.child_by_field_name("argument")
        if sym == "!" and arg is not None:
            out.append(Site("not_drop", node.start_byte, node.end_byte, _text(arg), line, "!x -> x"))
    elif t == "number":
        text = _text(node)
        if _INT.fullmatch(text):
            new = str(int(text) + 1)
        elif _DEC.fullmatch(text):
            whole, frac = _DEC.fullmatch(text).groups()  # type: ignore[union-attr]
            new = "%d.%s" % (int(whole) + 1, frac)
        else:
            return
        out.append(Site("const_bump", node.start_byte, node.end_byte, new, line, "%s -> %s" % (text, new)))
    elif t == "return_statement":
        value = next((c for c in node.named_children if c.type != "comment"), None)
        if value is not None:
            none = "undefined as any" if rel.lower().endswith(_TS_SUFFIXES) else "undefined"
            out.append(Site("return_none", value.start_byte, value.end_byte, none, line,
                            "return <expr> -> %s" % none))


def _arid_call(node: Any) -> "str | None":
    fn = node.child_by_field_name("function")
    if fn is None:
        return None
    if fn.type == "member_expression" and _text(fn.child_by_field_name("object")) == "console":
        return "console"
    return "timer" if fn.type == "identifier" and _text(fn) in _ARID_CALLS else None


def _walk(node: Any, rel: str, out: "list[Site]") -> None:
    t = node.type
    if t in _BLOCK:
        return
    if t in ("as_expression", "satisfies_expression"):
        last = node.children[-1] if node.children else None
        if t == "as_expression" and last is not None and not last.is_named and last.type == "const":
            return
        if node.named_children:
            _walk(node.named_children[0], rel, out)
        return
    if t == "call_expression":
        arid = _arid_call(node)
        if arid == "console":
            return
        if arid == "timer":
            args = node.child_by_field_name("arguments")
            for c in (args.named_children if args is not None else ()):
                if c.type != "number":
                    _walk(c, rel, out)
            return
    _site(node, rel, out)
    for c in node.children:
        _walk(c, rel, out)


def sites(fn: TsFunction) -> "list[Site]":
    """Every site in `fn`'s body, in byte order."""
    out: "list[Site]" = []
    body = fn.node.child_by_field_name("body")
    if body is not None:
        _walk(body, fn.rel, out)
    return sorted(out, key=lambda s: (s.start, s.operator))


def candidates(fn: TsFunction, operators: "Sequence[str]" = OPERATORS) -> "list[Site]":
    """One site per operator: the first by byte."""
    seen: "set[str]" = set()
    out: "list[Site]" = []
    for s in sites(fn):
        if s.operator in operators and s.operator not in seen:
            seen.add(s.operator)
            out.append(s)
    return out


def splice(data: bytes, start: int, end: int, replacement: str) -> bytes:
    return data[:start] + replacement.encode("utf-8") + data[end:]


def first_parse_error(source: bytes, grammar: str) -> "tuple[int, int] | None":
    """(line, column), both counted from 1 as an editor and tsc count them, of the first
    ERROR/MISSING node tree-sitter reads in `source`, or None. tree-sitter lags the
    language, so this alone never says the file is broken -- only that whatever a mutant
    adds hides behind it (`parses_as_well` passes every mutant of such a file)."""
    root = _parser(grammar).parse(source).root_node
    if not root.has_error:
        return None
    stack = [root]
    while stack:
        n = stack.pop()
        if n.is_error or n.is_missing:
            return n.start_point[0] + 1, n.start_point[1] + 1
        stack.extend(reversed([c for c in n.children if c.has_error or c.is_missing]))
    return root.start_point[0] + 1, root.start_point[1] + 1


def parses_as_well(original: bytes, mutated: bytes, grammar: str) -> bool:
    """False when `mutated` parses with an error `original` did not have."""
    p = _parser(grammar)
    return p.parse(original).root_node.has_error or not p.parse(mutated).root_node.has_error
