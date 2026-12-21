# A lane's dependency steps and env

Step 5 of a `lane` build is the Python sync (`ROPS_LANE_SYNC_CMD`, `references/config.md`).
A `sync` or `run --sync` onto a plain dir (not a lane) that has no `.venv` runs the same
command there, without the run's own locks and seats; a lane's venv stays `lane`'s to build.
Step 5b, the node deps, follows it; step 6 (`ROPS_LANE_SETUP`) runs after both. `run --at`
runs 5 and 5b in its throwaway worktree too, from that commit's own lockfiles, leaving out
the ones a lane push leaves out. A dir `ROPS_LANE_NODE` names that the commit does not hold
yet is skipped with a note (a bisect walks through those commits).

## Node deps (`ROPS_LANE_NODE`)

A `lane` build installs each dir of the repo that holds a lockfile (tracked, or untracked and
not ignored) at any depth and that the lane push carries. A pnpm workspace with its lock under `packages/app/web` is one step,
run in that dir. The command comes from one table (`ropslib/nodedeps.py` `LOCKS`), first
match per dir:

| lockfile | command |
|---|---|
| `pnpm-lock.yaml` | `pnpm install --frozen-lockfile --prefer-offline` |
| `yarn.lock` holding `__metadata:` (berry) | `yarn install --immutable` |
| `yarn.lock` | `yarn install --frozen-lockfile` |
| `bun.lockb`, `bun.lock` | `bun install --frozen-lockfile` |
| `package-lock.json`, `npm-shrinkwrap.json` | `npm ci` |

Each step runs with `CI=1` and `ROPS_PATH_PREPEND` on `PATH`. It is skipped when the lock's
sha256 and the command match the lane's last rc-0 install there
(`~/rops/.lane-src/<lane>.deps`) and that install's marker (`node_modules/.modules.yaml` for
pnpm, `.package-lock.json` for npm, `.yarn/install-state.gz` for yarn berry) is still there.
A changed lock or a removed `node_modules` installs again. A dir's record is cleared before
its install runs: an install that fails midway still changes `node_modules` (pnpm links what
it got to and keeps its marker), so the next build installs that dir again whatever its lock
says, and also when this build could not read the record (a timed-out read reads as none).
A record that cannot be written stops the build (exit 2) before the install.

A `node_modules` that is a symlink on the lane is never installed over. What an install writes
beside its lock (`LOCKS` `writes`: yarn berry's `.yarn/install-state.gz`, `.yarn/unplugged/`,
`.pnp.*`) is a plain exclude at any depth: the lane's own, never carried from the dev box,
and never removed by `--delete`, even where the dev box holds no `.yarn/` at all. A
zero-install repo that commits one carries that path, as it carries any tracked file, and
only that path: another dir's install state stays the lane's. The cost of a plain exclude: a
workspace dir deleted on the dev box stays on the lane holding its install state
(`old/.pnp.cjs`, `old/.yarn/`), harmless unless something runs in `old/`.

`doctor`'s script aliases run through the lock the lane installs from: `pnpm test`,
`yarn test`, `bun run test`, `npm run test` (a bare `bun test` is bun's own test runner).

The tools are checked first. A tool missing from the host skips a dir `auto` found, with a
`note:` line, and the build goes on (a repo with a `bun.lock` keeps building on a host without
bun). For a dir `ROPS_LANE_NODE` names it refuses with exit 3, naming the dir and the tool,
before anything installs. A failed install fails the build as `step 5b, node deps in <dir>`,
quoting the cause lines of its log.

`ROPS_LANE_NODE` lists `dir` or `dir=command`, comma-separated; `\,` is a comma inside a
command (`web=pnpm install --filter a\,b`). It refuses before anything is pushed when a dir
holds no known lockfile, when the lane push leaves its lockfile out (an exclude or a
`ROPS_LANE_KEEP` names it), when a dir is named twice, or when the list names no dir at all
(`off` is how to name none).

## A lane's env

A layer (a `.rops.env`, the environment) that names `ROPS_LANE` beside `ROPS_ENV` declares
that env for that lane. A run in any other lane refuses with exit 3 rather than export it:
`--lane`, a linked worktree reading the main checkout's file, `lane --name` for another lane.
A layer naming no lane declares its env for every lane.

`{lane}` in a value becomes the run's lane; `{lane_id}` becomes the lane with every character
outside `[A-Za-z0-9_]` made `_` (`…/vsf_{lane_id}`). Such a value follows each run. `doctor`
prints the lane an env belongs to and fails a mismatch.

Such a per-lane value names a resource each lane needs its own of. `ROPS_ENV_CHECK` runs in
the run's dir with `ROPS_ENV` exported, before every `run`, `ROPS_CMD_*` alias, `--at` and
`--hosts` command, outside the command's queue (a probe: it takes no seat); a refusal names
the check, its rc, its last lines, the env names and the lane, and never a value: each
`ROPS_ENV` value as written and as the far shell exported it, every `secret_patterns` shape,
any `scheme://<credential>@`, and a `NAME=value` whose NAME reads as a secret (`PASSWORD`,
`TOKEN`, `KEY`, ... -- a DSN's `password=`, a query string's `&token=`) or whose value is a
declared one are masked, in the command and in what the check printed, the same in `doctor`
(its `env check` line and its config block); `-o BatchMode=yes` stays readable. A check that
did not answer is no refusal: the far side prints the check's own rc after it, and with no
such line back, cut at 120s it exits 124 ("did not finish", it must be a quick probe), and
ssh failing exits 2 ("ssh failed"); neither suggests a setup. A check that answered 124 or
255 itself is a refusal like any other rc. Its fix names `lane --name <lane>` only when
`~/rops/<lane>` is a lane checkout or absent: a dir there with no `.git` is one `lane` refuses
to build over, so the fix says so -- look at it and move it aside, or `--lane <another>`. When neither `ROPS_LANE_SETUP`
(creates it) nor `ROPS_ENV_CHECK` (fails while it is missing) is declared, `lane` and
`doctor` warn, naming the env and both keys: without either, a lane whose database was never
created shows that only as the suite's own skips and timeouts. A warning, not a refusal;
`run` does not repeat it.
