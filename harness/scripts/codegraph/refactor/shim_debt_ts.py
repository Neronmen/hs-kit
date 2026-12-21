"""The TypeScript lines of the `refactor shim-debt` ledger: a re-export `move --symbol` left at SRC.

A line whose `src_path` a file of the typescript pack names is read here (`shim_debt` picks
the reader by that pack's `verbs.refactor.shim-debt`): the bridge stands while SRC still
holds `export { SYMBOL } from` a specifier landing on `dst_path`; an importer crosses the
old door with an import or re-export of SYMBOL (or an `export *`) landing on SRC. Imports
are read and resolved the way the codemap's snapshot measures the tree.

WHAT IT CANNOT SEE
    * `import * as ns` + `ns.SYMBOL`, a dynamic `import()`, a mock factory: not counted.
    * A use through another module's re-export of SRC: only SRC's direct importers.
"""
from __future__ import annotations

import contextlib
import posixpath
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Tuple

from codegraph._core.lang.typescript import symbol_uses
from codegraph._core.lang.typescript.node import languageservice
from codegraph._core.walk import git_listed, skipped

from ._layout import optional_descriptor


@contextlib.contextmanager
def _imports(repo: Path) -> Iterator[Callable[[str], List[Tuple[Any, Any]]]]:
    with symbol_uses.reading_on(repo, optional_descriptor(repo)) as (read, resolve):
        def imports(rel: str) -> List[Tuple[Any, Any]]:
            try:
                text = (repo / rel).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return []
            return [(imp, resolve(rel, imp)) for imp in read(rel, text)[0]]
        yield imports


def _lands(res: Any, target: str) -> bool:
    return res.status == "internal" and res.target == target


def stands(repo: Path, line: Dict[str, Any]) -> bool:
    src, dst, sym = line["src_path"], line["dst_path"], line["symbol"]
    if not (repo / src).is_file():
        return False
    with _imports(repo) as imports:
        return any(imp.kind == "export_from" and _lands(res, dst) and any(b[0] == sym for b in imp.bindings)
                   for imp, res in imports(src))


def importers(repo: Path, line: Dict[str, Any]) -> List[Tuple[str, int]]:
    src, sym = line["src_path"], line["symbol"]
    owns = languageservice.pack().owns
    hits: List[Tuple[str, int]] = []
    with _imports(repo) as imports:
        for rel in sorted(f for f in git_listed(repo) or [] if owns(f) and f != src and not skipped(Path(f).parts[:-1])):
            for imp, res in imports(rel):
                if _lands(res, src) and (any(b[0] == sym for b in imp.bindings)
                                         or (imp.kind == "export_all" and not imp.bindings)):
                    hits.append((rel, imp.line))
    return hits


def retire(line: Dict[str, Any]) -> str:
    """The re-export to delete, as `move --symbol` wrote it."""
    src, dst = line["src_path"], line["dst_path"]
    spec = posixpath.relpath(dst, posixpath.dirname(src) or ".")
    spec = next((spec[:-len(x)] for x in languageservice.pack().suffixes() if spec.endswith(x)), spec)
    return 'export { %s } from "%s"' % (line["symbol"], spec if spec.startswith(".") else "./" + spec)


class _Lines:
    stands = staticmethod(stands)
    importers = staticmethod(importers)
    retire = staticmethod(retire)


LINES = _Lines()
