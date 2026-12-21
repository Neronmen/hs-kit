"""What four `graph rules` kinds measure in TypeScript/JavaScript, read with tree-sitter.

Each entry takes `(check, params, ctx)` -- the kind's own check object, the rule's params
and a context holding the pack's records alone -- measures the files, and hands the
measurement to the kind's own verdict, so a baseline, a verdict table or `block:` means
the same in both languages.

    file_size    code lines = lines minus blank and comment-only lines (`//`, `/* */`,
                 JSDoc). A unit is a NAMED function: a declaration, a method, a function
                 or arrow assigned to a variable or a class field, keyed `path::qualname`
                 (`Box.run`, `outer.<locals>.inner`, `f#2`). Its lines exclude the named
                 units inside it; an anonymous callback stays in its unit's lines. Nesting
                 is the blocks around the deepest statement: an `else if` is one level, a
                 `catch` aligns with its `try`, a `switch` case body is two, an anonymous
                 callback's body one more, a named unit inside starts again at 0.
    code_shape   TYPE-RETURN-PUBLIC: an exported function, an exported variable holding
                 one, a public method of an exported class, without a return type
                 (a constructor and a setter have none to give). EXCEPT-SWALLOW: a
                 `catch` whose block holds nothing but comments. Test and story files
                 are outside the denominator.
    single_door  a call whose callee is a chain of names (`fetchClient.get`,
                 `this.client.get`); a file that does not parse is counted, not read.
    dup_symbol   the structural key of a module-level declaration: its node types and
                 leaf text with every name blanked and comments dropped. The group is
                 the record's `dist`, else the workspace package owning the file.

A file under `node_modules/` (or any directory no walk enters) is never scanned. A
file_size or code_shape scan holding a file that does not parse gives no verdict
(`RulesError`), as in Python.

WHAT IT CANNOT SEE
    * A callee reached through a variable, an element access or a call result
      (`api()[k]()`, `const g = c.get; g()`) has no chain of names.
    * Two declarations differing only in names are one key: `a + b` and `b + a` with
      swapped names still differ, `x * 2` and `y * 2` do not.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterator

from ...descriptor.model import ScanSpec, scan_py_counted
from ...rules.base import RuleContext, RuleResult, RulesError
from ...walk import skipped
from . import tests as ts_tests
from .treesitter import reader

_NAMED_UNIT = frozenset({"function_declaration", "generator_function_declaration", "method_definition"})
_ANON = frozenset({"function_expression", "arrow_function", "generator_function"})
_BLOCKS = frozenset({"statement_block", "switch_body", "class_body"})
_CASES = frozenset({"switch_case", "switch_default"})
_NAMES = frozenset({"identifier", "property_identifier", "type_identifier", "private_property_identifier",
                    "shorthand_property_identifier", "shorthand_property_identifier_pattern",
                    "statement_identifier"})
_CHAIN = frozenset({"identifier", "this", "super", "property_identifier", "private_property_identifier"})


def _pack(ctx: RuleContext) -> Any:
    """The pack the engine handed this entry to."""
    from .. import registry
    found = [p for p in registry.packs() if p.id == ctx.language]
    if not found:
        raise RulesError("a pack's rule entry runs for one language; the context names %r" % ctx.language)
    return found[0]


def parse(path: Path) -> Any:
    """The root node of `path`, or None when it cannot be read."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return reader.parser_for(reader.grammar_for(path)).parse(data).root_node


def _text(node: Any) -> str:
    return node.text.decode("utf-8", "replace")


def _scan(ctx: RuleContext, rule_id: str, params: "dict[str, Any]") -> "tuple[list[tuple[str, Path]], int]":
    """(repo-relative path, path) of every pack file under the rule's `roots`, and how many
    `exclude:` dropped. `include` defaults to the pack's own globs."""
    repo = ctx.repo
    pack = _pack(ctx)
    spec = ScanSpec(include=tuple(params.get("include") or pack.include), exclude=tuple(params.get("exclude") or ()))
    out: "list[tuple[str, Path]]" = []
    dropped = 0
    for root in params["roots"]:
        rdir = repo / root
        if not rdir.is_dir():
            raise RulesError(f"rule {rule_id!r}: root {root!r} is not a directory under {repo}")
        paths, excluded = scan_py_counted(rdir, spec)
        dropped += excluded
        for p in paths:
            rel = p.relative_to(repo).as_posix()
            if pack.owns(rel) and not skipped(Path(rel).parts[:-1]):
                out.append((rel, p))
    return out, dropped


def _parsed(rule_id: str, files: "list[tuple[str, Path]]") -> "list[tuple[str, Path, Any]]":
    out, bad = [], []
    for rel, p in files:
        root = parse(p)
        if root is None or root.has_error:
            bad.append(rel)
            continue
        out.append((rel, p, root))
    if bad:
        raise RulesError(f"rule {rule_id!r}: {len(bad)} file(s) did not parse (first {bad[0]}) "
                         f"— an incomplete scan gives no verdict")
    return out


# ── file_size ──────────────────────────────────────────────────────────────────

def prose_lines(data: bytes, root: Any) -> "set[int]":
    """1-based lines holding nothing but whitespace and comments."""
    buf = bytearray(data)
    stack = [root]
    while stack:
        n = stack.pop()
        if n.type == "comment":
            for i in range(n.start_byte, n.end_byte):
                if buf[i] not in (0x0A, 0x0D):
                    buf[i] = 0x20
            continue
        stack.extend(n.children)
    return {i for i, ln in enumerate(bytes(buf).decode("utf-8", "replace").splitlines(), 1) if not ln.strip()}


def _unit_name(node: Any) -> "str | None":
    """The name a function node is a unit under, or None for an anonymous one."""
    if node.type in _NAMED_UNIT:
        name = node.child_by_field_name("name")
        return _text(name) if name is not None else None
    if node.type in _ANON:
        holder = node.parent
        if holder is not None and holder.type in ("variable_declarator", "public_field_definition",
                                                  "field_definition", "assignment_expression"):
            name = holder.child_by_field_name("name") or holder.child_by_field_name("property") \
                or holder.child_by_field_name("left")
            if name is not None and name.type in _NAMES:
                return _text(name)
    return None


def _units(root: Any) -> "list[tuple[str, Any]]":
    """(qualname, node) of every named function, in source order."""
    out: "list[tuple[str, Any]]" = []
    seen: "dict[str, int]" = {}

    def walk(node: Any, prefix: str) -> None:
        for c in node.named_children:
            name = _unit_name(c)
            if name is not None:
                q = prefix + name
                n = seen[q] = seen.get(q, 0) + 1
                out.append((q if n == 1 else "%s#%d" % (q, n), c))
                walk(c, q + ".<locals>.")
            elif c.type in ("class_declaration", "class", "abstract_class_declaration"):
                cname = c.child_by_field_name("name")
                walk(c, prefix + (_text(cname) + "." if cname is not None else ""))
            else:
                walk(c, prefix)
    walk(root, "")
    return out


def _filled(block: Any) -> bool:
    return any(c.type != "comment" for c in block.named_children)


def nesting(unit: Any) -> int:
    """Blocks around the deepest statement of `unit`'s own body."""
    def down(node: Any, depth: int) -> int:
        m = depth
        for c in node.named_children:
            if _unit_name(c) is not None:
                continue
            if c.type in _BLOCKS or c.type in _CASES:
                if _filled(c):
                    m = max(m, down(c, depth + 1))
            else:
                m = max(m, down(c, depth))
        return m
    body = unit.child_by_field_name("body")
    if body is None:
        return 0
    if body.type != "statement_block":
        return down(body, 0)
    return max((down(c, 0) for c in body.named_children if _unit_name(c) is None), default=0)


def sizes(data: bytes, root: Any) -> "tuple[int, list[tuple[str, int, int]]]":
    """(code lines of the file, [(qualname, code lines, nesting)] of every named unit)."""
    prose = prose_lines(data, root)
    total = len(data.decode("utf-8", "replace").splitlines())
    units = _units(root)
    out = []
    for q, node in units:
        own = set(range(node.start_point[0] + 1, node.end_point[0] + 2)) - prose
        for _q2, inner in units:
            if inner is not node and node.start_byte <= inner.start_byte and inner.end_byte <= node.end_byte:
                own -= set(range(inner.start_point[0] + 1, inner.end_point[0] + 2))
        out.append((q, len(own), nesting(node)))
    return total - len(prose & set(range(1, total + 1))), out


def file_size(check: Any, params: "dict[str, Any]", ctx: RuleContext) -> RuleResult:
    files, dropped = _scan(ctx, check.rule_id, params)
    out: "dict[str, int]" = {}
    defs: "dict[str, tuple[int, int, bool]]" = {}
    measure_defs = "func" in check.limits or "nest" in check.limits
    for rel, p, root in _parsed(check.rule_id, files):
        code, units = sizes(p.read_bytes(), root)
        out[rel] = code
        for name, lines, depth in (units if measure_defs else ()):
            warn, ceiling = check._past_warn(lines, depth)
            if warn:
                defs[f"{rel}::{name}"] = (lines, depth, ceiling)
    return check.judge(ctx, out, defs, dropped)


# ── code_shape ─────────────────────────────────────────────────────────────────

def _exported(node: Any) -> bool:
    p = node.parent
    while p is not None and p.type in ("variable_declarator", "lexical_declaration", "variable_declaration"):
        p = p.parent
    return p is not None and p.type == "export_statement"


def _public_method(node: Any) -> bool:
    name = node.child_by_field_name("name")
    if name is None or name.type == "private_property_identifier" or _text(name) in ("constructor",) \
            or _text(name).startswith("_"):
        return False
    words = {_text(c) for c in node.children if not c.is_named} | {
        _text(c) for c in node.children if c.type == "accessibility_modifier"}
    return not ({"private", "protected", "set"} & words)


def shapes(root: Any, rel: str) -> "list[tuple[str, str, str]]":
    """(shape, file, name) for every TypeScript case in one parsed file."""
    out: "list[tuple[str, str, str]]" = []
    for q, node in _units(root):
        if node.child_by_field_name("return_type") is not None:
            continue
        if node.type == "method_definition":
            cls = node.parent.parent if node.parent is not None else None
            if cls is not None and _exported(cls) and _public_method(node):
                out.append(("TYPE-RETURN-PUBLIC", rel, q))
        elif _exported(node if node.type in _NAMED_UNIT else node.parent):
            if not q.split(".")[-1].startswith("_"):
                out.append(("TYPE-RETURN-PUBLIC", rel, q))
    stack = [root]
    while stack:
        n = stack.pop()
        if n.type == "export_statement" and n.child_by_field_name("value") is not None:
            v = n.child_by_field_name("value")
            if v.type in _ANON or v.type in _NAMED_UNIT:
                if v.child_by_field_name("return_type") is None and v.child_by_field_name("name") is None:
                    out.append(("TYPE-RETURN-PUBLIC", rel, "default"))
        if n.type == "catch_clause":
            body = n.child_by_field_name("body")
            if body is not None and not _filled(body):
                out.append(("EXCEPT-SWALLOW", rel, "catch:%d" % (n.start_point[0] + 1)))
        stack.extend(n.named_children)
    return out


def code_shape(check: Any, params: "dict[str, Any]", ctx: RuleContext) -> RuleResult:
    files, dropped = _scan(ctx, check.rule_id, params)
    opts = _options(ctx)
    files = [(rel, p) for rel, p in files if ts_tests.role_of(rel, opts) is None]
    found: "set[tuple[str, str, str]]" = set()
    parsed = _parsed(check.rule_id, files)
    for rel, _p, root in parsed:
        found.update(shapes(root, rel))
    return check.judge(ctx, found, len(parsed), dropped)


def _options(ctx: RuleContext) -> "dict[str, Any]":
    from .. import registry
    return registry.options_of(ctx.descriptor, _pack(ctx).id) if ctx.descriptor is not None else {}


# ── single_door / dup_symbol ───────────────────────────────────────────────────

def _chain(node: Any) -> "str | None":
    parts: "list[str]" = []
    while node.type == "member_expression":
        prop = node.child_by_field_name("property")
        if prop is None or prop.type not in _CHAIN:
            return None
        parts.append(_text(prop))
        node = node.child_by_field_name("object")
    if node.type not in _CHAIN:
        return None
    parts.append(_text(node))
    return ".".join(reversed(parts))


def calls(root: Any) -> "Iterator[tuple[int, str]]":
    stack = [root]
    while stack:
        n = stack.pop()
        if n.type == "call_expression":
            fn = n.child_by_field_name("function")
            name = _chain(fn) if fn is not None else None
            if name:
                yield n.start_point[0] + 1, name
        stack.extend(n.named_children)


class _Reads:
    """One parse per file for a rule run; what did not parse is counted."""

    def __init__(self) -> None:
        self.roots: "dict[Path, Any]" = {}
        self.bad: "list[str]" = []

    def __call__(self, path: Path, rel: str) -> Any:
        if path not in self.roots:
            root = parse(path)
            if root is None or root.has_error:
                self.bad.append(rel)
                root = None
            self.roots[path] = root
        return self.roots[path]

    def note(self) -> "tuple[str, ...]":
        if not self.bad:
            return ()
        return ("%d file(s) did not parse and were not read: %s%s"
                % (len(self.bad), ", ".join(sorted(self.bad)[:5]), ", ..." if len(self.bad) > 5 else ""),)


def single_door(check: Any, params: "dict[str, Any]", ctx: RuleContext) -> RuleResult:
    reads = _Reads()

    def file_calls(path: Path) -> "Iterator[tuple[int, str]]":
        root = reads(path, path.relative_to(ctx.repo).as_posix())
        return calls(root) if root is not None else iter(())
    res = check.check(ctx, file_calls)
    return replace(res, notes=tuple(res.notes) + reads.note())


def structural_key(node: Any) -> str:
    out: "list[str]" = []
    stack = [node]
    while stack:
        n = stack.pop()
        if n.type == "comment":
            continue
        if n.type in _NAMES:
            out.append("_")
            continue
        out.append(n.type if n.child_count else "%s:%s" % (n.type, _text(n)))
        stack.extend(reversed(n.children))
    return "\x1f".join(out)


def declaration_of(root: Any, name: str) -> Any:
    """The module-level declaration binding `name` in `root`, or None."""
    for stmt in root.named_children:
        node = stmt.child_by_field_name("declaration") if stmt.type == "export_statement" else stmt
        if node is None:
            continue
        if node.type in ("lexical_declaration", "variable_declaration"):
            for d in node.named_children:
                n = d.child_by_field_name("name") if d.type == "variable_declarator" else None
                if n is not None and _text(n) == name:
                    return d
            continue
        n = node.child_by_field_name("name")
        if n is not None and _text(n) == name:
            return node
    return None


def dup_symbol(check: Any, params: "dict[str, Any]", ctx: RuleContext) -> RuleResult:
    from .workspace import discover
    reads = _Reads()
    ws = discover(ctx.repo)
    for mods in (ctx.idx or {}).get("units", {}).values():
        for m in mods:
            if m.get("path"):
                reads(ctx.repo / m["path"], m["path"])

    def key_of(path: Path, name: str) -> "str | None":
        root = reads(path, path.relative_to(ctx.repo).as_posix())
        node = declaration_of(root, name) if root is not None else None
        return structural_key(node) if node is not None else None

    def group_of(m: "dict[str, Any]") -> "str | None":
        if m.get("dist"):
            return m["dist"]
        pkg = ws.owner(str(m.get("path") or ""))
        return (pkg.name or pkg.dir) if pkg is not None and pkg.dir != "." else None
    res = check.check(ctx, key_of, group_of)
    return replace(res, notes=tuple(res.notes) + reads.note())


ENTRIES: "dict[str, Callable[..., RuleResult]]" = {
    "file_size": file_size, "code_shape": code_shape, "single_door": single_door, "dup_symbol": dup_symbol}
