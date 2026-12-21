"""Which language a verb call is about, and which code serves the verb there.

Read from the language book alone: `serving` is the packs listing the verb under
`verbs:`; `language_of_call` the language a call names with `--lang`, else of the paths it
names -- a file by every bin pack's globs, a directory by the packs the tree enables
(`capability.languages_of`, the same rule the shell refuses by) -- or, with no path, the
one enabled pack serving the verb;
`implementation` the pack's entry for it, None when the verb's own code reads that
language; `serving_enabled` every enabled pack serving it, for a verb reading them all.

WHAT IT CANNOT SEE
    * A path naming no file of any pack (a dotted module, a symbol): it adds no language,
      so a call naming only such paths falls back to the enabled packs.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from . import capability, registry
from .errors import AdapterRefused


class DispatchError(ValueError):
    """A call names more than one language, or none while more than one could serve it."""


def _packs(book: Path) -> "tuple[Any, ...]":
    return registry.packs() if book == registry.BOOK else registry.load(book)


def serving(verb: str, book: Path = registry.BOOK) -> "list[str]":
    """The ids of the packs listing `verb` (`<domain>.<verb>`), in the book's order."""
    return [p.id for p in _packs(book) if verb in p.verbs]


def serving_enabled(repo: Path, verb: str, book: Path = registry.BOOK) -> "list[str]":
    """The packs `repo` enables that serve `verb`, in the tree's order: a verb reading every
    language of the tree at once (no target names one)."""
    serve = serving(verb, book)
    return [lid for lid in capability.enabled(Path(repo)) if lid in serve]


def language_of_call(repo: Path, verb: str, paths: "Iterable[str]", book: Path = registry.BOOK, *,
                     lang: "str | None" = None, hint: str = "name a target") -> str:
    """The one language the call is about: `lang` when an enabled pack of that id serves `verb`
    and no path is of another; `DispatchError` naming each when its paths are of several, or
    when none is named and more than one enabled pack serves `verb` (ending with `hint`)."""
    found: "dict[str, str]" = {}
    for p in paths:
        for lid in capability.languages_of(p, Path(repo), book=book):
            found.setdefault(lid, p)
    if lang is not None:
        on = serving_enabled(repo, verb, book)
        if lang not in on:
            raise DispatchError("%s: --lang %s: %s serves it in this tree"
                                % (verb, lang, " and ".join(on) if on else "no enabled pack"))
        other = [lid for lid in found if lid != lang]
        if other:
            raise DispatchError("%s: %s is %s, not --lang %s" % (verb, found[other[0]], other[0], lang))
        return lang
    if len(found) > 1:
        raise DispatchError("%s: the targets are of %s -- run one language at a time"
                            % (verb, " and ".join(found)))
    if found:
        return next(iter(found))
    on = serving_enabled(repo, verb, book)
    if len(on) != 1:
        raise DispatchError("%s: this tree is measured with %s, %s -- %s"
                            % (verb, ", ".join(capability.enabled(Path(repo))),
                               "and %s serve it" % " and ".join(on) if on else "and none of them serves it", hint))
    return on[0]


def implementation(lid: str, verb: str, repo: "Path | None" = None, book: Path = registry.BOOK) -> Any:
    """What serves `verb` for pack `lid`: None for the verb's own code, else the pack's entry.
    An entry bound to an engine this machine cannot run refuses with that engine's install
    line."""
    pack = next((p for p in _packs(book) if p.id == lid), None)
    if pack is None or verb not in pack.verbs:
        raise DispatchError("pack %s does not serve %s (hs-code-languages.yaml verbs:)" % (lid, verb))
    eng_name = pack.verbs[verb].engine
    if eng_name is not None:
        eng = pack.engine(eng_name)
        missing = registry.missing_requirements(eng, repo) if eng is not None else ["the engine row"]
        if missing:
            raise AdapterRefused("%s for %s runs on the %s engine, which needs %s -- install: %s"
                                 % (verb, lid, eng_name, "; ".join(missing), eng.install if eng else "-"))
    return registry.verb_impl(pack, verb)
