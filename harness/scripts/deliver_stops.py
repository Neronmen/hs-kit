#!/usr/bin/env python3
"""deliver_stops.py — the stop list an `hs:deliver` run honours: shipped floor ∪ project adds.

The floor (`harness/data/deliver-stops.yaml`) is signed and fixed. A project may ADD lines
in `<project>/docs/deliver-stops.yaml` under `add:`. Nothing else is accepted from the
project layer: a `remove:`, a floor id reused, a malformed entry or unreadable YAML each
raise `StopsUnreadable`, and the caller stops the run. Degrading to floor-only instead
would silently drop whatever the project meant to tighten, which reads exactly like an
honoured file until the run fails to stop.

The floor is also checked against its signed ids, so a shipped file that lost or renamed
a line refuses to load as "a smaller floor".
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import attrs as _attrs

import yaml_io

FLOOR_PATH = Path(__file__).resolve().parents[1] / "data" / "deliver-stops.yaml"
PROJECT_REL = ("docs", "deliver-stops.yaml")
SIGNED_FLOOR = frozenset({"irreversible-unnamed", "done-or-scope-change", "spend-or-speak",
                          "unexplained-failure", "prerequisite-invalid"})


class StopsUnreadable(ValueError):
    """The stop list cannot be assembled without loosening it."""


@_attrs.frozen
class Stop:
    id: str
    when: str
    layer: str

    def as_dict(self) -> dict:
        return {"id": self.id, "when": self.when, "layer": self.layer}


def _entries(items, where: str, layer: str) -> list:
    if not isinstance(items, list):
        raise StopsUnreadable("%s: expected a list of {id, when}, got %s"
                              % (where, type(items).__name__))
    out = []
    for i, item in enumerate(items):
        if not isinstance(item, dict) or set(item) != {"id", "when"}:
            raise StopsUnreadable("%s[%d]: each entry is exactly {id, when}" % (where, i))
        sid, when = str(item["id"] or "").strip(), str(item["when"] or "").strip()
        if not sid or not when:
            raise StopsUnreadable("%s[%d]: id and when must both be non-empty" % (where, i))
        out.append(Stop(id=sid, when=when, layer=layer))
    return out


def _read(path: Path):
    try:
        return yaml_io.yaml_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 — any parse failure is the same refusal
        raise StopsUnreadable("%s: unreadable (%s)" % (path, exc)) from exc


def load(root, floor_path=None) -> list:
    floor_file = Path(floor_path) if floor_path else FLOOR_PATH
    doc = _read(floor_file)
    if not isinstance(doc, dict) or set(doc) != {"floor"}:
        raise StopsUnreadable("%s: expected exactly one key `floor`" % floor_file)
    floor = _entries(doc["floor"], "%s:floor" % floor_file, "floor")
    ids = [s.id for s in floor]
    if set(ids) != SIGNED_FLOOR or len(ids) != len(SIGNED_FLOOR):
        raise StopsUnreadable(
            "%s: the floor must hold exactly the signed stops %s, found %s"
            % (floor_file, sorted(SIGNED_FLOOR), sorted(ids)))

    proj_file = Path(root).joinpath(*PROJECT_REL)
    if not proj_file.is_file():
        return floor
    proj = _read(proj_file)
    if not isinstance(proj, dict):
        raise StopsUnreadable("%s: expected a mapping with one key `add`" % proj_file)
    extra_keys = sorted(set(proj) - {"add"})
    if extra_keys:
        raise StopsUnreadable(
            "%s: the project layer can only add stops; %s would change the floor"
            % (proj_file, ", ".join(extra_keys)))
    added = _entries(proj.get("add") or [], "%s:add" % proj_file, "project")
    seen = set(ids)
    for stop in added:
        if stop.id in seen:
            raise StopsUnreadable(
                "%s: `%s` is already a stop and cannot be redefined by the project"
                % (proj_file, stop.id))
        seen.add(stop.id)
    return floor + added


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="print the merged hs:deliver stop list")
    ap.add_argument("--root", default=".")
    ns = ap.parse_args(argv)
    try:
        stops = load(Path(ns.root))
    except StopsUnreadable as exc:
        sys.stderr.write("deliver_stops: %s\n" % exc)
        return 2
    print(json.dumps([s.as_dict() for s in stops], ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
