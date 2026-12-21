"""The engines a repo's `codemap.yaml` declares, and whether this interpreter can run them
(`hs-code init`'s `engines` row). Apart from `registry` because it loads the descriptor,
which itself reads the language book: `registry` stays below the descriptor."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from . import registry
from .base import Engine, LanguagePack
from ..descriptor import DescriptorError, load as load_descriptor


def declared_engines(root: Path) -> "list[tuple[LanguagePack, Engine]]":
    """The engine `root`'s codemap.yaml chooses for each language it enables
    (`languages.<id>.engine`); none for a descriptor that is absent or does not load (the
    `graph` initializer reports that one)."""
    if not (Path(root) / "codemap.yaml").is_file():
        return []
    try:
        descriptor = load_descriptor(Path(root) / "codemap.yaml", Path(root)).descriptor
    except DescriptorError:
        return []
    out = []
    for pack in registry.enabled(descriptor):
        name = registry.options_of(descriptor, pack.id).get("engine")
        eng = pack.engine(str(name)) if name is not None else None
        if eng is not None:
            out.append((pack, eng))
    return out


def engines_status(root: Path) -> "dict[str, Any]":
    """`hs-code init`'s `engines` row: whether this interpreter has the Python modules each
    declared engine reads with. Nothing `init run` can install -- they go into the
    interpreter that runs the harness -- so the action is the install line itself."""
    gone = [(pack, eng, registry.missing_modules(eng)) for pack, eng in declared_engines(root)]
    gone = [g for g in gone if g[2]]
    if not gone:
        return {"ready": True, "detail": "every declared engine's Python modules import here"}
    return {"ready": False,
            "detail": "; ".join("language %r engine %r needs the Python module(s) %s, not installed "
                                "for %s" % (p.id, e.name, ", ".join(m), sys.executable) for p, e, m in gone),
            "action": "; ".join(registry.install_hint(e) for _p, e, _m in gone)}
