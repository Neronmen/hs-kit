"""The TypeScript half of `hs-code test backlog`'s syntax signals, read by tree-sitter.

    no_assert       a callback of `it`/`test` (or `.only`/`.concurrent`) calling no `expect`,
                    `assert` or `expectTypeOf`: `<file>::<title>  line N`
    skip_expiry     `it.skip`, `test.skip`, `describe.skip`, `it.todo`, `test.todo`, `xit`,
                    `xtest`, `xdescribe` whose title carries no date and no issue id (the
                    Python signal's own convention)
    fixture_shared  not measured: vitest and jest fixtures are no conftest graph

The files read are the pack's test files (`role_of`) under the tests root.

WHAT IT CANNOT SEE
    * An assertion made through a helper (`assertRow()`) reads as none, as a bare call
      does for the Python signal.
    * A test function built at runtime (`it.each`, a loop over `test(...)`) is one call
      site, not one row per case.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import test_runners

from codegraph._core.lang import registry
from codegraph._core.lang.typescript.tests import role_of
from codegraph._core.lang.typescript.treesitter.reader import grammar_for, parser_for
from codegraph._core.walk import skipped
from codegraph.test.backlog import _MARKER_RE, Signal

LANGUAGE = "typescript"
_TESTS = frozenset({"it", "test"})
_MODIFIERS = frozenset({"only", "concurrent"})
_SKIPS = frozenset({("it", "skip"), ("test", "skip"), ("describe", "skip"), ("it", "todo"), ("test", "todo"),
                    ("xit",), ("xtest",), ("xdescribe",)})
_ASSERTS = frozenset({"expect", "assert", "expectTypeOf"})
_FUNCS = frozenset({"arrow_function", "function_expression", "function"})


def _callee(node: Any) -> "tuple[str, ...]":
    if node.type == "identifier":
        return (node.text.decode("utf-8"),)
    if node.type == "member_expression":
        obj, prop = node.child_by_field_name("object"), node.child_by_field_name("property")
        head = _callee(obj) if obj is not None else ()
        return head + (prop.text.decode("utf-8"),) if head and prop is not None else ()
    if node.type == "call_expression":
        fn = node.child_by_field_name("function")
        return _callee(fn) if fn is not None else ()
    return ()


def _calls(node: Any):
    stack = [node]
    while stack:
        n = stack.pop()
        if n.type == "call_expression":
            yield n
        stack.extend(reversed(n.named_children))


def _title(args: Any) -> str:
    for a in args.named_children:
        if a.type in ("string", "template_string"):
            return a.text.decode("utf-8")[1:-1]
    return "?"


def _callback(args: Any) -> Any:
    return next((a for a in args.named_children if a.type in _FUNCS), None)


def _asserts(body: Any) -> bool:
    return any((_callee(c.child_by_field_name("function")) or ("",))[0] in _ASSERTS for c in _calls(body))


def _files(tests_root: Path, repo: Path) -> "List[Path]":
    pack = registry.pack(LANGUAGE)
    opts = test_runners._repo_languages(repo).get(LANGUAGE)
    opts = opts if isinstance(opts, dict) else {}
    out = []
    for p in sorted(tests_root.rglob("*")):
        rel = p.relative_to(repo).as_posix()
        if p.is_file() and pack.owns(p.name) and not skipped(Path(rel).parts[:-1]) and role_of(rel, opts) == "test":
            out.append(p)
    return out


def signals(tests_root: Path, repo: Path) -> "Dict[str, Signal]":
    """`no_assert`, `skip_expiry` and `fixture_shared` over the test files under `tests_root`."""
    bare: "List[str]" = []
    unmarked: "List[str]" = []
    marked = files = 0
    for path in _files(tests_root, repo):
        files += 1
        rel = path.relative_to(tests_root).as_posix()
        tree = parser_for(grammar_for(path)).parse(path.read_bytes())
        for call in _calls(tree.root_node):
            name = _callee(call.child_by_field_name("function"))
            args = call.child_by_field_name("arguments")
            if not name or args is None:
                continue
            line = call.start_point[0] + 1
            if name in _SKIPS:
                title = _title(args)
                if _MARKER_RE.search(title):
                    marked += 1
                else:
                    unmarked.append("%s::%s  %s — no date, no issue id" % (rel, title, ".".join(name)))
            elif name[0] in _TESTS and set(name[1:]) <= _MODIFIERS:
                body = _callback(args)
                if body is not None and not _asserts(body):
                    bare.append("%s::%s  line %d" % (rel, _title(args), line))
    return {
        "no_assert": Signal(
            "no_assert", bare,
            blind=("sees a call to expect, assert or expectTypeOf inside the callback of it/test only: "
                   "an assertion made through a helper reads as none. %d test file(s) read." % files),
            note="%d test callback(s) with no visible assertion" % len(bare)),
        "skip_expiry": Signal(
            "skip_expiry", unmarked,
            blind=("reads a CONVENTION: a date (2026-01-31) or an issue id (ABC-12, #42) in the title "
                   "of it.skip/test.skip/describe.skip/todo/xit. %d marked skip(s) were left alone." % marked),
            note="%d unmarked skip(s)/todo(s), %d marked" % (len(unmarked), marked)),
        "fixture_shared": Signal(
            "fixture_shared", [], measured=False,
            blind="vitest and jest fixtures are not a conftest graph: not applicable to typescript",
            note="not applicable"),
    }


SIGNALS = signals
