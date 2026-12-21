"""hint — enough of a stored value to tell which key it is, never enough to use it.

A declared public prefix (`harness/data/secret-hints.yaml`, longest match wins)
plus the last few characters. The part after the prefix shorter than the
declared minimum gets no hint: the answer is `null` and the reason. Every hint
is one access-ledger line."""
from __future__ import annotations

import argparse
from pathlib import Path

from secret_store import api, backends, ledgers

CONFIG_PATH = Path(__file__).resolve().parents[3] / "data" / "secret-hints.yaml"


def _config() -> dict:
    import yaml_io
    cfg = yaml_io.yaml_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    return {"tail": int(cfg.get("tail", 4)), "min_body": int(cfg.get("min_body", 16)),
            "public_prefixes": sorted((str(p) for p in cfg.get("public_prefixes") or []),
                                      key=len, reverse=True)}


def hint_of(value: str, cfg: dict) -> "tuple[str | None, str]":
    prefix = next((p for p in cfg["public_prefixes"] if value.startswith(p)), "")
    body = value[len(prefix):]
    if len(body) < cfg["min_body"]:
        return None, "the part after the public prefix is shorter than %d characters" % cfg["min_body"]
    return "%s…%s" % (prefix, body[-cfg["tail"]:]), "public prefix + last %d" % cfg["tail"]


def add_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("ref", help="the secret to hint at")


def run(args: argparse.Namespace) -> int:
    try:
        ref = api.check_ref(args.ref)
        home, backend, live = api.open_store(args.backend_choice)
        value = backend.get(ref) if ref in live else None
        if value is None:
            print("!! no secret named %s" % ref)
            return 2
        hint, why = hint_of(value, _config())
        ledgers.append(home / "access.jsonl", {
            "ref": ref, "source": "hint", "decision": "shown" if hint else "null",
            "project": str(Path.cwd())})
    except (api.Refusal, backends.BackendError) as e:
        print("!! %s" % e)
        return getattr(e, "code", 2)
    print("%s  hint %s  (%s)" % (ref, hint if hint else "null", why))
    return 0
