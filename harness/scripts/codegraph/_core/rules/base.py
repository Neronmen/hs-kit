"""RulesEngine — architecture law is DATA in the descriptor, not code.

A rule is a dict: {id, kind, <params>}. Each `kind` is a strategy registered
in the kind registry; adding a kind NEVER edits this engine.

WHAT IT CANNOT SEE (inherited from every consumer of rule output)
    * A rule sees what its inputs see: snapshot edges are a LOWER BOUND
      (getattr / dict dispatch / callbacks never resolve), AST re-reads see
      no runtime behaviour. A green rule is "no violation AMONG THE VISIBLE",
      never "no violation".
    * The engine validates SHAPE (known kind, required params, unique id), not
      INTENT — a rule whose params are too loose to ever redden passes shape
      validation and proves nothing.
    * `severity: warn` rules report without failing; their violations are
      still machine-readable — a warn the caller never reads is a red that
      was renamed, not a softer red.

SEVERITY IS VALIDATED HERE, NOT JUST INTERPRETED
    Measured on the reference implementation this was ported from: `raw.get
    ("severity", "error")` accepted ANY string — `"nonsense"` included — and
    `RuleResult.is_red` (`severity == "error" and violations`) silently read
    it exactly like `"warn"` (never red), while the ported CLI's own violation
    COUNT summed `len(violations)` regardless of severity and still exited 1.
    A misspelled severity therefore failed a gate it could never see printed
    as passing. `{"error", "warn"}` is the whole vocabulary; anything else is
    refused HERE, at construction (exit 2, naming the value and both valid
    options), before any snapshot is ever scanned — never a silent warn, never
    a silent error.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from ..graph.model import Graph
from ..lang.ids import lang_of

#: The whole severity vocabulary. See the module docstring's own section on
#: why this is enforced here rather than merely read.
SEVERITIES: frozenset[str] = frozenset({"error", "warn"})


class RulesError(Exception):
    """Honest cannot-run (maps to exit 2): unknown kind, bad params, dup id,
    or an unrecognized `severity`."""


@dataclass(frozen=True)
class Violation:
    """One machine-readable breach. `cause` names WHICH declared failure mode
    fired — gates prove every cause red at registration."""

    rule_id: str
    cause: str
    label: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuleResult:
    rule_id: str
    severity: str                 # "error" | "warn" — validated at RulesEngine construction
    violations: tuple[Violation, ...]
    notes: tuple[str, ...] = ()   # counted non-verdicts (UNDECIDED, blind floor…)
    #: Machine-readable counters behind the notes (edges / undecided / …).
    #: Same numbers the prose carries, addressable by key — a caller deciding
    #: "did this rule check ANYTHING" must not parse its own output.
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def is_red(self) -> bool:
        return self.severity == "error" and bool(self.violations)


@dataclass
class RuleContext:
    """What a rule may look at. Rule kinds declare which members they need;
    the engine does not fabricate missing ones — a kind finding None where it
    needs data raises RulesError (honest 2), never an empty green.

    `snapshots` is a SECOND door onto other snapshots' own `_index.json`
    payloads, keyed by snapshot NAME — for a kind whose own module SET to
    check lives in a DIFFERENT snapshot than the one `idx`/`graph` are built
    from (a snapshot is only ever compared against the tree it was taken
    of, so `idx` stays that tree's own; a kind needing a second tree's own
    module list, like `map`'s dist-law set, looks it up here by name rather
    than the caller smuggling it in through `idx` itself). Empty by
    default — nothing before this needed a second snapshot at all."""

    repo: Path
    graph: Graph | None = None
    idx: dict | None = None       # snapshot _index.json payload
    descriptor: Any = None
    snapshots: "Mapping[str, dict]" = field(default_factory=dict)
    #: the one language a pack's rule entry reads, set by the engine when it hands over
    language: "str | None" = None


class RuleCheck(Protocol):
    """One kind strategy: validate params at build, check against a context."""

    def __init__(self, rule_id: str, params: dict[str, Any]) -> None: ...

    def check(self, ctx: RuleContext) -> RuleResult: ...


#: kind name -> factory(rule_id, params) -> RuleCheck
_KINDS: dict[str, Callable[[str, dict[str, Any]], RuleCheck]] = {}
#: kind name -> the language ids its check reads (`ALL_LANGUAGES`: whatever the snapshot holds)
_KIND_LANGUAGES: dict[str, frozenset[str]] = {}
ALL_LANGUAGES: frozenset[str] = frozenset({"*"})


def register_kind(name: str, languages: "str | tuple[str, ...] | None" = None) -> Callable:
    """`languages`: the ids the kind's check reads, or `"*"` for a check over the
    snapshot's language-neutral facts (edges, per-module metrics). Required -- a kind
    that reads Python syntax over a tree holding TypeScript would pass in silence. Each
    listed language has a pack whose `kinds:` row (hs-code-languages.yaml) says how it is
    served: the kind's own check, the pack's entry, or why a cause has no meaning there."""
    def deco(factory: Callable[[str, dict[str, Any]], RuleCheck]) -> Callable:
        if name in _KINDS:
            raise RulesError(f"rule kind {name!r} registered twice")
        if not languages:
            raise RulesError(f"kind {name!r} declares no languages: register_kind({name!r}, "
                             f"languages=('python',)) or languages='*'")
        _KIND_LANGUAGES[name] = ALL_LANGUAGES if languages == "*" else frozenset(languages)
        _KINDS[name] = factory
        return factory
    return deco


def kind_names() -> list[str]:
    return sorted(_KINDS)


def kind_languages(name: str) -> frozenset[str]:
    return _KIND_LANGUAGES[name]


def kind_causes(name: str) -> "tuple[str, ...]":
    """The causes `name`'s check reports (its class's `CAUSES`)."""
    return tuple(getattr(_KINDS[name], "CAUSES", ()))


def _records(idx: "dict | None") -> "list[dict]":
    if not idx:
        return []
    return [m for ms in (idx.get("units") or {}).values() for m in ms] + list(idx.get("test_modules") or [])


def _language_unsupported(rule_id: str, kind: str, langs: frozenset[str],
                          idx: "dict | None") -> "Violation | None":
    """One violation naming the modules of a language `kind` cannot read, or None."""
    out = [m for m in _records(idx) if lang_of(m) not in langs]
    if not out:
        return None
    counts: dict[str, int] = {}
    for m in out:
        lang = lang_of(m)
        counts[lang] = counts.get(lang, 0) + 1
    paths = sorted(str(m.get("path") or m["module"]) for m in out)
    reads = ", ".join(sorted(langs))
    return Violation(rule_id, "language_unsupported",
                     "kind %s reads %s; the snapshot holds %s (%s%s) -- declare `languages: [%s]` "
                     "on the rule to check those alone"
                     % (kind, reads, ", ".join("%d %s" % (n, k) for k, n in sorted(counts.items())),
                        ", ".join(paths[:5]), ", ..." if len(paths) > 5 else "", reads),
                     {"languages": counts, "paths": paths})


def _present(idx: "dict | None") -> "frozenset[str]":
    return frozenset(lang_of(m) for m in _records(idx))


def _pack_kind(lang: str, kind: str) -> Any:
    """How the pack `lang` serves `kind` (`lang.base.KindImpl`): its `kinds.<kind>` row, or
    the kind's own check when the row is silent; None for an id the language book does not
    hold."""
    from ..lang import registry
    from ..lang.base import KindImpl
    pack = next((p for p in registry.packs() if p.id == lang), None)
    if pack is None:
        return None
    return pack.kinds.get(kind) or KindImpl()


def _pack_entry(lang: str, kind: str, impl: Any) -> Callable:
    """The callable `impl` names, its engine checked: a pack whose parser is not installed
    refuses with the line that installs it."""
    from ..lang import registry
    pack = next(p for p in registry.packs() if p.id == lang)
    if impl.engine:
        eng = pack.engine(impl.engine)
        gone = registry.missing_modules(eng) if eng is not None else ["engine %s" % impl.engine]
        if gone:
            raise RulesError("kind %s reads %s with the %s engine, and %s is not installed -- install: %s"
                             % (kind, lang, impl.engine, ", ".join(gone),
                                registry.install_hint(eng) if eng is not None else "-"))
    import importlib
    try:
        return getattr(importlib.import_module(str(impl.module)), str(impl.entry))
    except (ImportError, AttributeError) as e:
        raise RulesError("pack %s kinds.%s: %s.%s does not import: %s"
                         % (lang, kind, impl.module, impl.entry, e)) from e


def _not_applicable(rule_id: str, kind: str, lang: str, why: "Mapping[str, str]", reads: "list[str]",
                    idx: "dict | None") -> Violation:
    """The kind has no meaning for `lang`: one violation naming every cause's reason."""
    paths = sorted(str(m.get("path") or m["module"]) for m in _records(idx)
                   if lang_of(m) == lang)
    return Violation(rule_id, "not_applicable",
                     "kind %s has no meaning for %s (%d module(s): %s%s): %s -- declare `languages: [%s]` "
                     "on the rule to check those alone"
                     % (kind, lang, len(paths), ", ".join(paths[:5]), ", ..." if len(paths) > 5 else "",
                        "; ".join("%s: %s" % (c, w) for c, w in sorted(why.items())), ", ".join(reads)),
                     {"language": lang, "causes": dict(why), "paths": paths})


def _narrowed(ctx: RuleContext, langs: "frozenset[str]") -> RuleContext:
    """`ctx` holding only the records of `langs`: a rule declaring `languages:` checks
    those modules alone, its graph rebuilt over them."""
    if not ctx.idx:
        return ctx

    def keep(ms: "list[dict]") -> "list[dict]":
        return [m for m in ms if lang_of(m) in langs]
    units = {u: kept for u, ms in (ctx.idx.get("units") or {}).items() if (kept := keep(ms))}
    idx = {**ctx.idx, "units": units, "test_modules": keep(list(ctx.idx.get("test_modules") or []))}
    graph = None if ctx.graph is None else Graph.from_snapshot(
        idx, ctx.graph.ladder, getattr(ctx.descriptor, "groups", None))
    return replace(ctx, idx=idx, graph=graph)


def _require(params: dict[str, Any], rule_id: str, *keys: str) -> None:
    for k in keys:
        if params.get(k) in (None, "", [], {}):
            raise RulesError(f"rule {rule_id!r}: kind requires param {k!r}")


def require_params(*keys: str) -> Callable:
    """Decorator for factories: declare required params once, validated the
    same way for every kind — a missing param is exit 2 BEFORE any scanning,
    never a silently-skipped rule."""
    def deco(factory):
        def wrapped(rule_id: str, params: dict[str, Any]) -> RuleCheck:
            _require(params, rule_id, *keys)
            return factory(rule_id, params)
        wrapped.__name__ = factory.__name__
        wrapped.CAUSES = getattr(factory, "CAUSES", ())  # type: ignore[attr-defined]
        return wrapped
    return deco


class RulesEngine:
    """Resolve rule dicts into strategies and run them. The only door."""

    def __init__(self, rules: list[dict[str, Any]] | None = None) -> None:
        self._rules: list[tuple[str, RuleCheck, str]] = []
        #: rule id -> (kind, the languages it reads, the languages the rule narrowed to or None)
        self._langs: dict[str, tuple[str, frozenset[str], "frozenset[str] | None"]] = {}
        #: rule id -> (its params, the causes it blocks on)
        self._params: "dict[str, tuple[dict[str, Any], frozenset[str]]]" = {}
        seen: set[str] = set()
        for raw in rules or []:
            if not isinstance(raw, dict):
                raise RulesError(f"rule entry is not a mapping: {raw!r}")
            rid = raw.get("id")
            kind = raw.get("kind")
            if not rid or not kind:
                raise RulesError(f"rule needs non-empty `id` and `kind`: {raw!r}")
            if rid in seen:
                raise RulesError(f"rule id {rid!r} declared twice — one id, one job")
            seen.add(rid)
            factory = _KINDS.get(kind)
            if factory is None:
                raise RulesError(
                    f"rule {rid!r} has unknown kind {kind!r}; known: {', '.join(kind_names())}")
            severity = raw.get("severity", "error")
            if severity not in SEVERITIES:
                raise RulesError(
                    f"rule {rid!r}: severity {severity!r} is not valid — the whole "
                    f"vocabulary is {', '.join(sorted(SEVERITIES))}")
            reads = kind_languages(kind)
            declared = raw.get("languages")
            if declared is not None:
                if not isinstance(declared, list) or not declared or \
                        not all(isinstance(x, str) for x in declared):
                    raise RulesError(f"rule {rid!r}: `languages` is a list of language ids, "
                                     f"got {declared!r}")
                if reads != ALL_LANGUAGES and not set(declared) <= reads:
                    raise RulesError(
                        f"rule {rid!r}: `languages` names {', '.join(sorted(set(declared) - reads))}; "
                        f"kind {kind} reads {', '.join(sorted(reads))}")
            self._langs[rid] = (kind, reads, None if declared is None else frozenset(declared))
            params = {k: v for k, v in raw.items() if k not in ("id", "kind", "languages")}
            check = factory(rid, params)
            blocks = params.get("block")
            self._params[rid] = (params, frozenset(blocks) if isinstance(blocks, list) else frozenset())
            self._rules.append((rid, check, severity))

    def run(self, ctx: RuleContext) -> list[RuleResult]:
        """Each rule over the languages it covers. A kind reading every language runs once.
        Otherwise each language of the snapshot (or of the rule's `languages:`) goes where
        its pack's `kinds:` row sends it: the kind's own check, the pack's entry over that
        language alone, a violation when none of the kind's causes means anything there, or
        `language_unsupported` when the kind does not read it. A cause the pack marks not
        applicable is a note, and a violation for a rule that blocks on it."""
        out: list[RuleResult] = []
        views: "dict[frozenset[str], RuleContext]" = {}

        def view(langs: "frozenset[str]") -> RuleContext:
            if langs not in views:
                views[langs] = _narrowed(ctx, langs)
            return views[langs]

        for rid, check, sev in self._rules:
            kind, reads, narrowed = self._langs[rid]
            base_ctx = ctx if narrowed is None else view(narrowed)
            targets = narrowed if narrowed is not None else _present(ctx.idx)
            if reads == ALL_LANGUAGES or not targets:
                raw = check.check(base_ctx)   # run ONCE: checks may be expensive
                out.append(RuleResult(rule_id=rid, severity=sev, violations=tuple(raw.violations),
                                      notes=tuple(raw.notes), metrics=dict(getattr(raw, "metrics", None) or ())))
                continue
            params, blocks = self._params[rid]
            causes = set(kind_causes(kind))
            own: "set[str]" = set()
            entries: "dict[str, Any]" = {}
            violations: "list[Violation]" = []
            notes: "list[str]" = []
            for lang in sorted(targets):
                impl = _pack_kind(lang, kind) if lang in reads else None
                if impl is None:
                    continue
                na = dict(impl.not_applicable)
                if impl.module is None and na and causes <= set(na):
                    violations.append(_not_applicable(rid, kind, lang, na, sorted(
                        x for x in reads if x != lang and not _whole_na(x, kind, causes)), ctx.idx))
                    continue
                (entries.__setitem__(lang, impl) if impl.module else own.add(lang))
                for cause, why in sorted(na.items()):
                    if cause in blocks:
                        violations.append(Violation(
                            rid, "not_applicable", "rule blocks on %s, which has no meaning for %s: %s -- "
                            "a block on what cannot be checked would pass in silence" % (cause, lang, why),
                            {"language": lang, "cause": cause}))
                    else:
                        notes.append("cause %s not applicable to %s: %s" % (cause, lang, why))
            parts: "dict[str, RuleResult]" = {}
            if own:
                whole = own == set(targets) or not (entries or violations)
                parts["+".join(sorted(own))] = check.check(base_ctx if whole else view(frozenset(own)))
            for lang, impl in entries.items():
                parts[lang] = _pack_entry(lang, kind, impl)(
                    check, params, replace(view(frozenset({lang})), language=lang))
            extra = None if narrowed is not None else _language_unsupported(rid, kind, reads, ctx.idx)
            metrics: "dict[str, Any]" = {}
            if len(parts) == 1:
                metrics = dict(getattr(next(iter(parts.values())), "metrics", None) or ())
            elif parts:
                metrics = {k: dict(getattr(r, "metrics", None) or ()) for k, r in parts.items()}
            out.append(RuleResult(
                rule_id=rid, severity=sev,
                violations=tuple(v for r in parts.values() for v in r.violations) + tuple(violations)
                + ((extra,) if extra else ()),
                notes=tuple(n for r in parts.values() for n in r.notes) + tuple(notes),
                metrics=metrics))
        return out


def _whole_na(lang: str, kind: str, causes: "set[str]") -> bool:
    impl = _pack_kind(lang, kind)
    return impl is not None and impl.module is None and bool(impl.not_applicable) \
        and causes <= set(impl.not_applicable)
