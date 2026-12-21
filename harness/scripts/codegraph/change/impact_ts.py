"""`change impact`'s callers of a TypeScript symbol: the compiler's references.

A TypeScript snapshot keeps no caller index the radius can trust (a re-export, a default
import or a workspace package hides the edge from a name match), so the callers of a
TypeScript symbol are read from the tree by the TypeScript LanguageService
(`languageservice.Session`, the pinned compiler whatever engine reads the snapshot):
every reference to the symbol's declaration that sits inside a declaration is a call
from that declaration. The radius, text scan, tier warnings and payload are the
verb's own (`impact.run_impact(callers_of=...)`).

`CALLERS(repo)` is the pack's `verbs.change.impact` entry: used as a context manager
over one tree, it opens the service on first use and answers `callers(symbol, info)`,
`info` being the symbol's `qualified_index` row, and `classify(file, offsets)` for
`--data-key`'s plain-text hits.

WHAT IT CANNOT SEE
    * A reference at module level (an import, a re-export, a call in a module-level
      callback) is no caller, as in Python.
    * A class member is keyed by its bare name, as the snapshot writes it: two classes
      of one file with a member of one name share it.
    * A reference through a third-party type the service cannot resolve.
    * A file git does not list, and what `ts_ls.cjs` lists under its own WHAT IT
      CANNOT SEE.
"""
from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from codegraph._core.lang.typescript.node import languageservice


class Callers:
    """The callers of TypeScript symbols in the tree at `repo`, one service per tree."""

    def __init__(self, repo: Path) -> None:
        self.repo = Path(repo)
        self._stack = contextlib.ExitStack()
        self._session: "languageservice.Session | None" = None
        self._memo: "dict[str, list[str]]" = {}

    def __enter__(self) -> "Callers":
        return self

    def __exit__(self, *exc: Any) -> None:
        self._stack.close()

    def _service(self) -> "languageservice.Session":
        if self._session is None:
            self._session = self._stack.enter_context(languageservice.Session(self.repo))
        return self._session

    def classify(self, file: str, offsets: "list[int]") -> "list[dict]":
        """`{kind: code|string|comment, enclosing}` at each UTF-8 byte offset of `file`."""
        return self._service().classify(file, offsets)

    def __call__(self, symbol: str, info: dict) -> "list[str]":
        if symbol not in self._memo:
            start, end = (info.get("lines") or [0, 0])[:2]
            name = symbol.rpartition("::")[2].rsplit(".", 1)[-1]
            refs = self._service().references(info["path"], start, name, end=end)
            self._memo[symbol] = sorted({"%s::%s" % (r["file"], r["enclosing"]["name"])
                                         for r in refs if not r["definition"] and r["enclosing"]})
        return self._memo[symbol]


CALLERS = Callers
