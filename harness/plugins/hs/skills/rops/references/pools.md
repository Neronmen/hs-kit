# The machine's pools

Every run queues for what it uses, on the far side, for the command's whole life: its remote
dir, its seats in the `cpu` pool, then each `ROPS_LOCK` name and the `ROPS_LOCK_ENV` values (one
seat each). Cores before names, in every run: a run waiting for cores holds no name that a
`rops_lock` step of a run holding cores could wait on. A run takes a ticket; it is admitted when its seats fit, decided under one short
mutex over the whole ledger, so two runs reading the same free count cannot both take it.
Tickets go in order: a later, smaller run goes first only while no earlier one fits, and never
past a head of the line that has waited 600s. A waiting run prints its ticket, its place, and
why (`needs 8, 3 of 14 seat(s) free (held by test(a1b2c3, n=11, pid=4242))`).

- `hs-rops lock status [--json]`: every pool, who holds, who waits and why, who skipped and why;
  each row names its run's process group (`pgid=`), and a holder the `hs-rops kill <pgid>` that
  frees its seats.
- A client told to stop (SIGTERM, SIGHUP, Ctrl-C — a supervisor stopping a background run)
  takes its far run down with it, from a reaper in a session of its own that the SIGKILL
  following the stop cannot reach; the reaper's lines land in the run's log (a fan-out
  `--hosts` reaps every host's run). A signal the client was started ignoring stays ignored:
  `nohup hs-rops run …` survives a closed terminal. A run that overruns `--timeout` goes on
  detached (`fetch --wait`). A connection that drops mid-run (ssh rc 255) does not end the far
  run: the client says so on stderr and watches its log for the rest of `--timeout`, then
  returns the rc the run wrote, or 124 naming `fetch --wait` when the host stays out of reach.
- A run whose rc has landed leaves nobody in its group: what is still there after 5 s (xdist
  workers of an OOM-killed controller, a forkserver) gets TERM, then KILL, and the tail says
  `N still in pgid … taken down`. `fetch --wait` on a log that had already finished signals
  nothing — that group number may belong to someone else by now.
- `hs-rops lock cancel ID`: the waiting run ends rc 75, nothing run. A holding ticket is refused:
  its seats are its run's, freed when the run ends (`hs-rops kill`).
- `hs-rops lock resize ID N`: fewer seats keep the ticket's place; more go to the back.
- `--skip-queue "why"` (on `run` and every alias): start now, outside the `cpu` queue, with the
  reason on record in `status` — a narrow run (a few test files) that will not load the machine.
  It skips the `cpu` queue only: the dir, `--lock` and env locks still hold.
- `--lock-wait S` (on `run`, every alias, `lane`, `sync`, `bench`, `ci run`): how long the run
  waits for all of its seats before it gives up, rc 75 and nothing run. ONE deadline for every
  pool it queues on (dir, `--lock`, env locks, cpu), read once by the far side's `python3`: two
  busy pools do not wait twice. Default `ROPS_LOCK_WAIT`, else 1800s, or a typed longer `--timeout`;
  with neither named, never past the call's `--timeout` (typed or default) less its margin. At
  most 604800 (7 days), past it refused by name.
- The margin is `min(60, max(5, timeout // 4))`: `--timeout 60` waits 45s, `--timeout 300` 240s,
  `--timeout 1860` 1800s. It is the time a give-up needs to reach the caller as rc 75 before ssh
  cuts the call at `--timeout` (a wait equal to the timeout read 124, never 75). A lane rebuilt
  for the run waits for its dir as long. A run admitted inside the margin has less time than
  that to run: it reads 124, detached, and DID run (`fetch --wait`). A named wait reaching that close to `--timeout` (typed or default) is said once on stderr: a
  busy queue then reads 124, detached. A named wait ending well before a typed one is said too. The give-up line names this flag and the verbs that take it.
- `rops_lock NAME -- STEP...`, written inside the command: STEP holds the lock NAME (the pool
  `--lock NAME` queues on) while it runs and frees it when it ends, so `uv sync && rops_lock
  full-suite -- pytest … && mypy` holds the name for the pytest only. STEP is a command (a
  program, or `bash -o pipefail -c '…'` for a pipeline; plain `sh -c` reads a red `a | b` as
  green), as for `timeout`; it becomes the seat's owner, so the command's shell functions do
  not reach it. `rops_lock` is a function of the run's shell: `sh -c`, `env` or `timeout` in
  front of it cannot call it, nor can `bench`. Each step waits up to the run's wait
  (`--lock-wait`), counted from when it starts; its row in `status` is labelled `<label>:step`
  and its queue lines go to stderr. A name the run holds (`--lock`, `ROPS_LOCK`), or a step
  around it holds, lets STEP straight through: the run never waits on itself. Past the wait the
  step does not run and reads rc 75, said by name: an `&&` chain stops there, after what ran
  before it, and `run --fetch` fetches nothing.
- Before it queues, every run reads how full the far temp dir is (`${TMPDIR:-/tmp}`, where the
  ledger and most of a command's temp files land): inodes or bytes, the fuller. Past 90% it says
  so and runs; past 98% it is refused, rc 75 and nothing run, naming the entries holding the
  most (`du`). A tmpfs runs out of inodes while `df -h` reads 30%: a pytest run keeps three
  basetemps of ~290k inodes each, so keep one run's to itself (`--basetemp`, `ROPS_RUN_TMPDIR=on`).
  A queue write that still finds no room is one line, rc 75 and nothing run, never a traceback;
  a red run whose log says `No space left on device` is told to read `df -i` too.
- No flag takes an abbreviation (`--loc` is refused, not read as `--lock`); on an alias the
  command's own flags go after `--`.

The queue is `rops/ropslib/pool_agent.py`, sent with every command and run by the far side's
`python3` (stdlib only). A host without it refuses every
run (rc 2) rather than running it unqueued.

A run's seats are `--cores N|all`; else, for an alias, its command's width; for a plain `run`,
`ROPS_CORES`, else its command's width; a `ci run` job, its width. The width is the widest
of its simple commands. A pytest's is its `-n`/`--numprocesses` (`0` is one seat), `all` when it is
`auto` or none is given — another program's `-n` is no width — so a suite sent with no flag
never lands beside another unqueued. A vitest/jest's is its `--maxWorkers N`/`-w N` (`1` for
`--runInBand`, `-i`, `--no-file-parallelism`), else one seat per test file it names
(`*.test.ts`, `*.spec.tsx`), else `all`. A script or build (`bash`, `*.sh`, `make`, `npm`,
`cargo`, `docker`, …) takes `all`, but `make -jN` N. Any other program (`git log`,
`python3 tool.py`, `node x.js`) takes one seat. One naming no width that has to queue says, once
while it waits, how to size it: `--cores 1`, `--maxWorkers N`, or `--skip-queue "why"`. A `bench` timed run holds the whole pool whatever
its command names; a lane rebuild holds none. `ROPS_CPU_CAP` (default 70% of
`nproc`) is the pool's size — set it where `nproc` is not what runs may use. With
`ROPS_CPU_BRAKE=on` (default) free seats are also capped by what the 1-minute load leaves: runs
outside the pool use cores too. The brake delays a run, never denies it: past the 600s
backfill window only the pool's seats decide, or load nobody queues for would starve it.

Keys: `ROPS_CORES`, `ROPS_CPU_CAP`, `ROPS_CPU_BRAKE`, `ROPS_LOCK`, `ROPS_LOCK_ENV`, `ROPS_LOCK_WAIT` (`references/config.md` § Execution).
