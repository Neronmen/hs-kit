"""Golden conventions as data on a language pack -- what `hs-code test goldens` pairs.

The bin's `harness/data/hs-code-languages.yaml` carries `goldens:` on a pack row:

    {generator_suffixes: [.py]}                  `X.golden` beside a generator `X<suffix>`
    {generator_suffixes, snapshot: {dir, ext,    `<dir>/__snapshots__/<test>.snap` opening
     headers, resolver_keys, resolver_files}}    with one of `headers` pairs with `<dir>/<test>`

Stdlib only: the language registry checks rows through here without the goldens verb
(`codegraph.test.goldens`), which reads the registry back.
"""
from __future__ import annotations

from dataclasses import dataclass

#: Suffixes that mark a file as "an expected answer" by convention.
GOLDEN_SUFFIXES = (".golden", ".snap", ".expected", ".approved")
_SPEC_KEYS = frozenset({"generator_suffixes", "snapshot"})
_SNAPSHOT_KEYS = frozenset({"dir", "ext", "headers", "resolver_keys", "resolver_files"})


@dataclass(frozen=True)
class Snapshot:
    """A runner's snapshot convention (`goldens.snapshot` on a pack row)."""

    dir: str
    ext: str
    headers: "tuple[str, ...]"
    resolver_keys: "tuple[str, ...]"
    resolver_files: "tuple[str, ...]"


@dataclass(frozen=True)
class Conventions:
    generator_suffixes: "tuple[str, ...]" = ()
    snapshots: "tuple[Snapshot, ...]" = ()


def _names(v: object, at: str, *, suffix: bool = False) -> "tuple[str, ...]":
    if not isinstance(v, list) or not v or not all(isinstance(x, str) and x for x in v) \
            or (suffix and not all(x.startswith(".") for x in v)):
        raise ValueError("%s must be a non-empty list of %s" % (at, "suffixes like '.py'" if suffix
                                                                else "non-empty strings"))
    return tuple(v)


def parse_spec(raw: object, at: str) -> "tuple[tuple[str, ...], Snapshot | None]":
    """A pack row's `goldens:` -> (generator suffixes, snapshot convention or None);
    ValueError naming the key that breaks it. Absent: nothing."""
    if raw is None:
        return (), None
    if not isinstance(raw, dict) or set(raw) - _SPEC_KEYS:
        raise ValueError("%s: `goldens:` takes %s" % (at, ", ".join(sorted(_SPEC_KEYS))))
    sufs = _names(raw.get("generator_suffixes"), "%s: `goldens.generator_suffixes`" % at, suffix=True)
    snap = raw.get("snapshot")
    if snap is None:
        return sufs, None
    where = "%s: `goldens.snapshot" % at
    if not isinstance(snap, dict) or set(snap) != _SNAPSHOT_KEYS:
        raise ValueError("%s:` takes exactly %s" % (where, ", ".join(sorted(_SNAPSHOT_KEYS))))
    d, ext = snap["dir"], snap["ext"]
    if not (isinstance(d, str) and d and "/" not in d):
        raise ValueError("%s.dir` must be a directory name" % where)
    if not (isinstance(ext, str) and ext.startswith(".") and ext in GOLDEN_SUFFIXES):
        raise ValueError("%s.ext` must be one of %s" % (where, ", ".join(GOLDEN_SUFFIXES)))
    return sufs, Snapshot(d, ext, _names(snap["headers"], "%s.headers`" % where),
                          _names(snap["resolver_keys"], "%s.resolver_keys`" % where),
                          _names(snap["resolver_files"], "%s.resolver_files`" % where))
