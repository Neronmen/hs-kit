"""Language pack seam — the kernel owns the SHAPE, a pack owns the MEANING.

A pack is one row of the bin's language book (`harness/data/hs-code-languages.yaml`,
read by `lang.registry`): the files it owns, the reader that parses one of them
(`adapter.base.LanguageAdapter`), and the resolver that names a tree's modules and
classifies one parsed file's imports against them. The pipeline asks the pack that
owns a file; it never branches on a language.

    LanguagePack      a row; its reader becomes a bin adapter row
                      (`adapter.registry.load_bin_rows`), its resolver imports lazily
    Resolver          naming + resolution: what a module is called, what an import
                      points at -- language semantics live here, nowhere else
    ClassifiedImports one file's imports split the way every record carries them
    SourceRef         one measurable file, located in the tree shape; its `role`
                      (test | story) is the pack's test convention, decided when the
                      pack names the file and written on the record

WHAT IT CANNOT SEE
    * A pack is trusted bin code: its reader and resolver import in-process. A
      project's own language comes in as a `command:` reader (`adapter.book`), run
      only in a trusted repo.
"""
from __future__ import annotations

import fnmatch
import importlib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Protocol

from .errors import AdapterError


#: a reader's `problems` kinds meaning a region of the file did not parse -- the
#: tree-sitter reader's `ERROR`/`MISSING`, the compiler's `syntax`, a reader's own
#: `EXCEPTION`; what it read around one is not the whole file
BROKEN_PROBLEMS = frozenset({"ERROR", "MISSING", "syntax", "EXCEPTION"})


class LanguageError(AdapterError):
    """A language book row, or what it names, is outside the contract."""


@dataclass(frozen=True)
class SourceRef:
    """One measurable file, located in the tree shape (old `discover()` row)."""

    path: Path
    module: str
    root: str              # root id
    unit: str               # "<root-id>/<unit-name>"
    unit_name: str
    payload: dict[str, Any] = field(default_factory=dict)
    #: the pack that named it; a Python record carries no `lang` key
    lang: str = "python"
    #: "test" | "story" by the pack's own test convention, None for a source (and for
    #: every Python file: Python's convention is `FilesLayout`'s path predicate)
    role: "str | None" = None


@dataclass(frozen=True)
class ClassifiedImports:
    module_level: "set[str]"
    function_local: "set[str]"
    external: "set[str]"
    type_only: "set[str]"
    ambiguous: "set[tuple[str, tuple[str, ...]]]"
    #: (specifier, reason) the resolver could not place; a pack that never leaves
    #: one unplaced (Python) never fills it
    unresolved: "frozenset[tuple[str, str]]" = frozenset()
    #: what the record says beside an unplaced (specifier, reason) -- `target_pkg`,
    #: `candidates`, `notes`
    unresolved_detail: "dict[tuple[str, str], dict[str, Any]]" = field(default_factory=dict)
    #: what the record says beside its edges about a package boundary each crosses
    #: (`import_flags`); a pack without packages (Python) never fills it
    flags: "tuple[dict[str, Any], ...]" = ()


@dataclass(frozen=True)
class Named:
    """What one pack's walk of a tree found: its measurable files, its namespace
    roots, notes, and the census a reader of the snapshot needs beside the modules
    -- `files_seen` (the denominator), `skipped`, `ignored_skipped` -- with the files
    it saw but did not parse (`skipped_files`: {path, bytes, reason})."""

    sources: "list[SourceRef]"
    ns_roots: "set[str]" = field(default_factory=set)
    notes: "list[str]" = field(default_factory=list)
    census: "dict[str, Any]" = field(default_factory=dict)
    skipped_files: "list[dict[str, Any]]" = field(default_factory=list)
    #: what `classify` reads that the walk already computed (kept in the import
    #: context's `tables`, never written to the snapshot)
    tables: "dict[str, Any]" = field(default_factory=dict)


def build_symbol_entries(parsed: "Any") -> "list[dict]":
    """The per-module `symbols` list a snapshot record carries -- one dict
    per top-level func/class (`name`/`kind`/`lines`/`sha`/`refs`, plus
    `bases` for a class that has any), methods nested the same way. Factored out of the
    pipeline's per-file loop (the ONE place that used to build this shape) so a caller
    measuring a SINGLE file
    outside a full pipeline pass -- `codegraph._core.snapshot_bridge`, for a
    test file living outside every declared root -- builds the IDENTICAL
    shape without re-implementing it. `parsed` is one adapter's
    `ModuleSymbols` (`adapter.parse()`'s own return); this function reads
    only `.symbols`, never re-parses anything."""
    syms: list[dict] = []
    for sym in parsed.symbols:
        entry: dict = {"name": sym.name, "kind": sym.kind,
                       "lines": [sym.lines[0], sym.lines[1]], "sha": sym.sha,
                       "refs": list(sym.refs)}
        if sym.bases:
            entry["bases"] = list(sym.bases)
        if sym.react:
            entry["react"] = {k: list(v) if isinstance(v, tuple) else v for k, v in sym.react}
        if sym.methods:
            entry["methods"] = [
                {"name": m.name, "kind": m.kind,
                 "lines": [m.lines[0], m.lines[1]],
                 "sha": m.sha, "refs": list(m.refs)}
                for m in sym.methods
            ]
        syms.append(entry)
    return syms


class Resolver(Protocol):
    """Module naming + import resolution for one language. `ctx` is the
    pipeline's `ImportContext` (the tree's module set and the pack's prepared
    tables)."""

    def name_modules(self, repo: Path, roots: list, descriptor: Any, payload: Any) -> Named: ...

    def prepare(self, repo: Path, sources: "list[SourceRef]", roots: list,
                import_roots: "tuple[str, ...]") -> "dict[str, Any]": ...

    def classify(self, parsed: Any, ctx: Any) -> ClassifiedImports: ...

    def module_at(self, ctx: Any, rel_path: str) -> "str | None": ...

    def symbol_entries(self, parsed: Any) -> "list[dict]": ...

    def default_unit(self, rel_path: str, root_path: str) -> str:
        """The unit a file of this language belongs to when no declared
        `languages.<id>.units` rule matches it (`lang.unit_policy`); `root_path` is
        its root's repo-relative directory. Asked of a pack whose modules are path
        ids; a Python unit is its root's first directory, named while its modules are."""
        ...


def _import(ref: "tuple[str, str]", what: str) -> Any:
    mod, cls = ref
    try:
        klass = getattr(importlib.import_module(mod), cls)
    except (ImportError, AttributeError) as e:
        raise LanguageError("%s %s.%s does not import: %s" % (what, mod, cls, e)) from e
    if not isinstance(klass, type):
        raise LanguageError("%s %s.%s is not a class" % (what, mod, cls))
    return klass


@dataclass(frozen=True)
class NpmPackage:
    """An npm package an engine runs, pinned by version and lockfile integrity; `pin`
    names the shipped `<pin>.pin.json` + `<pin>.pin.lock.json` pair (relative to
    harness/scripts) it is installed from."""

    name: str
    version: str
    integrity: str
    pin: str


@dataclass(frozen=True)
class Engine:
    """One way a pack reads its files (`engines.<name>` of a row): its reader, what
    that reader needs -- Python modules, a Node.js version, pinned npm packages -- and
    the line that installs them."""

    name: str
    reader_ref: "tuple[str, str]"
    requires_python: "tuple[str, ...]" = ()
    install: str = ""
    #: a `>=X.Y[.Z]` floor on the `node` the reader runs, or "" for none
    requires_node: str = ""
    requires_npm: "tuple[NpmPackage, ...]" = ()
    #: what this engine computes beyond its pack's own `capabilities`
    capabilities: "frozenset[str]" = frozenset()


@dataclass(frozen=True)
class CopySpec:
    """How a test run's copy of the tree gets the pack's installed dependencies (the
    bin's book only, never a repo's): beside each listed `manifest`, the real `link`
    directory is mirrored entry by entry (`codegraph.test.link_farm`); a hidden entry
    is mirrored only when `keep_hidden` names it, so a tool's cache starts empty."""

    manifest: str
    link: str
    keep_hidden: "tuple[str, ...]" = ()


@dataclass(frozen=True)
class VerbImpl:
    """How a pack serves one hs-code verb (`verbs.<domain>.<verb>` of a row): the verb's own
    code (no `module`), or the pack's entry point and, when only one engine computes it,
    that engine."""

    module: "str | None" = None
    entry: "str | None" = None
    engine: "str | None" = None


@dataclass(frozen=True)
class KindImpl:
    """How a pack serves one `graph rules` kind (`kinds.<kind>` of a row): the kind's own
    check (`{}`), the pack's entry point taking `(check, params, ctx)` and, when it parses
    with one engine's wheels, that engine; `not_applicable` maps a cause the kind reports to
    why it has no meaning here. With `not_applicable` and no `module`, the whole kind has
    none."""

    module: "str | None" = None
    entry: "str | None" = None
    engine: "str | None" = None
    not_applicable: "Mapping[str, str]" = field(default_factory=dict, compare=False, hash=False)


#: `api_diff:` when a row declares none
API_DIFF_DEFAULT = {"names_bind": True, "types_bind": False, "snapshot_surface": True}
#: `pkgsync:` when a row declares none
PKGSYNC_DEFAULT: "dict[str, Any]" = {"not_applicable": {}, "builtins": (), "implicit_jsx": False}
#: `tests_classify:` when a row declares none
TESTS_CLASSIFY_DEFAULT: "dict[str, Any]" = {
    "io_imports": (), "marker": None, "live": (), "unit_home": "tests_dir",
    "move_command": "git mv {src} {dst}", "helper_globs": (), "helper_import": None}


@dataclass(frozen=True)
class LanguagePack:
    """One row of the language book. A pack reads its files with its own `reader`,
    or with the engine a project names (`languages.<id>.engine`) among `engines`."""

    id: str
    include: "tuple[str, ...]"
    exclude: "tuple[str, ...]"
    reader_ref: "tuple[str, str] | None"
    resolver_ref: "tuple[str, str]"
    capabilities: "frozenset[str]" = frozenset()
    offer: bool = False
    stamp: "tuple[str, ...]" = ()
    #: the keys a project may set under `languages.<id>:` in its `codemap.yaml`
    options: "tuple[str, ...]" = ()
    engines: "tuple[Engine, ...]" = ()
    copy: "CopySpec | None" = None
    #: "<domain>.<verb>" -> how this pack serves that hs-code verb; a verb absent here is
    #: one the pack does not serve, whatever the verb's row says
    verbs: "Mapping[str, VerbImpl]" = field(default_factory=dict, compare=False, hash=False)
    #: how a line of this language carries a comment: {"line": (prefix, ...), "block":
    #: ((open, close), ...)} -- what a text scan cuts before it searches a line
    comments: "Mapping[str, tuple]" = field(default_factory=lambda: {"line": (), "block": ()},
                                            compare=False, hash=False)
    #: a regex, `{name}` standing for the escaped name, matching the line that defines it
    defines: "str | None" = None
    #: what the LanguageService session of this pack reads from the book (`group_options`,
    #: `jsx_options`, `jsx_files`); empty for a pack with no service
    languageservice: "Mapping[str, Any]" = field(default_factory=dict, compare=False, hash=False)
    #: how `change api-diff` judges this pack's signatures: `names_bind` (a parameter's name is
    #: part of the call), `types_bind` (its type is), `snapshot_surface` (a snapshot records
    #: enough of the surface to compare)
    api_diff: "Mapping[str, bool]" = field(default_factory=lambda: dict(API_DIFF_DEFAULT), compare=False, hash=False)
    #: how the `test` verbs read this pack's test files: `io_imports` (an import marking
    #: external I/O), `marker` (a one-group regex naming a test's markers; None: none),
    #: `live` (the markers meaning live), `unit_home` (`tests_dir`: the dist's tests dir;
    #: `unit_dir`: the touched unit's own directory), `move_command` (`{src}`/`{dst}`),
    #: `helper_globs` (a test helper's basenames), `helper_import` (a regex, `{stem}` for the
    #: escaped helper stem, matching an import of it)
    tests_classify: "Mapping[str, Any]" = field(default_factory=lambda: dict(TESTS_CLASSIFY_DEFAULT),
                                                compare=False, hash=False)
    #: how `check pkgsync` reads this pack's manifests: `not_applicable` ({law: why} for the
    #: laws its manifest gives no meaning), `builtins` (module names the runtime ships),
    #: `implicit_jsx` (a JSX file imports its JSX runtime)
    pkgsync: "Mapping[str, Any]" = field(default_factory=lambda: dict(PKGSYNC_DEFAULT), compare=False, hash=False)
    #: the version spec a workspace package declares a sibling by, per package manager
    #: (`workspace.WorkspaceMap.manager`); a manager absent has none the harness writes
    workspace_protocol: "Mapping[str, str]" = field(default_factory=dict, compare=False, hash=False)
    #: rule kind -> how this pack serves `graph rules` for it; a kind absent here is one the
    #: pack does not serve, unless the kind reads every language
    kinds: "Mapping[str, KindImpl]" = field(default_factory=dict, compare=False, hash=False)
    #: (module, entry) of the context manager reading a module's importers for
    #: `graph importers --symbol`; None: the query's own Python reader
    symbol_uses: "tuple[str, str] | None" = None
    _cache: "dict[str, Any]" = field(default_factory=dict, compare=False, repr=False, hash=False)

    def owns(self, path: "Path | str") -> bool:
        name = PurePosixPath(str(path)).name
        return (any(fnmatch.fnmatchcase(name, g) for g in self.include)
                and not any(fnmatch.fnmatchcase(name, g) for g in self.exclude))

    def suffixes(self) -> "tuple[str, ...]":
        """The `Path.suffix` of each include glob -- the key a reader is found by."""
        return tuple(dict.fromkeys(PurePosixPath(g).suffix.lower() for g in self.include))

    def engine(self, name: str) -> "Engine | None":
        return next((e for e in self.engines if e.name == name), None)

    def resolver(self) -> Resolver:
        if "resolver" not in self._cache:
            self._cache["resolver"] = _import(self.resolver_ref,
                                              "language %r resolver" % self.id)()
        return self._cache["resolver"]

    def config_inputs(self, repo: Path, descriptor: Any) -> "tuple[str, ...]":
        """Repo files outside the measured roots whose content changes how this pack
        names and resolves `descriptor`'s tree (a resolver's `config_inputs`; none by
        default) -- part of the dirty scope, so an uncommitted edit to one is seen."""
        fn = getattr(self.resolver(), "config_inputs", None)
        return tuple(fn(repo, list(getattr(descriptor, "roots", ()) or ()), descriptor)) if fn else ()
