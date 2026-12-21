"""What a package.json script writes, read off its command by the pack's command table.

`reach(pkg, name, book, packages)` answers for the script `name` of `pkg`, in two parts: what
it writes itself -- `none` (no file a package holds), `own` (into its own package only) or
`below` (it may write into a package under it) -- and, per other workspace package it runs
something in, what that writes there (`{dir: level}`). `writes()` is the first part.

A command is read word by word as the shell would split it (quotes, `\\` escapes, `#` at a
word's start, a newline or `&&` `||` `;` `|` `&` `(` `)` between commands); one it cannot
follow -- `` ` ``, `$(`, a here-document, an unclosed quote -- is `below`. A command reads
`none` or `own` only where every word of it is accounted for; any other is `below`. Each
command is read by its tool, the first word past `VAR=x` assignments and a `wrappers`
prefix (its flags skipped), a path's base name:

    dir_changers    move the directory the commands after it run in (a `( )` group, a
                    pipeline element or a `&` job ends the move; one naming no directory,
                    `popd`, leaves it unknown: `below` after it); writes nothing.
    managers        `cwd` flags move it (`pnpm -C packages/kit build`; past a script's name
                    the script's argument too, both read); `each` flags run it in every
                    package but the root (`all` flags add it), `select` flags in those they
                    name (a selector read by name, path or glob, a dependency graph one as
                    every package; one naming none is `below`); `switches`/`options` change
                    nothing it writes; any other flag is `below`; `run <script>` reads that
                    script, extra arguments appended; `exec` reads its command; a `builtins`
                    subcommand is `below`; any other first argument, of a `bare` manager, is
                    a script of the package or else a binary. A script no package it runs in
                    holds is `below`.
    runners         run tasks in other packages: the arguments of a `run` subcommand and
                    the values of `tasks` flags (`a,b`) name scripts (`pkg<scope>task` in
                    the packages `pkg` names), each read in each package holding it; `exec`
                    reads its command in each; `select`, `switches`, `options` as a
                    manager's.
    script_runners  each argument a glob of the package's scripts, each read in turn.
    command_runners each argument a command (`npm:<script>`: that script).
    tools           its row's `writes`. An `own` one is `below` where an argument names a
                    path in a package under this one.
    a redirect      into its own package `own`, into a package under it `below`.
    a glob path     read by its literal head: `below` where that may begin the name of
                    another package (`packages/k*`).

Any other tool may write anywhere below its package: `below`. A script reading itself back
(a cycle) adds nothing, one read again with other arguments is read again; a script the package lacks is `below` (it may be anything); a script
read reads its `lifecycle` ones too (`prebuild`, `postbuild`). Run in another package, a
command's level is that package's own, never this one's. A path an argument or a redirect
names outside its own package (`../kit-extra/dist`) is `below`, and the package holding it is
written.

WHAT IT CANNOT SEE
    * Shell expansion: a word holding a `$` is read as written; one naming a tool, a
      script, a path an `own` tool takes, or a redirect is `below`; a `$'...'` quote is
      unreadable.
    * What a script file (`node scripts/x.mjs`) does: `node` is no tool of the table, so
      `below`.
    * What a flag a row names (`switches`, `options`) does beyond taking its value: it is
      read as changing nothing written. Adding a flag a tool gains is the extension point.
"""
from __future__ import annotations

import fnmatch
import posixpath
import shlex
from typing import Any, Mapping, Sequence

LEVELS = ("none", "own", "below")
_SPLIT = {"&&", "||", ";", "|", "&", ";;", "|&"}
_PIPE = {"|", "|&"}
_GROUP = {"(", ")"}
_OPS = sorted({"&&", "||", ";;", "|&", ";", "|", "&", "(", ")", ">>", ">|", "&>>", "&>", ">&", "<&", "<<<", "<<",
               "<>", "<", ">"}, key=len, reverse=True)
_WRITE = {">", ">>", ">|", "&>", "&>>", ">&"}
_READ = {"<", "<&"}
_NO_FILE = {"/dev/null", "/dev/stdout", "/dev/stderr"}


def _max(a: str, b: str) -> str:
    return a if LEVELS.index(a) >= LEVELS.index(b) else b


class _Unreadable(ValueError):
    """A command the reader cannot follow."""


class _Word(str):
    """A word as the shell passes it; `expands` when the shell expands a `$` in it."""
    expands = False


def _lex(command: str) -> "list[str]":
    """The command's words (`_Word`) and operators (`str`), as the shell splits them."""
    out: "list[str]" = []
    word: "list[str] | None" = None
    quoted = expands = False
    i, n = 0, len(command)

    def end() -> None:
        nonlocal word, quoted, expands
        if word is not None:
            w = _Word("".join(word))
            w.expands = expands
            out.append(w)
        word, quoted, expands = None, False, False

    while i < n:
        c = command[i]
        if c == "\\" and command.startswith("\n", i + 1):
            i += 2
            continue
        if c in " \t\r":
            end()
            i += 1
            continue
        if c == "\n":
            end()
            out.append(";")
            i += 1
            continue
        if c == "#" and word is None:
            j = command.find("\n", i)
            i = n if j < 0 else j
            continue
        if c in ";&|()<>":
            if word is not None and c in "<>" and not quoted and "".join(word).isdigit():
                word, expands = None, False  # a file descriptor: `2>`
            end()
            op = next(o for o in _OPS if command.startswith(o, i))
            if op in ("<", ">") and command.startswith("(", i + 1):
                raise _Unreadable("a process substitution")
            out.append(op)
            i += len(op)
            continue
        if word is None:
            word = []
        if c == "\\":
            if i + 1 < n:
                word.append(command[i + 1])
            quoted = True
            i += 2
        elif c == "'":
            j = command.find("'", i + 1)
            if j < 0:
                raise _Unreadable("an unclosed quote")
            word.append(command[i + 1:j])
            quoted = True
            i = j + 1
        elif c == '"':
            quoted = True
            i += 1
            while True:
                if i >= n:
                    raise _Unreadable("an unclosed quote")
                d = command[i]
                if d == '"':
                    i += 1
                    break
                if d == "\\" and i + 1 < n and command[i + 1] in '"\\$`\n':
                    word.append("" if command[i + 1] == "\n" else command[i + 1])
                    i += 2
                    continue
                if d == "`" or command.startswith("$(", i):
                    raise _Unreadable("a command substitution")
                expands = expands or d == "$"
                word.append(d)
                i += 1
        else:
            if c == "`" or command.startswith("$(", i):
                raise _Unreadable("a command substitution")
            if c == "$" and command.startswith(("'", '"'), i + 1):
                raise _Unreadable("an ANSI-C or locale quote")
            expands = expands or c == "$"
            word.append(c)
            i += 1
    end()
    return out


def _items(command: str) -> "list[Any]":
    """The command's simple commands `(words, redirects)` in order, `(` and `)` between."""
    toks = _lex(command)
    out: "list[Any]" = []
    seg: "tuple[list[_Word], list[tuple[str, _Word]]] | None" = None
    piped = False
    # where the current and-or list starts in `out` (at its depth of `( )`)
    starts = [0]

    def wrap(at: int) -> None:
        # a subshell: no `cd` inside it persists past it
        out.insert(at, "(")
        out.append(")")

    i = 0
    while i < len(toks):
        t = toks[i]
        if isinstance(t, _Word):
            if seg is None:
                seg = ([], [])
                out.append(seg)
            seg[0].append(t)
        elif t in _SPLIT or t in _GROUP:
            if t == "&":
                # a background job is its whole and-or list (`cd x && a & b`: `b` at the top)
                wrap(starts[-1])
            elif seg is not None and (piped or t in _PIPE):
                wrap(next(k for k in range(len(out) - 1, -1, -1) if out[k] is seg))
            piped = t in _PIPE
            seg = None
            if t == "(":
                out.append(t)
                starts.append(len(out))
            elif t == ")":
                out.append(t)
                if len(starts) > 1:
                    starts.pop()
            if t in (";", "&", ";;"):
                starts[-1] = len(out)
        else:
            if t not in _WRITE and t not in _READ:
                raise _Unreadable("a here-document")
            nxt = toks[i + 1] if i + 1 < len(toks) else None
            if not isinstance(nxt, _Word):
                raise _Unreadable("a redirect naming no file")
            if seg is None:
                seg = ([], [])
                out.append(seg)
            seg[1].append((t, nxt))
            i += 1
        i += 1
    if seg is not None and piped:
        wrap(next(k for k in range(len(out) - 1, -1, -1) if out[k] is seg))
    return out


def _strip(words: "list[_Word]", wrappers: "Sequence[str]") -> "list[_Word]":
    """`words` past `VAR=x` assignments and wrapper prefixes (with their flags)."""
    split = sorted((w.split() for w in wrappers), key=len, reverse=True)
    i = 0
    while i < len(words):
        w = words[i]
        if "=" in w and not w.startswith("-") and w.split("=", 1)[0].replace("_", "").isalnum():
            i += 1
            continue
        hit = next((p for p in split if words[i:i + len(p)] == p), None)
        if hit is None:
            break
        i += len(hit)
        while i < len(words) and words[i].startswith("-"):
            i += 1
    return words[i:]


def _words(seq: "Sequence[str]") -> "list[_Word]":
    return [w if isinstance(w, _Word) else _Word(w) for w in seq]


class _Reader:
    def __init__(self, pkg: Any, book: "Mapping[str, Any]", packages: "Mapping[str, Any]",
                 seen: "dict[tuple[Any, ...], str | None]", into: "dict[str, str]"):
        self.pkg, self.book, self.packages, self.seen, self.into = pkg, book, packages, seen, into
        self.below = [d for d in packages if d != pkg.dir and (pkg.dir == "." or d.startswith(pkg.dir + "/"))]

    # -- places ------------------------------------------------------------------------------
    @staticmethod
    def _path(cwd: str, arg: str) -> "str | None":
        """`arg` as a path of the tree, None for one outside it."""
        if posixpath.isabs(arg):
            return None
        p = posixpath.normpath(posixpath.join(cwd, arg))
        return None if p == ".." or p.startswith("../") else p

    def _holder(self, path: "str | None") -> "str | None":
        """The workspace package holding `path`, None for none."""
        if path is None:
            return None
        hits = [d for d in self.packages if d == "." or path == d or path.startswith(d + "/")]
        return max(hits, key=lambda d: (d != ".", len(d)), default=None)

    def _inside(self, path: "str | None") -> bool:
        d = self.pkg.dir
        return path is not None and (d == "." or path == d or path.startswith(d + "/"))

    def _mark(self, d: str, level: str) -> None:
        if level != "none":
            self.into[d] = _max(self.into.get(d, "none"), level)

    def _place(self, cwd: str, arg: str) -> str:
        """`own` for a path of its own package, `below` for one in a package under it or
        outside it (that package written)."""
        p = self._path(cwd, arg)
        if self._inside(p):
            assert p is not None
            return "below" if any(p == d or p.startswith(d + "/") or (d.startswith(p + "/") and p != self.pkg.dir)
                                  for d in self.below) else "own"
        h = self._holder(p)
        if h is not None:
            self._mark(h, "below")
        return "below"

    def _target(self, cwd: str, arg: str) -> str:
        """`_place` of a path argument; a glob (`packages/k*`) by its literal head, `below`
        where that head may begin the name of a package other than its own."""
        g = next((k for k, c in enumerate(arg) if c in "*?[{"), None)
        if g is None:
            return self._place(cwd, arg)
        head = arg[:g]
        p = self._path(cwd, head.rsplit("/", 1)[0] if "/" in head else ".")
        if p is None:
            return "below"
        stem = posixpath.join("" if p == "." else p, head.rsplit("/", 1)[-1])
        if any(d not in (".", self.pkg.dir) and d.startswith(stem) for d in self.packages):
            return "below"
        # the directory the glob expands in: its own package's, or one holding another package
        return self._place(cwd, posixpath.relpath(p, cwd))

    def _in(self, d: str, level: str) -> str:
        """What running something writing `level` in package `d` writes for this one: in
        another package, nothing -- it is that package's (`into`)."""
        if d == self.pkg.dir:
            return level
        self._mark(d, level)
        return "none"

    def _reader(self, d: str) -> "_Reader":
        return _Reader(self.packages[d], self.book, self.packages, self.seen, self.into)

    def _targets(self, sel: "list[_Word]", cwd: str, root: bool = False) -> "list[str] | None":
        """The packages a `select` (or, with none, an `each`) flag runs in: a selector read by
        name, path or glob; any other (`...@x/kit`, `{.}`, `[origin/main]`), every package and
        the root; with none, every package but the root (`all`: it too). None: a selector
        naming no package."""
        every = [d for d in self.packages if d != "." or root]
        out: "set[str]" = set()
        for s in (_Word(x) for w in sel for x in w.split(",") if x):
            if s.startswith("!"):
                continue
            if s.expands or "..." in s or any(c in s for c in "^[]{}"):
                return list(self.packages)
            if s.startswith(".") or ("/" in s and not s.startswith("@")):
                p = self._path(cwd, s)
                hits = {d for d in self.packages if p is not None and fnmatch.fnmatchcase(d, p)}
            else:
                hits = {d for d, k in self.packages.items()
                        if k.name and (fnmatch.fnmatchcase(k.name, s) or fnmatch.fnmatchcase(k.name.split("/")[-1], s))}
            if not hits:
                return None
            out |= hits
        return sorted(out) or every

    # -- scripts and commands ---------------------------------------------------------------
    def script(self, name: str, extra: "Sequence[_Word]" = ()) -> str:
        cmd = self.pkg.scripts.get(name)
        if cmd is None or getattr(name, "expands", False):
            return "below"
        if any(a.expands for a in extra):
            return "below"
        # being read: a cycle, adding nothing; read: its level (its marks are made)
        key = (self.pkg.dir, name, *extra)
        if key in self.seen:
            return self.seen[key] or "none"
        self.seen[key] = None
        level = self.command(cmd + "".join(" " + shlex.quote(a) for a in extra))
        for p in self.book["lifecycle"]:
            if p + name in self.pkg.scripts:
                level = _max(level, self.script(p + name))
        self.seen[key] = level
        return level

    def command(self, cmd: str, cwd: "str | None" = None) -> str:
        try:
            items = _items(cmd)
        except _Unreadable:
            return "below"
        level, at, stack = "none", self.pkg.dir if cwd is None else cwd, []
        for it in items:
            if it == "(":
                stack.append(at)
            elif it == ")":
                at = stack.pop() if stack else at
            else:
                got, at = self.segment(it, at)
                level = _max(level, got)
        return level

    def _redirects(self, redirects: "Sequence[tuple[str, _Word]]", cwd: str) -> str:
        level = "none"
        for op, t in redirects:
            if op in _READ or (op == ">&" and (t.isdigit() or t == "-")) or t in _NO_FILE:
                continue
            level = _max(level, "below" if t.expands else self._target(cwd, t))
        return level

    def segment(self, seg: "tuple[list[_Word], list[tuple[str, _Word]]]", cwd: "str | None") -> "tuple[str, str | None]":
        """What one simple command writes, and the directory the next one runs in (None: a
        directory unknown)."""
        words, redirects = _strip(_words(seg[0]), self.book["wrappers"]), seg[1]
        if cwd is None:
            return ("below" if words or redirects else "none"), None
        if words and not words[0].expands and posixpath.basename(words[0]) in self.book["dir_changers"]:
            dest = next((a for a in words[1:] if not a.startswith("-")), None)
            moved = None if dest is None or dest.expands else self._path(cwd, dest)
            return self._redirects(redirects, cwd), moved
        holder = self._holder(cwd)
        if holder != self.pkg.dir:
            if holder is None:
                return ("below" if words or redirects else "none"), cwd
            return self._in(holder, self._reader(holder).segment((words, list(redirects)), cwd)[0]), cwd
        level = self._redirects(redirects, cwd)
        return (_max(level, self._tool(words, cwd)) if words else level), cwd

    def _tool(self, words: "list[_Word]", cwd: str) -> str:
        b = self.book
        if words[0].expands:
            return "below"
        tool, args = posixpath.basename(words[0]), words[1:]
        if tool in b["managers"]:
            return self._manager(b["managers"][tool], args, cwd)
        if tool in b["runners"]:
            return self._runner(b["runners"][tool], args, cwd)
        if tool in b["script_runners"]:
            level = "none"
            for g in (a for a in args if not a.startswith("-")):
                if g.expands:
                    return "below"
                for n in [k for k in self.pkg.scripts if fnmatch.fnmatchcase(k, g)] or [g]:
                    level = _max(level, self.script(n))
            return level
        if tool in b["command_runners"]:
            level = "none"
            for a in (a for a in args if not a.startswith("-")):
                level = _max(level, self.script(a[4:]) if a.startswith("npm:") else self.command(a, cwd))
            return level
        row = b["tools"].get(tool)
        if row is None:
            return "below"
        if row["writes"] == "none":
            return "none"
        level = "own"
        for a in args:
            v = a.split("=", 1)[1] if a.startswith("-") and "=" in a else a
            if a.expands:
                level = "below"
            elif v and not v.startswith("-") and not v.startswith(("http:", "https:")):
                level = _max(level, self._target(cwd, v))
        return level

    # -- managers and runners ---------------------------------------------------------------
    @staticmethod
    def _flag(m: "Mapping[str, Any]", args: "list[_Word]", i: int) -> "tuple[str, _Word | None, int] | None":
        """`(kind, value, width)` of a `cwd`/`each`/`select` entry of `m` at `args[i]`."""
        for kind in ("each", "select", "cwd"):
            for e in m.get(kind, ()):
                p = e.split()
                if len(p) > 1 and args[i:i + len(p)] == p:
                    return kind, None, len(p)
        a = args[i]
        key, eq, val = a.partition("=")
        hit = next((k for k in ("each", "select", "cwd") if key in m.get(k, ())), None)
        if hit is None:
            return None
        if hit == "each":
            return hit, None, 1
        if eq:
            v = _Word(val)
            v.expands = a.expands
            return hit, v, 1
        return hit, (args[i + 1] if i + 1 < len(args) else _Word("")), 2

    def _many(self, act: "tuple[str, Any, Any]", targets: "Sequence[str]", every: bool) -> str:
        """`act` run in each of `targets`: a script in those holding it -- run in `every`
        package, only those (a bare word, in a package named, may be a binary)."""
        if act[0] == "script" or (act[0] == "bare" and every):
            targets, act = [d for d in targets if act[1] in self.packages[d].scripts], ("script", act[1], act[2])
            if not targets:
                return "below"
        level = "none"
        for d in targets:
            level = _max(level, self._in(d, self._act(self._reader(d), act, d)))
        return level

    @staticmethod
    def _act(r: "_Reader", act: "tuple[str, Any, Any]", cwd: str) -> str:
        kind, what, extra = act
        if kind == "command":
            return r.segment((list(what), []), cwd)[0] if what else "none"
        if kind == "bare" and what not in r.pkg.scripts:
            return r.segment(([what] + list(extra), []), cwd)[0]
        return r.script(what, extra)

    @staticmethod
    def _option(r: "Mapping[str, Any]", a: str) -> "int | None":
        """Words a flag of row `r` takes (`switches` 1, `options` 2, `--x=v` 1); None: no row
        names it."""
        key, eq, _ = a.partition("=")
        if key in r["switches"]:
            return 1
        return (1 if eq else 2) if key in r["options"] else None

    def _manager(self, m: "Mapping[str, Any]", args: "list[_Word]", cwd: str) -> str:
        each, root, late, sel, at = False, False, False, [], cwd
        moved: "str | None" = None
        sub: "_Word | None" = None
        kept: "list[_Word]" = []
        i = 0
        while i < len(args):
            a = args[i]
            named = sub is not None and sub in m["run"] and any(not k.startswith("-") for k in kept)
            scan = a != "--" and (sub is None or (sub in m["run"] and "--" not in kept)
                                  or (sub in m["exec"] and all(k.startswith("-") and k != "--" for k in kept)))
            hit = self._flag(m, args, i) if scan else None
            if hit is not None:
                kind, flag, width = hit
                if kind == "each":
                    each = True
                    late = late or named
                    i += width
                    continue
                if not flag or flag.expands:
                    return "below"
                val: _Word = flag
                if kind == "select":
                    sel.append(val)
                elif named:
                    # past the script's name: its own argument, or (`npm --prefix`) a move
                    moved = self._path(at, val)
                    if moved is None:
                        return "below"
                    kept.extend(args[i:i + width])
                else:
                    nxt = self._path(at, val)
                    if nxt is None:
                        return "below"
                    at = nxt
                late = late or (named and kind != "cwd")
                i += width
                continue
            if scan and not named and a.startswith("-"):
                if a.partition("=")[0] in m["all"]:
                    root = True
                    i += 1
                    continue
                w = self._option(m, a)
                if w is None:
                    return "below"
                i += w
                continue
            if sub is None:
                sub = a
            else:
                kept.append(a)
            i += 1
        if sub is None:
            return "none"
        if sub in m["exec"]:
            j = next((k for k, x in enumerate(kept) if x == "--" or not x.startswith("-")), len(kept))
            act: "tuple[str, Any, Any]" = ("command", kept[j + 1:] if kept[j:j + 1] == ["--"] else kept[j:], None)
        elif sub in m["run"]:
            words = [k for k in kept if k != "--"]
            name = next((k for k in words if not k.startswith("-")), None)
            if name is None:
                return "none"
            act = ("script", name, words[words.index(name) + 1:])
        elif sub in m["builtins"] or not m["bare"]:
            return "below"
        else:
            act = ("bare", sub, [k for k in kept if k != "--"])

        def here(d: str) -> str:
            holder = self._holder(d)
            if holder is None:
                return "below"
            return self._in(holder, self._act(self if holder == self.pkg.dir else self._reader(holder), act, d))
        if each or sel:
            targets = self._targets(sel, at, root)
            if targets is None:
                return "below"
            # a flag after the script's name may be the script's own argument: read both
            holder = self._holder(at)
            mine = late and holder is not None and act[1] in self.packages[holder].scripts
            level = _max(self._many(act, targets, each), here(at) if mine else "none")
        else:
            level = here(at)
        return level if moved is None else _max(level, here(moved))

    def _runner(self, r: "Mapping[str, Any]", args: "list[_Word]", cwd: str) -> str:
        tasks: "list[_Word]" = []
        named: "list[_Word]" = []
        sel: "list[_Word]" = []
        sub: "_Word | None" = None
        run: "list[_Word] | None" = None
        passthru: "list[_Word]" = []
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--":
                passthru = args[i + 1:]
                break
            key, eq, val = a.partition("=")
            if key in r["tasks"] or key in r["select"]:
                v = _Word(val) if eq else (args[i + 1] if i + 1 < len(args) else _Word(""))
                if not v or v.expands or a.expands:
                    return "below"
                if key in r["tasks"]:
                    # a task flag names a task, never `pkg<scope>task`
                    named.extend(_Word(t) for t in v.split(",") if t)
                else:
                    sel.append(v)
                i += 1 if eq else 2
                continue
            if a.startswith("-"):
                w = self._option(r, a)
                if w is None:
                    return "below"
                i += w
                continue
            if sub is None:
                sub = a
                if sub not in r["run"] and sub not in r["exec"]:
                    if sub in r["builtins"] or not r["bare"]:
                        return "below"
                    tasks.append(a)
            elif sub in r["exec"]:
                run = args[i:]
                break
            else:
                tasks.append(a)
            i += 1
        if sub is None:
            return "none"
        if sub in r["exec"]:
            every = self._targets(sel, cwd)
            if every is None:
                return "below"
            return self._many(("command", run if run is not None else passthru, None), every, True)
        level = "none"
        for t in tasks + named:
            if t.expands:
                return "below"
            scoped = t in tasks and bool(r["scope"]) and r["scope"] in t
            scope, task = t.split(r["scope"], 1) if scoped else ("", str(t))
            pick = self._targets(sel + [_Word(scope)] if scope else sel, cwd)
            if pick is None:
                return "below"
            # `app:build:prod`: the target `build:prod`, or `build` under a configuration
            names = list(dict.fromkeys([task, task.split(r["scope"])[0] if scoped else task]))
            name = next((n for n in names if any(n in self.packages[d].scripts for d in pick)), task)
            level = _max(level, self._many(("script", name, passthru), pick, True))
        return level


def reach(pkg: Any, name: str, book: "Mapping[str, Any]", packages: "Sequence[Any]") -> "tuple[str, dict[str, str]]":
    """What the script `name` of `pkg` writes itself, and in each other package it runs
    something in (module docstring)."""
    into: "dict[str, str]" = {}
    by_dir = {p.dir: p for p in packages}
    by_dir.setdefault(pkg.dir, pkg)
    level = _Reader(pkg, book, by_dir, {}, into).script(name)
    into.pop(pkg.dir, None)
    return level, into


def writes(pkg: Any, name: str, book: "Mapping[str, Any]", packages: "Sequence[Any]") -> str:
    """`none`, `own` or `below`: what the script `name` of `pkg` writes itself."""
    return reach(pkg, name, book, packages)[0]
