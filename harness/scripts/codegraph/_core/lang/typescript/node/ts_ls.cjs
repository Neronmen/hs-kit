// The TypeScript LanguageService of `ts_bridge.cjs`: one session per process, over the tree
// the caller lists (never the disk around it), with the pinned compiler's own lib.
//
//   {"op": "ls_open", "root", "files": [rel], "workspaces": {name: rel dir}, "projects": [rel
//    tsconfig], "loose": [rel], "group_options": [], "jsx_options": [], "jsx_files": [glob],
//    "code_suffixes": [".ts", ...], "mock_calls": ["vi.mock", ...], "packages": [rel dir],
//    "package_exports": {name: exports}, "ignored": [rel], "builds": [rel dir]}
//      -> {"groups": [{"projects", "fingerprint"}], "files", "held": [rel], "outside": [rel], "lib_files", "unresolved":
//          [{"file", "line", "spec"}], "loose_unresolved", "unbuilt": [{"file", "line", "spec", "package", "names"}],
//          "built": [{"path", "source"}], "resolutions": [mode], "unread":
//          [rel], "notes", "stats"} | {"refused": {"reason", ...}}
//      Host: `files` (+ an in-memory overlay), `node_modules/<workspace name>` mapped to the
//      package's directory; every other path does not exist. Each tsconfig is parsed once
//      per overlay generation (`stats.config_parses`). Projects must agree on
//      `group_options`; those holding a `jsx_files` root on `jsx_options` too -- else
//      refused, naming the option and two projects. One service: the union of the
//      projects' files and `loose`, options of the first project with a JSX root (else the
//      first), emit off, each project a reference whose outputs redirect to its sources.
//      `unresolved`: an import of a tree file, relative or of a workspace package, the
//      compiler resolves nowhere -- except one whose last segment's suffix is no code suffix,
//      that no `<spec><code suffix>` file of the tree answers and (a workspace subpath) whose
//      `exports` key names no code leaf (a stylesheet, an image) -- or resolves only through a
//      redirect to the sources of a project the importing file's projects do not reference --
//      of a file a project owns, or of one no project owns when a listed file answers the spec
//      (as written, with a code suffix, or as an index) or the package's `exports` has a key
//      for the subpath (any condition, a `*` key included) with a file of the tree behind a
//      leaf (listed, built from a source, or its `.ts` twin); a subpath whose every leaf is an
//      asset is none. One whose key names code no file of the tree is behind, from any file,
//      lands in `unbuilt` with the package's directory (a build the service does not read
//      makes it) and the names it reads of it (`names`; null: every one); any other of a file
//      no project owns lands in `loose_unresolved`. `ignored`:
//      the listed files a `.gitignore` of the tree matches (committed anyway). `builds`: the
//      packages that build (a row of the pack's build-signal table, theirs or an ancestor
//      package's), whose output may land anywhere in them. `held`: the listed files the program reads. `built`: a listed output of a build config (a project's, or a
//      `tsconfig.<x>.json` beside it; in place or under `outDir`) or a declaration file beside
//      a project's source -- never read, never edited -- with the source it is built from. `unread`: a listed file whose
//      code suffix is in another case (`x.MJS`), which no compiler reads. `resolutions`: the
//      module resolution each project's program runs under, as the compiler derives it
//      (`getEmitModuleResolutionKind`: a mode it defaults when none is declared), lower case.
//   {"op": "references", "file", "line", "end"?, "name"}
//      -> {"refs": [{"file", "line", "definition", "enclosing": {"name", "line"} | null}]}
//         or {"refused": why} when no such declaration is there (the snapshot is older).
//      The declaration of `name` on `line..end` (`default`: the `default` keyword of an export
//      default); `enclosing` is the top-level declaration around a reference (a class member
//      by its bare name, `default` for an export default), null at module level.
//   {"op": "classify", "file", "offsets": [utf-8 byte offset]}
//      -> {"hits": [{"kind": "code" | "string" | "comment", "enclosing"}]}
//   {"op": "check_name", "name"} -> {"identifier", "reserved"}  (no session needed)
//   {"op": "declarations", "name", "in"?, "line"?}
//      -> {"decls": [{"file", "line", "kind", "container", "exported"}]}: the compiler's
//      navigate-to items named exactly `name` (no alias, no lib or .d.ts file), one per file
//      and line; `exported` when the item carries the `export` modifier.
//   {"op": "rename", "file", "line", "name", "new", "keep_public", "col"?}
//      -> {"files": [{"path", "renamed", "text"}], "scanned"} | {"refused": [{"path", "why"}]}
//         | {"cannot": why}. The position is `name` declared on `line` (or `col`, UTF-16, of
//      it); the compiler must be able to rename it and its trigger span must read `name`.
//      Edits are deduplicated; two edits at one span, overlapping edits, or `new` already
//      bound at module scope in a file receiving an edit refuse; else they are applied onto
//      the overlay, here, in UTF-16 offsets.
//   {"op": "diagnostics"} -> {"diagnostics": [{"project", "file", "code", "message"}]}: errors
//      of every project's own program (redirecting its references to their sources, files
//      recomputed on the overlay) and of the code files no project owns (`<loose>`); the
//      root's own path cut out of each message.
//   {"op": "residuals", "decl_file", "name"} -> {"residuals": [{"path", "line", "kind",
//      "detail"}]} in the files reaching `decl_file` (an import, or a re-export chain):
//      `require-destructure`, `mock-factory` (a `mock_calls` callee), `untyped-member` (`name`
//      as a member of an any-typed value), `jsdoc-link`.
//   {"op": "file_rename", "pairs": [[src, dst]]} (a file or a directory each)
//      -> {"files": [{"path", "edits", "text"}], "moved": [[old, new]], "residuals", "scanned"}
//         | {"refused": [{"path", "why", "key"?}]}. The compiler's edits for every pair on
//      the tree as it stands, deduplicated like a rename's; an edit changing a non-relative
//      specifier is refused (`key: public_specifier`). Applied onto the overlay (each file
//      moved, the edits keyed by its old path); then every import of an edited or moved
//      file, or landing on a moved one, must land where it landed, moved along -- else
//      refused. `residuals`: `mock-path`, a `mock_calls` callee whose path no longer lands.
//   {"op": "statement_of", "file", "name"} -> {"statement": {"start", "end", "kind", "names",
//      "default", "type_only"} | null}: the top-level statement binding `name` (`default`:
//      the default export).
//   {"op": "move_symbol", "src", "name", "dst"} -> {"files": [{"path", "new", "text"}],
//      "bridged", "notes", "residuals"} | {"refused": [...]} | {"cannot": why}. The
//      compiler's "Move to file" of that statement (refused where it is not offered, for a
//      default export, or where `dst` already binds `name`), indent, line ending and quote
//      read off `src`; every exported name it declares re-exported from `src` (`export type`
//      for a type-only one). `residuals`: `bridge-cycle` (`dst` importing `src` back),
//      `mock-path` (a mock of `src`). Applied onto the overlay.
//   {"op": "export_surface", "entries": [{"key", "leaves": [rel]}]} -> {"entries": [{"key", "file" |
//      null, "script"?, "symbols": [{"name", "kind", "decl_file", "params"?, "ret"?, "members"?, "type"?}]}]}:
//      each entry read at its first leaf with a source (as `sources_of` reads it), else the
//      first the tree holds as published -- a leaf that is no module (a script: a CDN's UMD or
//      IIFE bundle) skipped; null when none (`script`: the first such leaf, a file the tree
//      holds that is no module). A function one row per call
//      signature (`name#k` past the first) with `params` {name, optional, rest, type}; an
//      interface or type its `members` {name, optional, type} (a type also its expanded text);
//      a class its public methods as `Class.method`; any other value its type.
//   {"op": "sources_of", "leaves": [rel], "ignored": [rel]} -> {"sources": [[rel] | null]}: the
//      sources each package leaf names, as `export_surface` reads it (`leafSource`): the file a
//      build config builds it from, committed or not, the leaf a project owns or its `.ts`
//      twin, a listed file no build writes; a `*` leaf, every source whose output it matches;
//      [] for a leaf naming no code file, or a code file not listed that nothing would write;
//      null for a code leaf whose source is unknown -- where a build writes (`builtHere`; not
//      listed: under an `outDir`/`declarationDir`, `ignored` by a rule of the repo, mirroring
//      a source, or in a package that `builds`).
//   {"op": "unbuilt_of", "file", "line", "end"?, "col"?, "name"} -> {"rows": [{"file", "line",
//      "spec", "package"}]}: the `unbuilt` imports reading the declaration of `name` there: a
//      statement of its module, when an export of that package's modules under a name the
//      import reads (any, for a namespace import) is that declaration, re-exports followed
//      into any package; any other declaration (a member, a property), when its package is
//      that package or one declaring an export of it.
//   {"op": "exports_of", "file"} -> {"names": [name]}: what the module exports, re-exports
//      (`export *`, `export { x } from`) followed.
//   {"op": "blocks", "file"} -> {"blocks": [{"line", "end_line", "kind", "names", "exported",
//      "default", "type_only", "reads"}], "imports": [{"line", "end_line", "text", "spec",
//      "landing", "type_only", "default", "namespace", "names": [{"name", "alias",
//      "type_only"}]}]}: each top-level statement but an import, from its first leading
//      comment to its end (`reads`: the file's top-level and imported names its code reads,
//      its own excepted); each import with where it lands.
//   {"op": "overlay", "files": {rel: text | null}}: texts the service reads in place of the
//      tree's (null: the file is gone). {"op": "reset"}: the overlay dropped.
//   Every answer carries `stats` (the session's tsconfig parses so far).
//
// Lines count `\n` only, as the kernel does.
//
// WHAT IT CANNOT SEE
//   * A reference at module level (an import, a re-export, a call in a module-level
//     callback) has no enclosing declaration: it is no caller.
//   * A class member is keyed by its bare name: two classes of one file with the same
//     method name are one key.
//   * A reference through a third-party type that does not resolve (nothing installed).
//   * A file git does not list; `moduleResolution nodenext`, `customConditions` and a
//     package's `imports` (`#x`) unmeasured; file names compared case-sensitively.
//   * A relative import with a non-code suffix of a file git does not list (generated
//     code, `./gen.service` when `gen.service.ts` is ignored) reads as an asset; a code
//     import of such a file is refused as unresolved.
//   * `file_rename` computes each pair on the tree before any move: two pairs editing one
//     span (a file moved with the target of its own import) refuse instead of composing.
"use strict";

const fs = require("fs");
const path = require("path");

const EMIT = ["rootDir", "outDir", "composite", "declaration", "declarationMap", "emitDeclarationOnly",
  "tsBuildInfoFile", "incremental"];

module.exports = function lsOps(ts, mappedIn) {
  // Read off the compiler on first use, never at load: the bridge loads this for every op.
  const K = ts.SyntaxKind;
  let libDir = null;
  const isLib = (p) => p.startsWith((libDir = libDir || path.dirname(ts.getDefaultLibFilePath({}))) + path.sep);
  let S = null;

  // A condition of the tree read (a file it does not hold, one it cannot read), not a fault of
  // the bridge: `ts_bridge.cjs` answers it as `{error, tree: true}`, refused at the verb.
  const treeError = (msg) => Object.assign(new Error(msg), { tree: true });
  // Edits applied from the end, one offset's edits in reverse array order, as
  // `ts.textChanges.applyChanges` does: an insertion before a deletion at the same offset survives it.
  const fromEnd = (edits, startOf) => [...edits].reverse().sort((a, b) => startOf(b) - startOf(a));

  const globRe = (g) => new RegExp("^" + g.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*")
    .replace(/\?/g, ".") + "$");

  function tree(req) {
    const root = req.root;
    const disk = new Set(req.files || []);
    const overlay = new Map();
    const versions = new Map();
    const T = { root, ws: new Map(Object.entries(req.workspaces || {})), gen: 0, cache: null };
    T.view = () => {
      if (!T.cache || T.cache.gen !== T.gen) {
        const files = new Set(disk);
        for (const [k, v] of overlay) { if (v === null) files.delete(k); else files.add(k); }
        const dirs = new Set();
        for (const f of files) {
          for (let d = path.posix.dirname(f); d !== "." && !dirs.has(d); d = path.posix.dirname(d)) dirs.add(d);
        }
        T.cache = { gen: T.gen, files, dirs };
      }
      return T.cache;
    };
    T.relOf = (p) => path.relative(root, p).split(path.sep).join("/") || ".";
    T.abs = (rel) => path.join(root, rel);
    T.inTree = (p) => { const m = mappedIn(T, T.relOf(p)); return m.path !== undefined && !m.path.startsWith("..") ? m.path : null; };
    const readDisk = (rel) => {
      try { return fs.readFileSync(T.abs(rel), "utf8"); } catch (e) { throw treeError(`cannot read ${rel}: ${e.code || e.message}`); }
    };
    const readRel = (rel) => (overlay.has(rel) ? (overlay.get(rel) === null ? undefined : overlay.get(rel))
      : disk.has(rel) ? readDisk(rel) : undefined);
    T.fileExists = (p) => { if (isLib(p)) return fs.existsSync(p); const r = T.inTree(p); return r !== null && T.view().files.has(r); };
    T.readFile = (p) => { if (isLib(p)) return fs.readFileSync(p, "utf8"); const r = T.inTree(p); return r === null ? undefined : readRel(r); };
    T.directoryExists = (p) => {
      if (isLib(p)) return fs.existsSync(p);
      const m = mappedIn(T, T.relOf(p));
      if (m.nm) return T.ws.size > 0;
      if (m.scope) return [...T.ws.keys()].some((k) => k.startsWith(m.scope + "/"));
      return m.path !== undefined && (m.path === "." || T.view().dirs.has(m.path));
    };
    T.realpath = (p) => { if (isLib(p)) return p; const r = T.inTree(p); return r !== null ? T.abs(r) : p; };
    T.entries = (p) => {
      const r = T.inTree(p);
      if (r === null) return { files: [], directories: [] };
      const pre = r === "." ? "" : r + "/";
      const { files, dirs } = T.view();
      const pick = (set) => [...set].filter((x) => x.startsWith(pre) && !x.slice(pre.length).includes("/"))
        .map((x) => x.slice(pre.length));
      return { files: pick(files), directories: pick(dirs) };
    };
    T.getDirectories = (p) => T.entries(p).directories;
    T.readDirectory = (r, ext, ex, inc, depth) => ts.matchFiles(r, ext, ex, inc, true, root, depth, T.entries, T.realpath);
    T.version = (p) => String(versions.get(p) || 0);
    T.set = (rel, text) => { overlay.set(rel, text); T.gen++; versions.set(T.abs(rel), (versions.get(T.abs(rel)) || 0) + 1); };
    T.reset = () => { for (const rel of [...overlay.keys()]) { overlay.delete(rel); versions.set(T.abs(rel), (versions.get(T.abs(rel)) || 0) + 1); } T.gen++; };
    return T;
  }

  function parsed(abs) {
    const hit = S.memo.get(abs);
    if (hit && hit.gen === S.tree.gen) return hit.pc;
    S.stats.config_parses++;
    const T = S.tree;
    const host = { useCaseSensitiveFileNames: true, fileExists: T.fileExists, readFile: T.readFile,
      readDirectory: T.readDirectory };
    const pc = ts.parseJsonSourceFileConfigFileContent(ts.readJsonConfigFile(abs, T.readFile), host,
      path.dirname(abs), undefined, abs);
    S.memo.set(abs, { gen: T.gen, pc });
    return pc;
  }

  function lineStarts(text) {
    const out = [0];
    for (let i = 0; i < text.length; i++) if (text.charCodeAt(i) === 10) out.push(i + 1);
    return out;
  }
  function lineOf(sf, pos) {
    if (!sf.__lines) sf.__lines = lineStarts(sf.text);
    let lo = 0, hi = sf.__lines.length - 1;
    while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (sf.__lines[mid] <= pos) lo = mid; else hi = mid - 1; }
    return lo + 1;
  }

  function canon(o, k) {
    if (k === "paths") return o.paths === undefined ? undefined : { paths: o.paths, base: o.pathsBasePath };
    return o[k];
  }

  function groups(projects, req) {
    const jsx = (req.jsx_files || []).map(globRe);
    const hasJsx = (p) => p.pc.fileNames.some((f) => jsx.some((r) => r.test(path.basename(f))));
    const keyOf = (p, keys) => { const fp = {}; for (const k of keys) { const v = canon(p.pc.options, k); if (v !== undefined) fp[k] = v; } return fp; };
    const first = (keys, set) => {
      const base = set[0];
      for (const p of set.slice(1)) {
        for (const k of keys) {
          if (JSON.stringify(canon(base.pc.options, k)) !== JSON.stringify(canon(p.pc.options, k))) return { k, a: base, b: p };
        }
      }
      return null;
    };
    const diff = first(req.group_options || [], projects) || first(req.jsx_options || [], projects.filter(hasJsx));
    if (diff) {
      return { refused: { reason: `projects disagree on \`${diff.k}\` (${diff.a.rel}, ${diff.b.rel}): one `
        + "LanguageService cannot read both", option: diff.k, projects: [diff.a.rel, diff.b.rel] } };
    }
    return { groups: projects.length ? [{ projects: projects.map((p) => p.rel), fingerprint: keyOf(projects[0], req.group_options || []) }] : [],
      lead: projects.find(hasJsx) || projects[0] };
  }

  function noEmit(o) {
    const out = Object.assign({}, o);
    for (const k of EMIT) delete out[k];
    out.noEmit = true;
    return out;
  }

  function serviceOver(names, options, refs) {
    const T = S.tree;
    const host = {
      getScriptFileNames: () => names,
      getScriptVersion: T.version,
      getScriptSnapshot: (f) => { const x = T.readFile(f); return x === undefined ? undefined : ts.ScriptSnapshot.fromString(x); },
      getCompilationSettings: () => options,
      getCurrentDirectory: () => T.root,
      getDefaultLibFileName: (o) => ts.getDefaultLibFilePath(o),
      fileExists: T.fileExists, readFile: T.readFile, directoryExists: T.directoryExists, realpath: T.realpath,
      getDirectories: T.getDirectories, readDirectory: T.readDirectory, useCaseSensitiveFileNames: () => true,
    };
    if (refs && refs.length) {
      host.getProjectReferences = () => refs;
      host.useSourceOfProjectReferenceRedirect = () => true;
      host.getParsedCommandLine = (f) => parsed(f);
    }
    return ts.createLanguageService(host, S.registry);
  }

  // A file no project covers is still read (`allowJs`): a `.js` importer the compiler
  // left out would keep the old name after a rename, and no check would see it.
  const looseOptions = (lead) => noEmit(Object.assign({}, lead ? lead.pc.options : {}, { allowJs: true }));

  function service(projects, lead, loose) {
    const names = [...new Set(projects.flatMap((p) => p.pc.fileNames).concat(loose.map(S.tree.abs)))];
    const options = loose.length ? looseOptions(lead) : noEmit(lead ? lead.pc.options : { allowJs: true });
    return { svc: serviceOver(names, options, projects.map((p) => ({ path: p.abs }))), names };
  }

  const splitName = (spec) => spec.split("/").slice(0, spec.startsWith("@") ? 2 : 1).join("/");
  const isRelative = (spec) => spec === "." || spec === ".." || spec.startsWith("./") || spec.startsWith("../");

  // The projects a project reaches through `references`, itself included: the sources a
  // project-reference redirect may hand its files.
  function reach(projects) {
    const byAbs = new Map(projects.map((p) => [p.abs, p]));
    const refsOf = (p) => (p.pc.projectReferences || []).map((r) => (r.path.endsWith(".json") ? r.path
      : path.join(r.path, "tsconfig.json")));
    const out = new Map();
    for (const p of projects) {
      const seen = new Set([p.abs]);
      const todo = [p];
      while (todo.length) for (const r of refsOf(todo.pop())) if (!seen.has(r)) { seen.add(r); if (byAbs.has(r)) todo.push(byAbs.get(r)); }
      out.set(p.abs, seen);
    }
    return out;
  }

  // An import the service resolves to a project's output (no file of the tree: the sources
  // stand in for it) when the importing file's own projects do not reference that project --
  // their own compiler resolves it nowhere.
  function redirectOnly(sf, target, projects, reaches) {
    if (S.tree.fileExists(target)) return false;
    const under = (d) => d && target.startsWith(d + path.sep);
    const homes = projects.filter((p) => under(p.pc.options.declarationDir) || under(p.pc.options.outDir));
    const owners = projects.filter((p) => p.files.has(sf.fileName));
    if (!owners.length || !homes.length) return false;
    return !owners.some((o) => homes.some((h) => reaches.get(o.abs).has(h.abs)));
  }

  // The tree path `spec` names from `from`: relative, or under a workspace package's directory.
  function specPath(from, spec) {
    const T = S.tree;
    const name = splitName(spec);
    return isRelative(spec) ? T.inTree(path.resolve(path.dirname(from), spec))
      : T.ws.has(name) ? path.posix.normalize(path.posix.join(T.ws.get(name), spec.slice(name.length))) : null;
  }

  // The leaves of the workspace package's `exports` key publishing the subpath `spec` names
  // (exact, else a `*` key matching it, its match put in for each `*` of a leaf), whatever
  // conditions it nests; null when no key does, or the key's every target is `null` (the
  // subpath excluded: nothing published).
  function exportsLeaves(spec) {
    const name = splitName(spec);
    let map = S.exportsOf[name];
    if (map === undefined || map === null) return null;
    if (typeof map !== "object" || Array.isArray(map) || !Object.keys(map).some((k) => k.startsWith("."))) map = { ".": map };
    const sub = "." + spec.slice(name.length);
    const star = (k) => { const [h, t] = k.split("*"); return k.split("*").length === 2 && sub.length >= h.length + t.length
      && sub.startsWith(h) && sub.endsWith(t); };
    const key = Object.prototype.hasOwnProperty.call(map, sub) ? sub : Object.keys(map).find(star);
    if (key === undefined) return null;
    const [h, t] = key.split("*");
    const hit = key.includes("*") ? sub.slice(h.length, sub.length - t.length) : null;
    const out = [];
    (function walk(n) {
      if (typeof n === "string") out.push(hit === null ? n : n.split("*").join(hit));
      else if (n && typeof n === "object") Object.values(n).forEach(walk);
    })(map[key]);
    return out.length ? out : null;
  }

  // A package leaf of `spec`'s package as a tree path.
  const leafPath = (spec, leaf) => path.posix.normalize(path.posix.join(S.tree.ws.get(splitName(spec)), leaf));
  // The `.ts` a project owns beside a `.js` path (`./src/x.js` naming `src/x.ts`, as the compiler resolves it).
  function twinOf(rel) {
    const stem = S.tree.abs(rel).replace(/\.[^./]+$/, "");
    return S.codeSuffixes.map((x) => stem + x).find((f) => S.owned.has(f) && !DECL.test(f)) || null;
  }
  // A file of the tree stands behind the path: listed, or the source a build config builds it
  // from, or its `.ts` twin.
  const behind = (rel) => S.tree.view().files.has(rel) || outputs().has(S.tree.abs(rel)) || twinOf(rel) !== null;

  // A listed file at the path `spec` names from `from` -- as written, with a code suffix, or
  // as a directory's index -- relative or under a workspace package's directory; or a subpath
  // that package's `exports` publishes with a file of the tree behind a leaf.
  function answered(from, spec) {
    const T = S.tree;
    const at = specPath(from, spec);
    if (at === null) return false;
    const leaves = isRelative(spec) ? null : exportsLeaves(spec);
    if (leaves && leaves.some((l) => behind(leafPath(spec, l)))) return true;
    const stem = at.replace(/\.[cm]?js$/, "");
    return [at, stem].some((b) => T.view().files.has(b) || S.codeSuffixes.some((x) => T.view().files.has(b + x)
      || T.view().files.has(b + "/index" + x)));
  }

  function unresolvedOf(program, codeSuffixes, projects) {
    const T = S.tree;
    const out = [];
    const loose = [];
    const unbuilt = [];
    const reaches = reach(projects);
    for (const sf of program.getSourceFiles()) {
      if (isLib(sf.fileName)) continue;
      const rel = T.inTree(sf.fileName);
      if (rel === null || !T.view().files.has(rel)) continue;
      for (const imp of sf.imports || []) {
        const spec = imp.text;
        const relative = isRelative(spec);
        if (!relative && !T.ws.has(splitName(spec))) continue;
        const got = program.getResolvedModuleFromModuleSpecifier(imp, sf);
        if (got && got.resolvedModule && !redirectOnly(sf, got.resolvedModule.resolvedFileName, projects, reaches)) continue;
        if (!(got && got.resolvedModule)) {
          const ext = path.posix.extname(spec.split("/").pop());
          const at = specPath(sf.fileName, spec);
          const leaves = relative ? null : exportsLeaves(spec);
          // every leaf an asset (`./styles` -> `./src/style.css`): no code behind the subpath
          if (leaves && leaves.every((l) => path.posix.extname(l) && !isCode(l))) continue;
          if (ext && !codeSuffixes.includes(ext) && !(leaves && leaves.some(isCode))
              && !(at !== null && codeSuffixes.some((s) => T.view().files.has(at + s)))) continue;
        }
        // a code subpath a workspace package publishes with no file of the tree behind it, from
        // any file: a build the service does not read makes it of that package's sources, so
        // only an edit of that package, or the references to a symbol of it, can miss it. An import of a file no project owns (a
        // script importing ignored generated code, an optional local config) that no file of
        // the tree answers can miss nothing: listed.
        const row = { file: rel, line: lineOf(sf, imp.getStart(sf)), spec };
        const leaves = relative ? null : exportsLeaves(spec);
        if (answered(sf.fileName, spec)) out.push(row);
        else if (leaves && leaves.some(isCode)) {
          unbuilt.push(Object.assign(row, { package: T.ws.get(splitName(spec)), names: importedNames(imp) }));
        }
        else if (S.owned.has(sf.fileName)) out.push(row);
        else loose.push(row);
      }
    }
    const order = (a, b) => (a.file < b.file ? -1 : a.file > b.file ? 1 : a.line - b.line);
    return { unresolved: out.sort(order), loose: loose.sort(order), unbuilt: unbuilt.sort(order) };
  }

  // The names an import binds of its module, as that module exports them: [] for a bare
  // `import "x"`, null for every one (a namespace import, `export *`, `require`, `import()`).
  function importedNames(imp) {
    const d = imp.parent;
    if (ts.isImportDeclaration(d)) {
      const c = d.importClause;
      if (!c) return [];
      const nb = c.namedBindings;
      if (nb && ts.isNamespaceImport(nb)) return null;
      return (c.name ? ["default"] : []).concat(nb ? nb.elements.map((e) => (e.propertyName || e.name).text) : []);
    }
    if (ts.isExportDeclaration(d) && d.exportClause && ts.isNamedExports(d.exportClause)) {
      return d.exportClause.elements.map((e) => (e.propertyName || e.name).text);
    }
    return null;
  }

  // Per `unbuilt` row, what a build of its package can publish under the names the import
  // reads: the export of that name of any module of the package (its entry is unknown), as
  // declared -- re-exports followed into another package (`targets`); and the packages
  // whose declarations a value of it may carry: its own, those declaring any export of it,
  // those declaring a type a value of a target carries (`packages`). Memoised per program.
  function unbuiltReach() {
    const program = S.svc.getProgram();
    if (S.reach && S.reach.program === program) return S.reach.rows;
    const checker = program.getTypeChecker();
    const T = S.tree;
    const exportsByPkg = new Map();
    const exportsOf = (pkg) => {
      if (exportsByPkg.has(pkg)) return exportsByPkg.get(pkg);
      const out = [];
      for (const sf of program.getSourceFiles()) {
        const rel = T.inTree(sf.fileName);
        if (rel === null || isLib(sf.fileName) || DECL.test(rel) || packageOf(rel) !== pkg) continue;
        const ms = checker.getSymbolAtLocation(sf);
        for (const ex of ms ? checker.getExportsOfModule(ms) : []) {
          out.push([ex.name, ex.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(ex) : ex]);
        }
      }
      exportsByPkg.set(pkg, out);
      return out;
    };
    // the packages declaring a type a value of `sym` may carry -- through return, parameter,
    // property and type arguments, aliases resolved (`RunRow` re-exported by another package
    // is idp-studio's); a library type is read for its type arguments only
    const typePackages = (sym, out) => {
      const seen = new Set();
      const own = (s) => (s && s.declarations || []).map((d) => T.inTree(d.getSourceFile().fileName))
        .filter((r) => r !== null);
      const visit = (type, depth) => {
        if (!type || depth > 12 || seen.has(type)) return;
        seen.add(type);
        const syms = [type.aliasSymbol, type.getSymbol()].filter(Boolean);
        const inTree = syms.some((x) => own(x).length);
        for (const x of syms) for (const r of own(x)) out.add(packageOf(r));
        for (const a of type.aliasTypeArguments || []) visit(a, depth + 1);
        if (type.target) for (const a of checker.getTypeArguments(type)) visit(a, depth + 1);
        if (type.isUnionOrIntersection()) for (const t of type.types) visit(t, depth + 1);
        if (!inTree && syms.length) return;
        for (const sig of type.getCallSignatures().concat(type.getConstructSignatures())) {
          visit(sig.getReturnType(), depth + 1);
          for (const p of sig.getParameters()) if (p.valueDeclaration) visit(checker.getTypeOfSymbolAtLocation(p, p.valueDeclaration), depth + 1);
        }
        for (const p of type.getProperties()) {
          for (const r of own(p)) out.add(packageOf(r));
          const d = p.valueDeclaration || (p.declarations || [])[0];
          if (d) visit(checker.getTypeOfSymbolAtLocation(p, d), depth + 1);
        }
      };
      const d = (sym.declarations || [])[0];
      if (!d) return;
      visit(sym.flags & ts.SymbolFlags.Value ? checker.getTypeOfSymbolAtLocation(sym, d) : checker.getDeclaredTypeOfSymbol(sym), 0);
    };
    const rows = S.unbuilt.map((u) => {
      const targets = new Set();
      const packages = new Set([u.package]);
      for (const [name, t] of exportsOf(u.package)) {
        if (!u.names || u.names.includes(name)) targets.add(t);
        for (const d of t.declarations || []) {
          const rel = T.inTree(d.getSourceFile().fileName);
          if (rel !== null) packages.add(packageOf(rel));
        }
      }
      for (const t of targets) typePackages(t, packages);
      return { row: u, targets, packages };
    });
    S.reach = { program, rows };
    return rows;
  }

  // The `unbuilt` rows whose build may publish the declaration of `name` at `file:line..end`
  // (or `col`): a reference through that import is in no file of the tree. A statement of its
  // module is read by the names the import binds (`targets`); anything else -- a member, a
  // property, reached through the type of whatever the import binds -- by its package: the
  // unbuilt one, one declaring an export of it, or one declaring a type a value of what the
  // import binds carries (`packages`).
  function unbuiltOf(req) {
    if (!S) return { error: "unbuilt_of before ls_open" };
    const rows = unbuiltReach();
    const strip = (r) => ({ file: r.row.file, line: r.row.line, spec: r.row.spec, package: r.row.package });
    if (!rows.length) return { rows: [], stats: S.stats };
    const sf = sourceOf(req.file);
    const pos = req.col === undefined || req.col === null
      ? declarationAt(sf, req.line, Math.max(req.line, req.end || req.line), req.name) : positionOf(sf, req);
    if (pos === null) return { refused: `${req.file}:${req.line} declares no ${req.name}`, stats: S.stats };
    const checker = S.svc.getProgram().getTypeChecker();
    const tok = ts.getTokenAtPosition(sf, pos);
    let sym = tok.kind === K.DefaultKeyword ? (checker.getSymbolAtLocation(sf) && checker.getExportsOfModule(
      checker.getSymbolAtLocation(sf)).find((x) => x.name === "default")) : checker.getSymbolAtLocation(tok);
    if (sym && sym.flags & ts.SymbolFlags.Alias) sym = checker.getAliasedSymbol(sym);
    const decls = new Set((sym && sym.declarations) || []);
    const hit = decls.size && [...decls].every(topLevel)
      ? rows.filter((r) => [...r.targets].some((t) => (t.declarations || []).some((d) => decls.has(d))))
      : rows.filter((r) => r.packages.has(packageOf(req.file)));
    return { rows: hit.map(strip), stats: S.stats };
  }

  // A declaration that is a statement of its module (a `const` of one): the one shape an
  // import binds by name. A member, a parameter, a local is reached through a value's type.
  function topLevel(d) {
    const stmt = ts.isVariableDeclaration(d) && d.parent && ts.isVariableDeclarationList(d.parent) ? d.parent.parent : d;
    return !!stmt && !!stmt.parent && ts.isSourceFile(stmt.parent);
  }

  const DECL = /\.d\.[cm]?ts$/;
  const isCode = (f) => S.codeSuffixes.some((x) => f.endsWith(x));
  // Every listed code file no project owns -- a declaration file a source of the same name
  // shadows included: the compiler drops it from a project's `include`, so it is read loose.
  const unownedCode = (owned) => [...S.tree.view().files].filter((f) => isCode(f) && !owned.has(S.tree.abs(f))
    && !outputs().has(S.tree.abs(f))).sort();

  // Listed files a project builds from an edited source -- its outputs git tracks, or a
  // declaration file beside it -- that the compiler never reads back: an edit leaves them as
  // they were.
  function builtOf() {
    const T = S.tree;
    const out = new Map();
    for (const [o, src] of outputs()) {
      const rel = T.relOf(o);
      if (T.view().files.has(rel) && !S.owned.has(o)) out.set(rel, T.relOf(src));
    }
    const owned = new Map();
    for (const f of S.owned) if (!DECL.test(f)) owned.set(f.replace(/\.[^./]+$/, ""), f);
    for (const rel of T.view().files) {
      const src = DECL.test(rel) && owned.get(T.abs(rel).replace(DECL, ""));
      if (src && !S.owned.has(T.abs(rel)) && !out.has(rel)) out.set(rel, T.relOf(src));
    }
    return [...out].sort().map(([p, source]) => ({ path: p, source }));
  }

  function lsOpen(req) {
    S = { tree: tree(req), memo: new Map(), stats: { config_parses: 0 } };
    const T = S.tree;
    const projects = (req.projects || []).map((rel) => {
      const pc = parsed(T.abs(rel));
      return { rel, abs: T.abs(rel), pc, files: new Set(pc.fileNames) };
    });
    const g = groups(projects, req);
    if (g.refused) { S = null; return { refused: g.refused }; }
    S.registry = ts.createDocumentRegistry(true, T.root);
    Object.assign(S, { projects, lead: g.lead, codeSuffixes: req.code_suffixes || [], mockCalls: req.mock_calls || [],
      packages: req.packages || ["."], owned: new Set(projects.flatMap((p) => p.pc.fileNames)),
      exportsOf: req.package_exports || {}, ignored: new Set(req.ignored || []), builds: new Set(req.builds || []) });
    // A project's own output is never read loose: it is rebuilt, never edited (`built`), and a
    // reference redirects an import of it to its source.
    const loose = (req.loose || []).filter((f) => !outputs().has(T.abs(f))).concat(unownedCode(S.owned));
    const { svc, names } = service(projects, g.lead, [...new Set(loose)].sort());
    S.svc = svc;
    const program = svc.getProgram();
    const notes = projects.flatMap((p) => p.pc.errors.map((e) => p.rel + ": " + ts.flattenDiagnosticMessageText(e.messageText, " ")));
    const imports = unresolvedOf(program, S.codeSuffixes, projects);
    S.unbuilt = imports.unbuilt;
    const held = program.getSourceFiles().map((sf) => T.inTree(sf.fileName)).filter((r) => r !== null && T.view().files.has(r));
    return { groups: g.groups, files: names.length, held: held.sort(),
      outside: names.filter((f) => !program.getSourceFile(f)).map(T.relOf).sort(),
      lib_files: program.getSourceFiles().filter((sf) => isLib(sf.fileName)).length,
      unresolved: imports.unresolved, loose_unresolved: imports.loose, unbuilt: imports.unbuilt, built: builtOf(),
      resolutions: [...new Set((projects.length ? projects.map((p) => p.pc.options) : [looseOptions(g.lead)])
        .map((o) => ts.ModuleResolutionKind[ts.getEmitModuleResolutionKind(o)].toLowerCase()))].sort(),
      unread: [...T.view().files].filter((f) => !isCode(f) && isCode(f.toLowerCase())).sort(), notes, stats: S.stats };
  }

  function sourceOf(rel) {
    const sf = S.svc.getProgram().getSourceFile(S.tree.abs(rel));
    // a file git does not list, or a build output, is the tree's answer; any other the program lacks is ours
    const built = outputs().get(S.tree.abs(rel));
    if (!sf) throw (built ? treeError(rel + " is built from " + S.tree.relOf(built) + ": rebuilt, never edited")
      : S.tree.view().files.has(rel) ? new Error(rel + " is a listed file the service's program lacks")
        : treeError(rel + " is not in the service's program"));
    return sf;
  }

  function memberName(n, sf) {
    return n.name ? n.name.getText(sf) : null;
  }

  function enclosing(sf, pos) {
    let node = null;
    (function down(n) { if (pos >= n.getStart(sf) && pos < n.end) { node = n; ts.forEachChild(n, down); } })(sf);
    let member = null;
    for (let n = node; n && !ts.isSourceFile(n); n = n.parent) {
      if ((ts.isMethodDeclaration(n) || ts.isPropertyDeclaration(n) || ts.isGetAccessor(n) || ts.isSetAccessor(n)
           || ts.isConstructorDeclaration(n)) && ts.isClassLike(n.parent)) {
        const name = ts.isConstructorDeclaration(n) ? "constructor" : memberName(n, sf);
        if (name !== null) member = { name, line: lineOf(sf, n.getStart(sf)) };
      }
      if (!n.parent || !ts.isSourceFile(n.parent)) continue;
      const line = lineOf(sf, n.getStart(sf));
      if (ts.isFunctionDeclaration(n) || ts.isClassDeclaration(n) || ts.isInterfaceDeclaration(n)
          || ts.isTypeAliasDeclaration(n) || ts.isEnumDeclaration(n) || ts.isModuleDeclaration(n)) {
        return member || { name: n.name ? n.name.text : "default", line };
      }
      if (ts.isVariableStatement(n)) {
        const d = n.declarationList.declarations.find((x) => pos >= x.getStart(sf) && pos < x.end);
        return member || (d && ts.isIdentifier(d.name) ? { name: d.name.text, line: lineOf(sf, d.getStart(sf)) } : null);
      }
      if (ts.isExportAssignment(n)) return member || { name: "default", line };
      return null;
    }
    return null;
  }

  function declarationAt(sf, line, end, name) {
    let at = null;
    const within = (n) => n >= line && n <= end;
    if (name === "default") {
      for (const st of sf.statements) {
        if (!within(lineOf(sf, st.getStart(sf)))) continue;
        if (ts.isExportAssignment(st) && !st.isExportEquals) {
          at = st.getChildren(sf).find((c) => c.kind === K.DefaultKeyword) || null;
        } else if ((ts.getCombinedModifierFlags(st) & ts.ModifierFlags.Default) !== 0) {
          at = (st.modifiers || []).find((m) => m.kind === K.DefaultKeyword) || null;
        }
        if (at) return at.getStart(sf);
      }
      return null;
    }
    (function walk(n) {
      if (at !== null) return;
      if (n.name && ts.isIdentifier(n.name) && n.name.text === name && within(lineOf(sf, n.name.getStart(sf)))) {
        at = n.name.getStart(sf);
        return;
      }
      ts.forEachChild(n, walk);
    })(sf);
    return at;
  }

  function references(req) {
    if (!S) return { error: "references before ls_open" };
    const sf = sourceOf(req.file);
    const pos = declarationAt(sf, req.line, Math.max(req.line, req.end || req.line), req.name);
    if (pos === null) return { refused: `${req.file}:${req.line} declares no ${req.name}`, stats: S.stats };
    const program = S.svc.getProgram();
    const out = [];
    for (const g of S.svc.findReferences(sf.fileName, pos) || []) {
      for (const r of g.references) {
        const rel = S.tree.inTree(r.fileName);
        const rsf = program.getSourceFile(r.fileName);
        if (rel === null || isLib(r.fileName) || !rsf) continue;
        out.push({ file: rel, line: lineOf(rsf, r.textSpan.start), definition: !!r.isDefinition,
          enclosing: enclosing(rsf, r.textSpan.start) });
      }
    }
    const key = (r) => r.file + "\0" + String(r.line).padStart(9, "0");
    return { refs: out.sort((a, b) => (key(a) < key(b) ? -1 : key(a) > key(b) ? 1 : 0)), stats: S.stats };
  }

  function commentRanges(sf) {
    if (sf.__comments) return sf.__comments;
    const seen = new Map();
    const add = (rs) => { for (const r of rs || []) seen.set(r.pos, r.end); };
    (function walk(n) {
      add(ts.getLeadingCommentRanges(sf.text, n.pos));
      add(ts.getTrailingCommentRanges(sf.text, n.end));
      ts.forEachChild(n, walk);
    })(sf);
    add(ts.getLeadingCommentRanges(sf.text, sf.endOfFileToken.pos));
    sf.__comments = [...seen.entries()];
    return sf.__comments;
  }

  let strings = null;
  const STRINGS = () => strings || (strings = new Set([K.StringLiteral, K.NoSubstitutionTemplateLiteral, K.TemplateHead, K.TemplateMiddle,
    K.TemplateTail, K.JsxText]));

  function classify(req) {
    if (!S) return { error: "classify before ls_open" };
    const sf = sourceOf(req.file);
    const bytes = Buffer.from(sf.text, "utf8");
    const hits = (req.offsets || []).map((b) => {
      const u = bytes.subarray(0, b).toString("utf8").length;
      const inComment = commentRanges(sf).some(([s, e]) => u >= s && u < e);
      const tok = ts.getTokenAtPosition(sf, u);
      const kind = inComment ? "comment" : (STRINGS().has(tok.kind) && u >= tok.getStart(sf) ? "string" : "code");
      return { kind, enclosing: enclosing(sf, u) };
    });
    return { hits, stats: S.stats };
  }

  function checkName(req) {
    const tok = ts.stringToToken(req.name);
    const reserved = tok !== undefined && ((tok >= K.FirstReservedWord && tok <= K.LastReservedWord)
      || (tok >= K.FirstFutureReservedWord && tok <= K.LastFutureReservedWord));
    return { identifier: ts.isIdentifierText(req.name, ts.ScriptTarget.ES2022), reserved };
  }

  function declarations(req) {
    if (!S) return { error: "declarations before ls_open" };
    const program = S.svc.getProgram();
    const seen = new Set();
    const out = [];
    for (const it of S.svc.getNavigateToItems(req.name, undefined, undefined, true, true) || []) {
      if (it.name !== req.name || it.kind === "alias" || isLib(it.fileName) || it.fileName.endsWith(".d.ts")) continue;
      const rel = S.tree.inTree(it.fileName);
      const sf = program.getSourceFile(it.fileName);
      if (rel === null || !sf || (req.in && rel !== req.in)) continue;
      const line = lineOf(sf, it.textSpan.start);
      if (req.line && line !== req.line) continue;
      const key = rel + ":" + line;
      if (seen.has(key)) continue;
      seen.add(key);
      out.push({ file: rel, line, kind: it.kind, container: it.containerName || "",
        exported: (it.kindModifiers || "").split(",").includes("export") });
    }
    const key = (d) => d.file + "\0" + String(d.line).padStart(9, "0");
    return { decls: out.sort((a, b) => (key(a) < key(b) ? -1 : 1)), stats: S.stats };
  }

  // The names a file binds at module scope: top-level declarations and import bindings.
  function moduleBindings(sf) {
    const out = new Set();
    const bind = (n) => {
      if (!n) return;
      if (ts.isIdentifier(n)) out.add(n.text);
      else if (ts.isObjectBindingPattern(n) || ts.isArrayBindingPattern(n)) n.elements.forEach((e) => e.name && bind(e.name));
    };
    for (const st of sf.statements) {
      if (ts.isImportDeclaration(st) && st.importClause) {
        bind(st.importClause.name);
        const nb = st.importClause.namedBindings;
        if (nb && ts.isNamespaceImport(nb)) bind(nb.name);
        else if (nb) nb.elements.forEach((e) => bind(e.name));
      } else if (ts.isImportEqualsDeclaration(st)) bind(st.name);
      else if (ts.isVariableStatement(st)) st.declarationList.declarations.forEach((d) => bind(d.name));
      else if ((ts.isFunctionDeclaration(st) || ts.isClassDeclaration(st) || ts.isInterfaceDeclaration(st)
                || ts.isTypeAliasDeclaration(st) || ts.isEnumDeclaration(st) || ts.isModuleDeclaration(st)) && st.name) bind(st.name);
    }
    return out;
  }

  function positionOf(sf, req) {
    if (req.col === undefined || req.col === null) return declarationAt(sf, req.line, req.line, req.name);
    if (!sf.__lines) sf.__lines = lineStarts(sf.text);
    return sf.__lines[req.line - 1] + req.col;
  }

  // Edits are applied here, in UTF-16 offsets, onto the overlay; the answer carries each
  // edited file's whole new text.
  function rename(req) {
    if (!S) return { error: "rename before ls_open" };
    const T = S.tree;
    const sf = sourceOf(req.file);
    const pos = positionOf(sf, req);
    if (pos === null) return { cannot: `${req.file}:${req.line} declares no ${req.name}` };
    const info = S.svc.getRenameInfo(sf.fileName, pos, { allowRenameOfImportPath: false });
    if (!info.canRename) return { cannot: info.localizedErrorMessage };
    const said = sf.text.slice(info.triggerSpan.start, info.triggerSpan.start + info.triggerSpan.length);
    if (said !== req.name) return { cannot: `the rename position resolves to ${said}, not ${req.name}` };
    const locs = S.svc.findRenameLocations(sf.fileName, pos, false, false,
      { providePrefixAndSuffixTextForRename: !!req.keep_public }) || [];
    const byFile = new Map();
    for (const l of locs) {
      const rel = T.inTree(l.fileName);
      if (rel === null || isLib(l.fileName)) continue;
      const why = addEdit(byFile, rel, l.textSpan.start, l.textSpan.length, (l.prefixText || "") + req.new + (l.suffixText || ""));
      if (why) return { refused: [{ path: rel, why }] };
    }
    const refused = [];
    const program = S.svc.getProgram();
    for (const rel of [...byFile.keys()].sort()) {
      const rsf = program.getSourceFile(T.abs(rel));
      if (rsf && moduleBindings(rsf).has(req.new)) refused.push({ path: rel, why: `${req.new} is already bound at module scope` });
      const at = overlapAt(byFile.get(rel), rsf);
      if (at !== null) refused.push({ path: rel, why: "overlapping rename edits at line " + at });
    }
    if (refused.length) return { refused };
    const files = [];
    for (const rel of [...byFile.keys()].sort()) {
      const text = applied(T.readFile(T.abs(rel)), byFile.get(rel));
      T.set(rel, text);
      files.push({ path: rel, renamed: byFile.get(rel).size, text });
    }
    return { files, scanned: program.getSourceFiles().filter((x) => !isLib(x.fileName)).length, stats: S.stats };
  }

  function overlay(req) {
    if (!S) return { error: "overlay before ls_open" };
    for (const [rel, text] of Object.entries(req.files || {})) S.tree.set(rel, text);
    return { stats: S.stats };
  }

  function reset() {
    if (S) S.tree.reset();
    return { stats: S ? S.stats : {} };
  }

  // Every project's own program (its options, its references redirected to sources, its
  // files recomputed on the overlay) and the code files no project owns, read like the lead.
  function diagnostics() {
    if (!S) return { error: "diagnostics before ls_open" };
    const T = S.tree;
    const rows = [];
    const owned = new Set();
    const strip = (m) => m.split(T.root + "/").join("");
    const take = (svc, names, project) => {
      for (const f of names) {
        for (const d of svc.getSyntacticDiagnostics(f).concat(svc.getSemanticDiagnostics(f))) {
          if (d.category !== ts.DiagnosticCategory.Error) continue;
          rows.push({ project, file: d.file ? T.relOf(d.file.fileName) : T.relOf(f), code: d.code,
            message: strip(ts.flattenDiagnosticMessageText(d.messageText, " ")) });
        }
      }
    };
    for (const p of S.projects) {
      const pc = parsed(p.abs);
      pc.fileNames.forEach((f) => owned.add(f));
      take(serviceOver(pc.fileNames, noEmit(pc.options), pc.projectReferences || []), pc.fileNames, p.rel);
    }
    const loose = unownedCode(owned).map(T.abs);
    if (loose.length) take(serviceOver(loose, looseOptions(S.lead), []), loose, "<loose>");
    return { diagnostics: rows, stats: S.stats };
  }

  // What a rename of `name` to `new` left for a person (after the overlay): runtime and
  // untyped spellings the compiler's references do not reach.
  function residuals(req) {
    if (!S) return { error: "residuals before ls_open" };
    const T = S.tree;
    const program = S.svc.getProgram();
    const checker = program.getTypeChecker();
    const decl = T.abs(req.decl_file);
    const word = new RegExp("\\b" + req.name.replace(/[$]/g, "\\$") + "\\b");
    const resolved = (sf, spec) => {
      const r = ts.resolveModuleName(spec, sf.fileName, program.getCompilerOptions(), { fileExists: T.fileExists,
        readFile: T.readFile, directoryExists: T.directoryExists, realpath: T.realpath, getDirectories: T.getDirectories });
      return r.resolvedModule ? r.resolvedModule.resolvedFileName : null;
    };
    const reached = new Map();
    const reaches = (file, seen = new Set()) => {
      if (file === decl) return true;
      if (seen.has(file)) return false;
      seen.add(file);
      const sf = program.getSourceFile(file);
      if (!sf) return false;
      for (const st of sf.statements) {
        if (!ts.isExportDeclaration(st) || !st.moduleSpecifier) continue;
        const to = resolved(sf, st.moduleSpecifier.text);
        if (to && reaches(to, seen)) return true;
      }
      return false;
    };
    const reachesDecl = (sf) => {
      if (reached.has(sf.fileName)) return reached.get(sf.fileName);
      const yes = sf.fileName === decl || (sf.imports || []).some((imp) => {
        const to = resolved(sf, imp.text);
        return to !== null && reaches(to);
      });
      reached.set(sf.fileName, yes);
      return yes;
    };
    const anyish = (t) => !!t && (t.flags & (ts.TypeFlags.Any | ts.TypeFlags.Unknown)) !== 0;
    // An object literal (or JSX attributes) typed by nothing but an any: its own contextual
    // type, else -- none, as under an any -- the one of the literal it is a property of.
    const untyped = (lit) => {
      for (let o = lit; o;) {
        const ct = checker.getContextualType(o);
        if (ct) return anyish(ct);
        const pa = o.parent;
        if (!(pa && ts.isPropertyAssignment(pa) && ts.isObjectLiteralExpression(pa.parent))) return false;
        o = pa.parent;
      }
      return false;
    };
    const out = [];
    const row = (sf, pos, kind, detail) => out.push({ path: T.relOf(sf.fileName), line: lineOf(sf, pos), kind, detail });
    for (const sf of program.getSourceFiles()) {
      if (isLib(sf.fileName) || T.inTree(sf.fileName) === null || !reachesDecl(sf)) continue;
      (function walk(n) {
        if (ts.isCallExpression(n)) {
          const callee = n.expression.getText(sf);
          const spec = n.arguments[0] && ts.isStringLiteralLike(n.arguments[0]) ? n.arguments[0].text : null;
          const hits = spec !== null && resolved(sf, spec) === decl;
          if (callee === "require" && hits && ts.isVariableDeclaration(n.parent) && ts.isObjectBindingPattern(n.parent.name)
              && word.test(n.parent.name.getText(sf))) {
            row(sf, n.getStart(sf), "require-destructure", `${n.parent.name.getText(sf)} = require("${spec}")`);
          } else if (S.mockCalls.includes(callee) && hits && n.arguments[1] && word.test(n.arguments[1].getText(sf))) {
            row(sf, n.getStart(sf), "mock-factory", `${callee}("${spec}", ...) names ${req.name}`);
          }
        }
        if (ts.isIdentifier(n) && n.text === req.name) {
          const p = n.parent;
          const loose = (ts.isPropertyAccessExpression(p) && p.name === n && anyish(checker.getTypeAtLocation(p.expression)))
            || ((ts.isPropertyAssignment(p) || ts.isShorthandPropertyAssignment(p)) && p.name === n && untyped(p.parent))
            || (ts.isJsxAttribute(p) && p.name === n && untyped(p.parent));
          if (loose) row(sf, n.getStart(sf), "untyped-member", `${req.name} on an untyped value`);
        }
        ts.forEachChild(n, walk);
      })(sf);
      for (const [s0, e0] of commentRanges(sf)) {
        const m = new RegExp("\\{@link\\s+" + req.name.replace(/[$]/g, "\\$") + "\\b").exec(sf.text.slice(s0, e0));
        if (m) row(sf, s0 + m.index, "jsdoc-link", `{@link ${req.name}} in a comment`);
      }
    }
    const key = (r) => r.path + "\0" + String(r.line).padStart(9, "0") + r.kind;
    return { residuals: out.sort((a, b) => (key(a) < key(b) ? -1 : 1)), stats: S.stats };
  }

  // `{rel: Map(span -> edit)}`: an edit at a span already holding a different one is a
  // conflict (the reason), the same one again is nothing.
  function addEdit(byFile, rel, start, length, text) {
    if (!byFile.has(rel)) byFile.set(rel, new Map());
    const k = start + ":" + length;
    const was = byFile.get(rel).get(k);
    if (was !== undefined && was.text !== text) return "two different edits at one span";
    byFile.get(rel).set(k, { start, length, text });
    return null;
  }
  function overlapAt(edits, sf) {
    const es = [...edits.values()].sort((a, b) => a.start - b.start);
    for (let i = 1; i < es.length; i++) if (es[i].start < es[i - 1].start + es[i - 1].length) return lineOf(sf, es[i].start);
    return null;
  }
  function applied(text, edits) {
    for (const e of fromEnd(edits.values(), (x) => x.start)) text = text.slice(0, e.start) + e.text + text.slice(e.start + e.length);
    return text;
  }

  // Where `spec` from `fromAbs` lands on the tree as it stands now (overlay included): a
  // tree file's rel, else the absolute path, else null.
  function landing(fromAbs, spec) {
    const T = S.tree;
    const r = ts.resolveModuleName(spec, fromAbs, S.svc.getProgram().getCompilerOptions(), { fileExists: T.fileExists,
      readFile: T.readFile, directoryExists: T.directoryExists, realpath: T.realpath, getDirectories: T.getDirectories });
    if (!r.resolvedModule) return null;
    const rel = T.inTree(r.resolvedModule.resolvedFileName);
    return rel !== null ? rel : r.resolvedModule.resolvedFileName;
  }

  // The mock calls of the tree whose first argument lands on a file `hit` accepts.
  function mockCalls(hit) {
    const T = S.tree;
    const out = [];
    const heads = [...new Set(S.mockCalls.map((c) => c.split(".")[0]))];
    for (const sf of S.svc.getProgram().getSourceFiles()) {
      const rel = T.inTree(sf.fileName);
      if (isLib(sf.fileName) || rel === null || !heads.some((h) => sf.text.includes(h))) continue;
      (function walk(n) {
        if (ts.isCallExpression(n) && S.mockCalls.includes(n.expression.getText(sf)) && n.arguments[0]
            && ts.isStringLiteralLike(n.arguments[0])) {
          const at = landing(sf.fileName, n.arguments[0].text);
          if (at !== null && hit(at)) out.push({ rel, line: lineOf(sf, n.getStart(sf)), callee: n.expression.getText(sf), spec: n.arguments[0].text, at });
        }
        ts.forEachChild(n, walk);
      })(sf);
    }
    return out;
  }

  // Files and directories moved: the compiler's edits for each pair on the program as it
  // stands (before any move), held to the checks below, then the moves and edits applied
  // onto the overlay. A non-relative specifier an edit changes is a package's public import
  // (`public_specifier`); after the move, every import of an edited, moved or importing file
  // must land where it landed, moved along.
  function fileRename(req) {
    if (!S) return { error: "file_rename before ls_open" };
    const T = S.tree;
    const program = S.svc.getProgram();
    const files = T.view().files;
    const moved = new Map();
    for (const [o, n] of req.pairs) {
      if (files.has(o)) moved.set(o, n);
      else for (const f of files) if (f.startsWith(o + "/")) moved.set(f, n + f.slice(o.length));
    }
    const to = (rel) => (moved.has(rel) ? moved.get(rel) : rel);
    const byFile = new Map();
    const fmt = ts.getDefaultFormatCodeSettings("\n");
    for (const [o, n] of req.pairs) {
      for (const c of S.svc.getEditsForFileRename(T.abs(o), T.abs(n), fmt, {}) || []) {
        const rel = T.inTree(c.fileName);
        if (rel === null || isLib(c.fileName)) continue;
        for (const e of c.textChanges) {
          const why = addEdit(byFile, rel, e.span.start, e.span.length, e.newText);
          if (why) return { refused: [{ path: rel, why }], stats: S.stats };
        }
      }
    }
    const refused = [];
    const texts = new Map();
    for (const rel of [...byFile.keys()].sort()) {
      const sf = program.getSourceFile(T.abs(rel));
      const text = T.readFile(T.abs(rel));
      const at = sf ? overlapAt(byFile.get(rel), sf) : null;
      if (at !== null) refused.push({ path: rel, why: "overlapping edits at line " + at });
      if (sf) {
        for (const e of byFile.get(rel).values()) {
          const was = text.slice(e.start, e.start + e.length).replace(/^['"]|['"]$/g, "");
          if (!isRelative(was) && was !== e.text) refused.push({ path: rel, key: "public_specifier", why: `\`${was}\` would read \`${e.text}\`` });
        }
      }
      texts.set(rel, applied(text, byFile.get(rel)));
    }
    if (refused.length) return { refused, stats: S.stats };
    const watch = new Set([...byFile.keys(), ...moved.keys()]);
    const checks = [];
    for (const sf of program.getSourceFiles()) {
      const rel = T.inTree(sf.fileName);
      if (isLib(sf.fileName) || rel === null) continue;
      for (const imp of sf.imports || []) {
        const was = landing(sf.fileName, imp.text);
        if (was === null || !(watch.has(rel) || moved.has(was))) continue;
        let spec = imp.text;
        const lit = imp.getStart(sf);
        const e = [...(byFile.get(rel) || new Map()).values()].find((x) => x.start >= lit && x.start + x.length <= imp.end);
        if (e) { const raw = sf.text.slice(lit, imp.end); const off = e.start - lit; spec = (raw.slice(0, off) + e.text + raw.slice(off + e.length)).slice(1, -1); }
        checks.push({ rel: to(rel), line: lineOf(sf, lit), spec, want: to(was) });
      }
    }
    const mocks = mockCalls((at) => moved.has(at));
    for (const [rel, text] of texts) if (!moved.has(rel)) T.set(rel, text);
    for (const [o, n] of moved) { const text = texts.has(o) ? texts.get(o) : T.readFile(T.abs(o)); T.set(o, null); T.set(n, text); }
    for (const c of checks) {
      const got = landing(T.abs(c.rel), c.spec);
      if (got !== c.want) refused.push({ path: c.rel, why: `line ${c.line}: \`${c.spec}\` resolves to ${got || "nothing"}, not ${c.want}` });
    }
    if (refused.length) return { refused, stats: S.stats };
    const residuals = mocks.filter((m) => landing(T.abs(to(m.rel)), m.spec) !== to(m.at)).map((m) => ({ path: to(m.rel), line: m.line,
      kind: "mock-path", detail: `${m.callee}("${m.spec}") still names ${m.at}, now ${to(m.at)}` }));
    return { files: [...byFile.keys()].sort().map((rel) => ({ path: rel, edits: byFile.get(rel).size, text: texts.get(rel) })),
      moved: [...moved.entries()].sort(), residuals, scanned: program.getSourceFiles().filter((x) => !isLib(x.fileName)).length,
      stats: S.stats };
  }

  const TYPE_ONLY = () => [K.InterfaceDeclaration, K.TypeAliasDeclaration];

  // The top-level statement of `file` binding `name` at module scope (`default`: the
  // default export): {start, end, kind, names, default, type_only}.
  function statementOf(req) {
    if (!S) return { error: "statement_of before ls_open" };
    const sf = sourceOf(req.file);
    for (const st of sf.statements) {
      const dflt = ts.isExportAssignment(st) ? !st.isExportEquals : (ts.getCombinedModifierFlags(st) & ts.ModifierFlags.Default) !== 0;
      const one = ts.factory.createSourceFile([st], sf.endOfFileToken, 0);
      const names = [...moduleBindings(one)];
      if (!(names.includes(req.name) || (req.name === "default" && dflt))) continue;
      return { statement: { start: st.getStart(sf), end: st.end, kind: K[st.kind], names, default: dflt,
        type_only: TYPE_ONLY().includes(st.kind) }, stats: S.stats };
    }
    return { statement: null, stats: S.stats };
  }

  // The names a module exports: an `export` modifier, or `export { x }` with no specifier.
  function exportedNames(sf) {
    const out = new Set();
    for (const st of sf.statements) {
      if (ts.isExportDeclaration(st) && !st.moduleSpecifier && st.exportClause && ts.isNamedExports(st.exportClause)) {
        st.exportClause.elements.forEach((e) => out.add((e.propertyName || e.name).text));
      } else if ((ts.getCombinedModifierFlags(st) & ts.ModifierFlags.Export) !== 0) {
        if (ts.isVariableStatement(st)) st.declarationList.declarations.forEach((d) => ts.isIdentifier(d.name) && out.add(d.name.text));
        else if (st.name && ts.isIdentifier(st.name)) out.add(st.name.text);
      }
    }
    return out;
  }

  // How a file is written, read off its own text: the first indented line's indent, its
  // line ending, the quote of its first import.
  function styleOf(sf) {
    const nl = sf.text.includes("\r\n") ? "\r\n" : "\n";
    const m = /^([ \t]+)[^\s*]/m.exec(sf.text);
    const tabs = !!m && m[1][0] === "\t";
    const n = m && !tabs ? m[1].length : 4;
    const first = sf.statements.find((st) => (ts.isImportDeclaration(st) || ts.isExportDeclaration(st)) && st.moduleSpecifier);
    const q = first ? sf.text[first.moduleSpecifier.getStart(sf)] : "\"";
    return { fmt: Object.assign(ts.getDefaultFormatCodeSettings(nl), { indentSize: n, tabSize: n, convertTabsToSpaces: !tabs }),
      quote: q === "'" ? "single" : "double", q, nl };
  }

  // The compiler's "Move to file" of `name`'s top-level statement from `src` to `dst`
  // (created when absent), applied onto the overlay with a re-export of every exported name
  // the statement declares left at `src`.
  function moveSymbol(req) {
    if (!S) return { error: "move_symbol before ls_open" };
    const T = S.tree;
    const program = S.svc.getProgram();
    const sf = sourceOf(req.src);
    const { statement: st } = statementOf({ file: req.src, name: req.name });
    if (st === null) return { refused: [{ path: req.src, why: `${req.name} is not a top-level declaration of ${req.src}` }], stats: S.stats };
    if (st.default) return { cannot: `${req.name} is the default export of ${req.src}: a default export moves with no name to re-export` };
    const dsf = program.getSourceFile(T.abs(req.dst));
    if (dsf && moduleBindings(dsf).has(req.name)) return { refused: [{ path: req.dst, why: `${req.dst} already binds ${req.name}` }], stats: S.stats };
    const style = styleOf(sf);
    const prefs = { allowTextChangesInNewFiles: true, includeInteractiveActions: true, quotePreference: style.quote };
    const range = { pos: st.start, end: st.end };
    const can = (S.svc.getApplicableRefactors(sf.fileName, range, prefs, "invoked", undefined, true) || [])
      .some((r) => r.actions.some((a) => a.name === "Move to file"));
    if (!can) return { cannot: `the compiler cannot move a ${st.kind} to another file` };
    const before = exportedNames(sf);
    const got = S.svc.getEditsForRefactor(sf.fileName, style.fmt, range, "Move to file", "Move to file", prefs, { targetFile: T.abs(req.dst) });
    const texts = new Map();
    const made = [];
    for (const c of (got && got.edits) || []) {
      const rel = T.inTree(c.fileName);
      if (rel === null) continue;
      if (c.isNewFile) made.push(rel);
      let text = c.isNewFile ? "" : T.readFile(c.fileName);
      for (const e of fromEnd(c.textChanges, (x) => x.span.start)) text = text.slice(0, e.span.start) + e.newText + text.slice(e.span.start + e.span.length);
      texts.set(rel, text);
    }
    if (!texts.has(req.dst)) return { cannot: `the compiler's move of ${req.name} wrote nothing to ${req.dst}` };
    const bridged = st.names.filter((x) => before.has(x));
    let spec = path.posix.relative(path.posix.dirname(req.src), req.dst).replace(/\.(d\.ts|tsx?|mts|cts|jsx?|mjs|cjs)$/, "");
    if (!spec.startsWith(".")) spec = "./" + spec;
    if (bridged.length) {
      const src = texts.has(req.src) ? texts.get(req.src) : sf.text;
      const tail = src.length && !src.endsWith("\n") ? style.nl : "";
      texts.set(req.src, src + tail + `export ${st.type_only ? "type " : ""}{ ${bridged.join(", ")} } from ${style.q}${spec}${style.q};` + style.nl);
    }
    for (const [rel, text] of texts) T.set(rel, text);
    const after = exportedNames(ts.createSourceFile(sf.fileName, texts.get(req.src) || sf.text, ts.ScriptTarget.Latest, true));
    const notes = [...after].filter((x) => !before.has(x)).sort().map((x) => `${x} is now exported from ${req.src} (the moved code imports it)`)
      .concat(made.sort().map((rel) => `created ${rel}`));
    const residuals = [];
    if (bridged.length) {
      const dst = ts.createSourceFile(T.abs(req.dst), texts.get(req.dst), ts.ScriptTarget.Latest, true);
      for (const st2 of dst.statements) {
        if ((ts.isImportDeclaration(st2) || ts.isExportDeclaration(st2)) && st2.moduleSpecifier && ts.isStringLiteral(st2.moduleSpecifier)
            && landing(T.abs(req.dst), st2.moduleSpecifier.text) === req.src) {
          residuals.push({ path: req.dst, line: lineOf(dst, st2.getStart(dst)), kind: "bridge-cycle",
            detail: `${req.dst} imports ${req.src}, which re-exports from ${req.dst}: a cycle (a top-level use at load time throws)` });
        }
      }
    }
    for (const m of mockCalls((at) => at === req.src)) {
      residuals.push({ path: m.rel, line: m.line, kind: "mock-path",
        detail: `${m.callee}("${m.spec}") mocks ${req.src}; an importer now reading ${req.name} from ${req.dst} is not mocked by it` });
    }
    return { files: [...texts.keys()].sort().map((rel) => ({ path: rel, new: made.includes(rel), text: texts.get(rel) })),
      bridged, notes, residuals, stats: S.stats };
  }

  function exportsOf(req) {
    if (!S) return { error: "exports_of before ls_open" };
    const checker = S.svc.getProgram().getTypeChecker();
    const ms = checker.getSymbolAtLocation(sourceOf(req.file));
    return { names: ms ? checker.getExportsOfModule(ms).map((x) => x.name).sort() : [], stats: S.stats };
  }

  // The top-level names `st` reads: an identifier whose symbol is declared by another
  // top-level statement of `sf`, or bound by one of its imports.
  function readsOf(sf, st, checker, own) {
    const out = new Set();
    const topOf = (d) => { let n = d; while (n && n.parent && !ts.isSourceFile(n.parent)) n = n.parent; return n; };
    (function walk(n) {
      if (ts.isIdentifier(n) && !(n.parent && n.parent.name === n && (ts.isDeclaration(n.parent) || ts.isPropertyAccessExpression(n.parent)))) {
        let sym = ts.isShorthandPropertyAssignment(n.parent) ? checker.getShorthandAssignmentValueSymbol(n.parent) : checker.getSymbolAtLocation(n);
        for (const d of (sym && sym.declarations) || []) {
          if (d.getSourceFile() !== sf) continue;
          const top = topOf(d);
          if (top && top !== st && (ts.isImportDeclaration(top) || sf.statements.includes(top))) { out.add(n.text); break; }
        }
      }
      ts.forEachChild(n, walk);
    })(st);
    for (const x of own) out.delete(x);
    return [...out].sort();
  }

  function blocks(req) {
    if (!S) return { error: "blocks before ls_open" };
    const sf = sourceOf(req.file);
    const checker = S.svc.getProgram().getTypeChecker();
    const out = [];
    const imports = [];
    for (const st of sf.statements) {
      const start = st.getStart(sf);
      const end_line = lineOf(sf, st.end);
      if (ts.isImportDeclaration(st)) {
        const c = st.importClause;
        const nb = c && c.namedBindings;
        imports.push({ line: lineOf(sf, start), end_line, text: sf.text.slice(start, st.end), spec: st.moduleSpecifier.text,
          landing: landing(sf.fileName, st.moduleSpecifier.text), type_only: !!(c && c.isTypeOnly),
          default: c && c.name ? c.name.text : null, namespace: nb && ts.isNamespaceImport(nb) ? nb.name.text : null,
          names: nb && ts.isNamedImports(nb) ? nb.elements.map((e) => ({ name: (e.propertyName || e.name).text,
            alias: e.propertyName ? e.name.text : null, type_only: !!e.isTypeOnly })) : [] });
        continue;
      }
      const lead = ts.getLeadingCommentRanges(sf.text, st.pos) || [];
      const names = [...moduleBindings(ts.factory.createSourceFile([st], sf.endOfFileToken, 0))];
      const flags = ts.getCombinedModifierFlags(st);
      out.push({ line: lineOf(sf, lead.length ? lead[0].pos : start), end_line, start_line: lineOf(sf, start),
        start_col: sf.getLineAndCharacterOfPosition(start).character,
        kind: ts.isVariableStatement(st) ? "VariableStatement" : K[st.kind], names,
        exported: (flags & ts.ModifierFlags.Export) !== 0 || ts.isExportDeclaration(st) || ts.isExportAssignment(st),
        default: ts.isExportAssignment(st) ? !st.isExportEquals : (flags & ts.ModifierFlags.Default) !== 0,
        type_only: TYPE_ONLY().includes(st.kind), reads: readsOf(sf, st, checker, names) });
    }
    return { blocks: out, imports, stats: S.stats };
  }

  // Each project's outputs mapped back to the sources they are built from: an entry a
  // package names under `dist/` (unbuilt) reads as its source.
  // The configs that build each project: its own, and a `tsconfig.<x>.json` beside it (a
  // `tsconfig.build.json` holding the `outDir`).
  function buildConfigs() {
    const T = S.tree;
    const dirs = new Set(S.projects.map((p) => path.posix.dirname(p.rel)));
    const out = new Set(S.projects.map((p) => p.abs));
    for (const f of T.view().files) {
      if (/^tsconfig\.[^/]+\.json$/.test(path.posix.basename(f)) && dirs.has(path.posix.dirname(f))) out.add(T.abs(f));
    }
    // a config another one extends is a base, not a build
    const bases = new Set();
    for (const abs of out) {
      let raw;
      try { raw = ts.readConfigFile(abs, T.readFile).config || {}; } catch (e) { continue; }
      for (const x of [].concat(raw.extends || [])) {
        if (typeof x === "string" && x.startsWith(".")) bases.add(path.resolve(path.dirname(abs), x.endsWith(".json") ? x : x + ".json"));
      }
    }
    return [...out].filter((f) => !bases.has(f) || S.projects.some((p) => p.abs === f)).sort();
  }

  // Each build config's outputs mapped back to the sources they are built from, emitted in
  // place (no `outDir`) or not: an entry a package names under `dist/` (unbuilt) reads as its
  // source. `S.outRoots`: every `outDir`/`declarationDir`.
  function outputsToSources() {
    const out = new Map();
    const roots = new Set();
    for (const abs of buildConfigs()) {
      let pc;
      try { pc = parsed(abs); } catch (e) { continue; }
      if (pc.options.noEmit) continue;
      for (const d of [pc.options.outDir, pc.options.declarationDir]) if (d) roots.add(S.tree.relOf(d));
      for (const f of pc.fileNames) {
        if (DECL.test(f)) continue;
        try {
          for (const o of ts.getOutputFileNames(pc, f, false)) if (o !== f) out.set(o, f);
        } catch (e) { /* a file the config emits nothing for */ }
      }
    }
    S.outRoots = [...roots];
    return out;
  }

  function outputs() {
    const T = S.tree;
    if (!S.outs || S.outs.gen !== T.gen) S.outs = { gen: T.gen, map: outputsToSources() };
    return S.outs.map;
  }

  // The workspace package holding `rel` (its directory; "." the root).
  function packageOf(rel) {
    let best = ".";
    for (const d of S.packages) if (d !== "." && (rel === d || rel.startsWith(d + "/")) && d.length > best.length) best = d;
    return best;
  }

  const inTreeDir = (d) => d === "." || S.tree.view().dirs.has(d);
  const underOutRoot = (rel) => (outputs(), S.outRoots).some((d) => rel.startsWith(d + "/"));

  // The packages a project owns a source of, and the top-level directories of a package holding
  // one (`packages/kit/src`), each read off the files -- never off where a tsconfig sits. A
  // declaration file is no source: a project with no `include` owns a bundler's `dist/*.d.ts`.
  function homes() {
    if (S.homes && S.homes.gen === S.tree.gen) return S.homes;
    const pkgs = new Set();
    const dirs = new Set();
    for (const f of S.owned) {
      if (DECL.test(f)) continue;
      const rel = S.tree.inTree(f);
      if (rel === null) continue;
      const pkg = packageOf(rel);
      const rest = pkg === "." ? rel : rel.slice(pkg.length + 1);
      pkgs.add(pkg);
      if (rest.includes("/")) dirs.add(path.posix.join(pkg, rest.split("/")[0]));
    }
    S.homes = { gen: S.tree.gen, pkgs, dirs };
    return S.homes;
  }

  const restOf = (rel, pkg) => (pkg === "." ? rel : rel.slice(pkg.length + 1));
  const stemOf = (rel) => rel.replace(DECL, "").replace(/\.[^./]+$/, "");
  // A code path of a package that mirrors a project source of the same package under another
  // top-level directory -- `dist/sse/feed.js`, `lib/sse/feed.js` or `dist/src/sse/feed.js` for
  // `src/sse/feed.ts`, `index.js` at the top for `src/index.ts`: what a build writes from it.
  // One beside its source (`src/x.js`) never gets here: `leafSource` answers it as the twin.
  function mirrors(rel) {
    const pkg = packageOf(rel);
    const rest = stemOf(restOf(rel, pkg));
    const cut = rest.indexOf("/");
    const top = cut < 0 ? "" : rest.slice(0, cut);
    const tail = cut < 0 ? rest : rest.slice(cut + 1);
    for (const f of S.owned) {
      if (DECL.test(f)) continue;
      const r = S.tree.inTree(f);
      if (r === null || packageOf(r) !== pkg) continue;
      const own = stemOf(restOf(r, pkg));
      const c = own.indexOf("/");
      if (tail === (c < 0 ? own : own.slice(c + 1)) || (top && tail === own)) return true;
    }
    return false;
  }

  // A listed code file no build config maps back and no project owns, lying where a build
  // writes: under a build config's `outDir`/`declarationDir`, matched by an ignore rule (yet
  // committed), mirroring a project source (`mirrors`), or -- in a package that `builds` (a
  // build script, a bundler config) -- at its top level, or in a top-level directory holding
  // no project source of a package holding one (`dist/`, `config/`). Any other is
  // hand-written: its own source. A tsconfig alone writes only its outputs, which
  // `outputs()` and the `outDir`s already name.
  function builtHere(rel) {
    if (underOutRoot(rel) || S.ignored.has(rel) || mirrors(rel)) return true;
    const pkg = packageOf(rel);
    if (!S.builds.has(pkg)) return false;
    const rest = restOf(rel, pkg);
    const h = homes();
    return !rest.includes("/") || (h.pkgs.has(pkg) && !h.dirs.has(path.posix.join(pkg, rest.split("/")[0])));
  }

  // The source a package leaf names, one answer for `export_surface` and `sources_of`: the
  // file a build config builds it from (committed or not), else the leaf a project owns, else
  // the `.ts` a project owns beside a `.js` leaf (listed or not); a listed code leaf no build writes (`builtHere`)
  // is its own source; "" for a leaf naming no code (an asset, a directory, a path without its
  // suffix) or a code leaf the tree does not list that nothing would write; null for a code leaf
  // whose source is unknown -- listed where a build writes, or not listed where one would:
  // under an `outDir`, matched by a rule of the repo's (`ignored`), mirroring a project source,
  // or anywhere in a package that `builds`.
  function leafSource(leaf, ignored) {
    const T = S.tree;
    const src = outputs().get(T.abs(leaf));
    if (src) return T.relOf(src);
    if (S.owned.has(T.abs(leaf))) return leaf;
    if (!isCode(leaf)) return "";
    // the compiler resolves `x.js` to the `x.ts` a project owns, listed `x.js` or not
    const twin = twinOf(leaf);
    if (twin) return T.relOf(twin);
    if (T.view().files.has(leaf)) return builtHere(leaf) ? null : leaf;
    return underOutRoot(leaf) || (ignored && ignored.has(leaf)) || mirrors(leaf) || S.builds.has(packageOf(leaf)) ? null : "";
  }

  // A `*` leaf: the sources whose outputs it matches; [] when none does yet and its directory
  // is the tree's or a build config's output dir; null for a code pattern in a directory
  // neither holds.
  function patternSources(pat) {
    const T = S.tree;
    const re = globRe(pat);
    const hit = new Set();
    for (const [o, src] of outputs()) if (re.test(T.relOf(o))) hit.add(T.relOf(src));
    const dir = path.posix.dirname(pat.slice(0, pat.indexOf("*")) + "x");
    return hit.size || !isCode(pat) || inTreeDir(dir) || underOutRoot(pat) ? [...hit].sort() : null;
  }

  function sourcesOf(req) {
    if (!S) return { error: "sources_of before ls_open" };
    const ignored = new Set(req.ignored || []);
    const one = (leaf) => {
      if (leaf.includes("*")) return patternSources(leaf);
      const src = leafSource(leaf, ignored);
      return src === null ? null : src ? [src] : [];
    };
    return { sources: (req.leaves || []).map(one), stats: S.stats };
  }

  const KINDS = () => [[ts.SymbolFlags.Class, "class"], [ts.SymbolFlags.Interface, "interface"], [ts.SymbolFlags.TypeAlias, "type"],
    [ts.SymbolFlags.Enum, "enum"], [ts.SymbolFlags.Function, "function"], [ts.SymbolFlags.Variable, "const"],
    [ts.SymbolFlags.Module, "namespace"]];

  // The public surface of each entry: `{key, leaves}` read at the first module leaf the tree
  // holds (or whose output a project builds) -> {"entries": [{key, file | null, symbols}]}; a
  // symbol is {name, kind, decl_file, params?, ret?, members?, type?}, one row per call
  // signature (`name#k` past the first of an overload set), a class's public methods as
  // `Class.method`.
  function exportSurface(req) {
    if (!S) return { error: "export_surface before ls_open" };
    const T = S.tree;
    const program = S.svc.getProgram();
    const checker = program.getTypeChecker();
    const str = (t) => checker.typeToString(t, undefined, ts.TypeFormatFlags.NoTruncation);
    const sigRow = (sg, at) => ({
      params: sg.getParameters().map((p) => {
        const pd = p.valueDeclaration;
        return { name: p.name, optional: !!(pd && (pd.questionToken || pd.initializer)), rest: !!(pd && pd.dotDotDotToken),
          type: str(checker.getTypeOfSymbolAtLocation(p, pd || at)) };
      }),
      ret: str(sg.getReturnType()) });
    const members = (type, at) => checker.getPropertiesOfType(type).map((m) => ({ name: m.name,
      optional: (m.flags & ts.SymbolFlags.Optional) !== 0, type: str(checker.getTypeOfSymbolAtLocation(m, m.valueDeclaration || at)) }))
      .sort((a, b) => (a.name < b.name ? -1 : 1));
    const entries = [];
    // a module: a script (a CDN's UMD/IIFE bundle) exports nothing a consumer imports
    const isModule = (sf) => !!(sf && (sf.externalModuleIndicator || sf.commonJsModuleIndicator));
    for (const e of req.entries || []) {
      let file = null;
      let sf = null;
      let script = null;
      // a leaf whose source is unknown (a bundler's committed output) is read as published
      for (const leaf of e.leaves) {
        const f = leafSource(leaf) || (T.view().files.has(leaf) ? leaf : null);
        const at = f === null ? null : program.getSourceFile(T.abs(f));
        if (isModule(at)) { file = f; sf = at; break; }
        if (at && script === null) script = f;
      }
      if (!sf) { entries.push({ key: e.key, file: null, script, symbols: [] }); continue; }
      const ms = checker.getSymbolAtLocation(sf);
      const symbols = [];
      for (const ex of ms ? checker.getExportsOfModule(ms) : []) {
        const t = ex.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(ex) : ex;
        const decl = (t.declarations || [])[0];
        const at = decl || sf;
        const kind = (KINDS().find(([f]) => t.flags & f) || [0, "value"])[1];
        const base = { name: ex.name, kind, decl_file: decl ? T.relOf(decl.getSourceFile().fileName) : null };
        if (kind === "interface" || kind === "type") {
          const type = checker.getDeclaredTypeOfSymbol(t);
          symbols.push(Object.assign(base, { members: members(type, at), type: kind === "type" ? checker.typeToString(type, undefined, ts.TypeFormatFlags.NoTruncation | ts.TypeFormatFlags.InTypeAlias) : undefined }));
          continue;
        }
        if (kind === "class") {
          symbols.push(base);
          for (const m of (decl && decl.members) || []) {
            if (!ts.isMethodDeclaration(m) || !m.name || ts.isPrivateIdentifier(m.name)) continue;
            const flags = ts.getCombinedModifierFlags(m);
            if (flags & (ts.ModifierFlags.Private | ts.ModifierFlags.Protected)) continue;
            const sg = checker.getSignatureFromDeclaration(m);
            if (sg) symbols.push(Object.assign({ name: ex.name + "." + m.name.getText(), kind: "method", decl_file: base.decl_file }, sigRow(sg, m)));
          }
          continue;
        }
        const type = checker.getTypeOfSymbolAtLocation(t, at);
        const sigs = type.getCallSignatures();
        if (!sigs.length) { symbols.push(Object.assign(base, { type: str(type) })); continue; }
        sigs.forEach((sg, k) => symbols.push(Object.assign({}, base, { name: k ? `${ex.name}#${k}` : ex.name }, sigRow(sg, at))));
      }
      entries.push({ key: e.key, file, symbols: symbols.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0)) });
    }
    return { entries, stats: S.stats };
  }

  return { ls_open: lsOpen, references, classify, check_name: checkName, declarations, rename, overlay, reset,
    diagnostics, residuals, file_rename: fileRename, statement_of: statementOf, move_symbol: moveSymbol, export_surface: exportSurface,
    sources_of: sourcesOf, exports_of: exportsOf, blocks, unbuilt_of: unbuiltOf };
};
