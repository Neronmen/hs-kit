"""Nearest-name suggestion for an unknown command/domain/verb, shared by every family CLI."""
from __future__ import annotations


SUGGEST_CUTOFF = 70
# MEASURED against the real vocabularies, not chosen: `fuzz.ratio` scores genuine
# typos 75-94 (`plna`->`plan` 75, `cok`->`cook` 86, `preflght`->`preflight` 94) and
# the nearest unrelated word 40 (`deploy`->`plan`), with `zzzzzzzz` at 0. 70 sits in
# that 35-point gap, and test_hs_run_unknown_name_suggestion.py re-measures the gap so
# a rapidfuzz upgrade that shifts scoring reddens with the numbers rather than quietly
# suggesting `plan` for `deploy`.


def suggest_name(typed: str, known):
    """The nearest known name to `typed`, or None when nothing is near enough.

    None is the important return. A suggester that always suggests is noise the
    reader learns to skip, and `hs-run deploy` -- a real command in other tools,
    absent here -- must get the list, not a guess.

    `fuzz.ratio`, not the `token_set_ratio` `catalog.py` uses for skill descriptions:
    that scorer measures multi-word overlap and rates two short identifiers sharing a
    token as identical, which is the wrong question for a one-word command name.
    Imported lazily, matching catalog.py's discipline of keeping module import cheap
    for the paths that never need it -- and this path only runs when a name is
    already wrong."""
    names = [str(n) for n in (known or [])]
    if not typed or not names:
        return None
    from rapidfuzz import fuzz, process
    hit = process.extractOne(str(typed), names, scorer=fuzz.ratio,
                             score_cutoff=SUGGEST_CUTOFF)
    return hit[0] if hit else None


def did_you_mean(typed: str, known) -> str:
    """The suffix to append to an "unknown X" message: ` (did you mean 'y'?)`, or ""
    when nothing is near. A suffix rather than a replacement -- the full known list
    stays, because a reader with no near-match still needs it."""
    hit = suggest_name(typed, known)
    return " (did you mean %r?)" % hit if hit else ""
