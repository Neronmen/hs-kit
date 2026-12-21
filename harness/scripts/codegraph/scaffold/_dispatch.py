"""Which code reads a new module or dist off the tree: the language the call is of
(`--lang`, else the name's own suffix, else the one enabled pack serving the verb) and that
pack's `verbs.scaffold.<verb>` -- `{}` is the verb's own Python reading."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from codegraph._core.lang import dispatch

from .errors import ScaffoldError


def inferrer(repo: Path, verb: str, name: str, lang: "str | None", own: "Callable[..., Any]") -> "Callable[..., Any]":
    key = "scaffold." + verb
    try:
        lid = dispatch.language_of_call(repo, key, [name], lang=lang, hint="pass --lang")
    except dispatch.DispatchError as e:
        raise ScaffoldError(str(e)) from None
    impl = dispatch.implementation(lid, key, repo=repo)
    return own if impl is None else impl
