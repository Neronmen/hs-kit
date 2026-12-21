# rops configuration

Keys live in `.rops.env` at the repo root. A real environment variable of the same name always
wins, so a one-off override needs no edit:

```
ROPS_HOST=other-box hs-rops doctor
```

`doctor` writes this file on first use in a repo and adds it to `.git/info/exclude` — the LOCAL
ignore list, never the repo's `.gitignore`, which belongs to the repo and may not be yours to
change.

Inline comments are stripped at the first `" #"` (space-hash). A value containing `" #"` would be
truncated — keep values quote-free and comment-free.

## Connection

| Key | Default | Notes |
|---|---|---|
| `ROPS_HOST` | — | **Never detected.** An ssh alias or `user@host`. Put `HostName`/`Port`/`User`/`IdentityFile` in `~/.ssh/config` and add `ControlMaster auto` + `ControlPersist 10m` — without multiplexing every verb pays a fresh TCP+auth handshake, and a verb makes several ssh calls. Measured: 3.3s multiplexed vs 6.4s bare. |
| `ROPS_SSH_OPTS` | *(empty)* | Extra `ssh` flags, split with `shlex`. |

## Paths

| Key | Default | Notes |
|---|---|---|
| `ROPS_REMOTE_DIR` | `~/rops/<repo-name>` | Detected. A directory the tool owns, not a mirror of a real checkout — so `--delete` cannot eat someone's working tree. A linked worktree: `~/rops/<main>--<dir>`. |
| `ROPS_RSYNC_EXCLUDES` | detected | Comma-separated; the floor (`.git/`, `.venv/`, `__pycache__/`, `node_modules/`, caches) is always present, plus whatever `.gitignore` lists. Negations (`!x`) are dropped: rsync would read a literal `!` filename. |
| `ROPS_LANE_KEEP` | empty | Comma-separated directories a `lane` REBUILD carries over from the old tree, on top of the floor. See **Keeping a directory across a rebuild** below. |
| `ROPS_LOG_DIR` | `/tmp/rops`, or `/tmp/rops/<lane>` when a lane is in effect | Where full logs stay, ON THE REMOTE. Behavior 4. A value declared in a layer weaker than the one naming the lane (a `.rops.env` value under an exported `ROPS_LANE`) yields to the per-lane dir, so two lanes never share one. |
| `ROPS_TAIL` | `60` | Lines returned. The rest stays remote; rops prints the path and line count so you can `fetch` it. |

### Keeping a directory across a rebuild

The floor a `lane` rebuild always carries is `.venv` + `logs`, plus whatever the
`ROPS_CMD_*` lines put on PATH as `$PWD/<name>/bin` — this repo's `.venv-ci` is found
that way and needs no entry. Every kept name is also protected from the lane's
`--delete`, so the two can never disagree.

The shared excludes are perishable on a push: a dir removed locally leaves the lane whole,
caches included. A kept name guards the lane root (`/logs/`), not `app/logs/`. `sync --back` keeps
plain excludes.

Declare a name in `ROPS_LANE_KEEP` only when it lives ONLY on the lane and detection
cannot see it — a model cache, a fixture corpus. A venv named in no list is destroyed twice over, by `rm -rf` on a rebuild and by `--delete` on every
run after.

## Execution

| Key | Default | Notes |
|---|---|---|
| `ROPS_PATH_PREPEND` | — | Prepended to `PATH`. A non-interactive ssh shell often lacks `~/.local/bin`: rc=127 then reads as "uv is not installed", not "PATH is wrong". `doctor` checks every alias's binary. |
| `ROPS_ENV` | — | Comma-separated `K=V` exported before every command. Database URLs belong here. Belongs to the lane its layer names — see `references/lane-deps.md` § A lane's env. |
| `ROPS_LOCK_ENV` | — | Comma-separated `ROPS_ENV` names that are exclusive (a DB URL): two runs exporting the same value take turns. Every run also locks its remote dir, so two runs on one lane always take turns; a `--at` worktree has its own dir but the lane's env, which only this key covers. The waiting run prints who holds the lock (names, never values). |
| `ROPS_LOCK` | — | Comma-separated lock names a run queues on machine-wide for its whole life, behind any run holding the same name — for what no lane dir or `ROPS_LOCK_ENV` names (a shared fixture server). `run --lock NAME` (repeatable, also on every `ROPS_CMD_*` alias) adds to it for one call. For one step only: `rops_lock NAME -- STEP` (`references/pools.md`). |
| `ROPS_RUN_TMPDIR` | `off` | `on`: each run exports a `TMPDIR` of its own under the host's, removed when its bash exits (not under `ROPS_SHELL=sh`, nor for a command that `exec`s or sets its own EXIT trap); a host `TMPDIR` that cannot hold one ends the run rc 2. For one user's concurrent pytest runs; off by default since a set `TMPDIR` changes what a command picking its own temp root decides. |
| `ROPS_SUMMARY_CHECK` | `on` | One pytest printing into the log (`[cd/export … &&] pytest … [| tail/tee]`) owes it a `N passed in Xs` line; none makes the run red. Other shapes (`;`, `||`, `bash -c`, `> f`), `-qq`, `-p no:terminal`, a timeout, `--at`/`--hosts` owe none. `-q` plus addopts `-q` drops the line: `off`. |
| `ROPS_LOCK_WAIT` | `1800` | Seconds a run (and a lane rebuild) waits for all its seats, every pool on one deadline, then gives up with rc 75 and nothing run. `--lock-wait S` wins over it; `references/pools.md` has the rest. |
| `ROPS_CORES` | its width | A plain `run`'s `cpu` seats (N or `all`), under `--cores`; an alias asks its own width (`references/pools.md`). |
| `ROPS_CARRY_PLANS` | `on` | `off`: none. `ROPS_PLANS_EXTRA=*.py` adds globs. |
| `ROPS_CPU_CAP` | 70% of `nproc` | Seats in the `cpu` pool (a container's quota). |
| `ROPS_CPU_BRAKE` | `on` | `off`: free seats ignore the 1-minute load. |
| `ROPS_LANE_EDITS` | `refuse` | A rebuild (or a `sync` onto a lane) over paths changed ON the lane since rops last wrote it (a tracked edit, an unignored new file; for a rebuild, a commit) refuses by name with rc 3, before anything is pushed or reset. `discard` rebuilds over them and lists them (one call: `--discard-lane-edits`). Scope: Lane ownership below. |
| `ROPS_LANE_SETUP` | — | A command every `lane` build or rebuild runs in the lane after its sync (so also a `run --lane` that rebuilds): the repo's own idempotent setup, such as creating the database its `ROPS_ENV` names. Runs with `ROPS_ENV` exported; prints `setup: rc=0`, and a failure fails the build naming this key. rops knows nothing of what it sets up. |
| `ROPS_ENV_CHECK` | — | A command failing while what `ROPS_ENV` names is missing (`psql "$DB_URL" -c 'select 1'`), run before every command; nonzero refuses with exit 3, values masked. `references/lane-deps.md` § A lane's env. |
| `ROPS_IDLE_WARN` | `300` | Seconds (`off`: none). A run whose far group stays under 5% of one core that long gets one stderr note: what it waits on (`wchan`), its busiest processes. Advisory; catches a resource lost mid-run, which `ROPS_ENV_CHECK` cannot. |
| `ROPS_LANE_SYNC_CMD` | `uv sync --frozen --group dev --all-extras` | The sync a `lane` runs after rsync; set = always runs as typed. The default is skipped — with the reason printed — where the repo has no `uv.lock` (`--frozen` would refuse there and the lane died after every earlier step was right) or neither `pyproject.toml` nor `uv.lock` at all; set this key to force a sync anyway. |
| `ROPS_LANE_NODE` | `auto` | Node installs a `lane` build runs after the Python sync, one per dir holding a lockfile. `auto`: every carried lockfile dir, any depth, a dir whose tool the host lacks skipped with a note; `off`: none; else a comma list of dirs (`dir` or `dir=command`, `\,` for a comma in a command), each required. `--no-sync` skips them too. Detail: `references/lane-deps.md`. |
| `ROPS_TMUX_SESSION` | `live` | Only used with `--tmux`. Created on demand with `window-size latest`, so the pane sizes to whichever client is attached rather than the smallest one. |

### A lane's env

Which lane an env belongs to, its `{lane}`/`{lane_id}` tokens, and the per-lane resource a lane needs created and checked: `references/lane-deps.md` § A lane's env.

## Command aliases

Every `ROPS_CMD_<NAME>` becomes a verb. The name is uppercase in the key, lowercase on the
command line:

```
ROPS_CMD_TEST=uv run python -m pytest -q      ->  hs-rops test -- -n 8
ROPS_CMD_LINT=uv run ruff check .             ->  hs-rops lint
ROPS_CMD_BUILD=docker build -t app .          ->  hs-rops build
```

An alias reads its own options (`--timeout`, `--lock`, `--sync`, ...) off the front; from the
first token they do not take, the rest is appended to the command as it stands —
`hs-rops test --lock x -n 8` sends `-n 8`. A `--` ends the alias's own options early, so an
option the alias also has (`--timeout`) can reach the command.

Detection proposes these from the repo's own files: `pyproject.toml` (+`uv.lock`/`[tool.uv]`),
`package.json` scripts (with pnpm/yarn/npm chosen by lockfile), `Makefile` targets, `go.mod`,
`Cargo.toml`. First source that answers a key wins; later ones only fill gaps.

## Suite recipe

`hs-run suite next` reports whether a fresh remote suite run exists for the tree as it stands
now — three keys, never detected, resolved as one recipe by `rops.ropslib.suite.
resolve_suite_recipe` (`doctor`'s own config check reads the same function, so the two callers
can never disagree about what "complete" means):

| Key | Default | Notes |
|---|---|---|
| `ROPS_SUITE_LANE` | — | The alias that runs the suite: `<NAME>` in `ROPS_CMD_<NAME>`, uppercase in the key. |
| `ROPS_JUNIT_<NAME>` | — | The remote path the `ROPS_SUITE_LANE` alias leaves its junit XML at, matching `ROPS_CMD_<NAME>`'s own `<NAME>`. |

`hs-run suite next` and `doctor` both refuse, before either hands out a chain or checks a PATH,
when `ROPS_CMD_<NAME>` is not declared, or when `<name>` lowercased collides with a built-in verb
(`sync`, `lane`, `run`, `fetch`, `ci`, `gitlab`, `bench`, `kill`, `lock`, `doctor`). A collision does not
lose quietly to the alias: it crashes every `hs-rops` invocation for the whole process.

```
ROPS_SUITE_LANE=TEST
ROPS_CMD_TEST=uv run python -m pytest -q --junitxml=/tmp/junit.xml
ROPS_JUNIT_TEST=/tmp/junit.xml
```

`doctor` prints `ROPS_SUITE_LANE` and the matching `ROPS_JUNIT_<NAME>` in its config block only
once a lane is declared, and a `[FAIL] suite ...` line naming both the key and the value that
does not resolve when the recipe is incomplete — never a line at all when `ROPS_SUITE_LANE`
itself is unset.

## Benchmarking

`bench`'s keys (`ROPS_BENCH_*`, `ROPS_MAX_LOAD`, `ROPS_COOLDOWN_TIMEOUT`, `ROPS_MIN_FREE_KB`, `ROPS_SCRATCH_*`, `ROPS_LOGIN_SHELL`) live with the recipes that use them: `references/measuring.md` § Benchmarking keys.

## Repo-local keys

A verb under `<repo>/.claude/rops/verbs/` may read any key it likes. It should call
`cfg.require(KEY, why)` rather than defaulting, so a missing value fails loudly.

Worked example — the `db` verb in document-intake declares `ROPS_COMPOSE_PROJECT`,
`ROPS_COMPOSE_FILES`, `ROPS_COMPOSE_ENV`, `ROPS_DB_SERVICE`, `ROPS_DB_CONTAINER`,
`ROPS_DB_USER`, `ROPS_DB_NAME`.

`ROPS_COMPOSE_ENV` is not optional there: `docker compose up -d postgres-test` interpolates the
WHOLE file before it picks a service, so a variable another service marks required must still be
set even when you only touch postgres. Leaving it out fails with an interpolation error naming a
service you never asked to start — and if the verb pipes that through `tail`, the error reaches
you as rc=0 and a reset that silently did nothing.

## Lane ownership

A lane records the checkout that built it in `~/rops/.lane-src/<name>` as `<host>:<path>` plus the
checkout's own id (kept in its git dir, one per worktree). The id decides, so a hostname change does
not lock a tree out of its own lane; a record without an id matches by `<host>:<path>`.

- A rebuild from another checkout refuses with rc 3 and names both trees; `--rebind` hands the lane over.
- A lane built before owners were recorded has none: its first rebuild refuses once (rc 3) and names
  this tree's HEAD and the local worktrees whose history holds the lane's HEAD. Rebuild it with
  `--rebind` from THAT tree, not from wherever the shell stands after a cwd reset.
- An owner that cannot be read (ssh timeout) refuses rather than counting as absent.
- A build records what the lane holds as it left it (`~/rops/.lane-src/<name>.built`, written
  after the sync and setup). The next rebuild refuses (rc 3), before anything is pushed or reset,
  over a path changed there since that it would destroy, and names it (`fetch --lane`,
  `ROPS_LANE_EDITS`). In scope: every tracked path off HEAD (`reset --hard` reaches all of them),
  and untracked, unignored paths outside the excludes and kept names. Ignored files and `plans/`
  are the rebuild's to remove; a kept name (`ROPS_LANE_KEEP`) keeps an output. `sync` onto a
  lane — `~/rops/<name>`, the same path relative to the home, absolute, through a symlink (its
  last component's too) or a `..`, placed by the host; `$HOME` is refused before anything is
  made, rsync takes it literally — waits out a run holding the lane (no `ROPS_LOCK_ENV` seat:
  the wait is for the lane's own runs; a rebuild's wait is the same), runs the
  same check over what it overwrites (without `--delete`, a lane-only file stays and stays the
  lane's; the lane's HEAD never moves, so a commit made there keeps its history and the next
  rebuild names it, though its files are overwritten like any other), takes
  `--discard-lane-edits`, and brings the record forward: a path the lane now holds with this
  tree's bytes is rops'. The record keeps the HEAD it was made at; one that cannot be written
  stays as it was, and none stays none. A lane whose HEAD moved since (a commit there, a reset)
  is still read against the record; a rebuild also names a commit made there. The host places
  the path physically (`cd -P`, as rsync lands): a symlink to a lane, the lane's own dir moved
  behind `~/rops/<name>`, a `..` through a symlink. A host that cannot say where the path lands
  refuses, with nothing made there. With no record (a lane built before it, a build cut short) the lane is read against
  this tree: a path it holds bytes for that this tree leaves at HEAD.
  `run --lane N --stale-ok` runs on the lane as it is and rebuilds nothing; `--sync` with
  `--stale-ok` is refused (rc 2).
- A name is one shell-safe segment (letters of any script, digits, `.`, `_`, `+`, `@`, `-`; not
  starting with `.` or `-`). The bare repo's name and an existing non-lane dir under `~/rops/` are
  refused with rc 2 before anything is pushed: a build moves such a dir aside and deletes it.
- The rebuild a `--lane`/`--sync` call runs first does not take the call's `--lock`/`ROPS_LOCK`
  names or its `cpu` seats: it holds the lane's own locks, waiting up to `ROPS_LOCK_WAIT`. When it fails, the
  command is NOT run, and the envelope's `warnings` say so (with the `--rebind` retry when that
  is the way out).
- A `--at` worktree's sync is the same: lane locks only, the same wait. When the command times
  out, the process group it recorded is killed before its worktree is removed, so a run still
  waiting on a lock is stopped too; one that cannot be stopped is named (`hs-rops kill <pgid>`).
