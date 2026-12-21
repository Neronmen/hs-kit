# Measurement recipes

## Before you believe any number

1. `hs-rops doctor --measure` — transport green, no orphans, load under the ceiling.
2. Make sure `ROPS_BENCH_PREP` actually returns the ground to a known state. `bench` refuses to
   run without it, because a leaked connection or a warm cache from run 1 lands inside run 2's
   number.
3. Establish the **noise floor** before comparing anything. A difference smaller than the floor
   is not a result.
4. Run the control **back-to-back with the variant**, never against a number from an hour ago.
   The machine is shared, so a baseline from an hour ago measures a different machine state.

## Comparing two configurations

```bash
hs-rops bench --label baseline -- python -m pytest -q -p no:cacheprovider
hs-rops bench --label variant  -- python -m pytest -q -p no:cacheprovider -n 16 --dist load
```

`bench` resets the ground before each repetition, runs at least twice, and flags a spread over
10% as noise. **A flagged spread invalidates the comparison** — it does not merely weaken it.

`--hosts` is refused here on purpose: two boxes have two noise floors, so a spread across them
means nothing. Bench each host separately.

## Before calling an A/B difference a mechanism

Measure the **base rate under a control condition**, ≥10 repetitions:

```bash
hs-rops run --label flake -- 'P=0; F=0; for i in $(seq 1 12); do \
  if python -m pytest -q "$T" >/tmp/f-$i.log 2>&1; then P=$((P+1)); else F=$((F+1)); fi; done; \
  echo "pass=$P fail=$F"'
```

With a coin-flip test, a single A/B pair invents an effect one time in four; twelve serial repetitions cheaply kill a false mechanism.

## Reading a failure

The tail is a preview, not the evidence. The full log stays remote; rops prints its path and line
count. Go get it:

```bash
hs-rops fetch --to /tmp/full.log -- /tmp/rops/<stamp>-test.log
sed -n '/=\{5,\} FAILURES/,/short test summary/p' /tmp/full.log | head -60
```

To read it where it lies, `hs-rops fetch <log> --grep 'FAILED|passed'` prints the matching lines with their numbers. It does no tree check, so it still works after another local commit has moved HEAD. Never reach for `run --stale-ok` to read a file: that flag means measuring the old tree.

A file the command regenerates on a lane (`--write`, a snapshot, a tape) is a lane edit, and the next rebuild refuses over it. `run --fetch PATH` (repeatable) pulls it back to the same path here once the command ends rc 0.
A red run fetches nothing and prints the `fetch … --yes` commands instead (rc 75: nothing ran, none printed), and a fetch that fails makes the run red. `--fetch` refuses `--hosts` and `--at`.
The refusal itself prints one runnable `fetch` per path, with the host, lane and `--` before the path. A path edited here too gets no `--yes`: it lands beside yours as `<path>.lane`, to compare. A file only the lane needs belongs outside the synced tree (`$TMPDIR/...`), fetched by absolute path.

Never pipe the run itself through `tail` — behavior 4, hit five times.

The rc is the last statement's: `pytest … | tail -60; echo "rc=${PIPESTATUS[0]}"` exits 0 with pytest red. So rops reads the full log too: rc 0 under a log whose LAST pytest summary line names `failed` or `error` is reported as 1, with a `!! ` line.
A last summary that ran no test (`no tests ran`, all deselected or skipped) is red too.
A command that only prints files back (`cat`, `grep`, `tail`) is not read, counted through `$(...)`, backticks and `bash -c '...'`. One reaching an interpreter (`cat log | python3 x.py`) is read: python3 can run anything. For such a run, or one red on purpose (`|| true`), set `ROPS_SUMMARY_CHECK=off`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | The remote command's own rc, passed through (behavior 3) |
| 2 | Broken/usage — bad input or config: a bad `--repeat`, a missing key or host, an unreachable transport or missing `ROPS_BENCH_PREP`, or an unreadable rc line (`RC_UNREADABLE`) |
| 3 | Deliberate refusal — rops COULD proceed but declines on purpose: a busy or low-disk host, a stale tree, a busy tmux pane, or `--hosts` on `bench` |
| 124 | Started and overran `--timeout` |
| 125 | **Never started** — something in the tmux pane read the keys first: a partial line, or a question its shell asked at start (behavior 8; the pane capture shows which). Not a timeout. |
| 126 | Started, then its process group vanished with no rc line ever written |

## Shell traps inside the remote command

rops hands your string to the remote shell unchanged. Three traps bite hard, and all three fail
by producing an empty result that reads exactly like a clean one:

- **zsh does not word-split a bare variable.** `F="a.py b.py"; pytest $F` passes ONE argument
  `"a.py b.py"` → `no tests ran in 0.00s`, which looks like "nothing to run" rather than "you
  asked wrong". Write `${=F}`, use an array, or inline the paths.
- **A `grep` that matches nothing exits 1** and prints nothing. Under `pipefail` that turns the
  whole command red even when the real work succeeded — and read the other way, an empty grep
  result reads as "clean".
- **`time prog a; b > out 2> timing` measures `prog a` but redirects `b`.** A trailing redirect
  binds to the LAST clause, so `/usr/bin/time`'s output goes to the shell's own stderr and the
  timing file stays empty — measured:

  ```
  $ bash -c "/usr/bin/time -f 'WALL=%e' sleep 0.2; echo done > L.out 2>L.time"
  WALL=0.20        # straight to the terminal
  $ cat L.time     # empty
  ```

  Read the failure the other way to see why it is nasty: if the redirect HAD bound to the first
  clause, the timing file would hold the number and there would be no bug at all. `bench` wraps
  your command in `sh -c` for exactly this; if you build such a command by hand, do the same.

  The number is misfiled, not destroyed. rops's own wrapper captures the whole line, so a run
  that printed `wall=TIMEOUT` still has its figure: `grep -o 'WALL=[0-9.]*' <the .log>`.

All three have one antidote: **a positive control in the same command**. Print the collected test
count, or grep for a string you know is there. `[]` and `0` only mean something next to a
denominator.

## Measuring your own measurement

Two mistakes made while building this tool, both worth knowing:

- `hs-rops run ... | tail -8; echo $?` reports **tail's** exit code, not hs-rops's. That is behavior 3
  wearing a different hat, and it happened twice in one session. Redirect to a file and check
  `$?` on the bare command.
- `pkill -f "sleep 300"` matches the ssh command line carrying it, so it kills its own session
  (exit 255). Match with `pgrep -x`/`pkill -x`, or anchor on `args`.

## Benchmarking keys

| Key | Default | Notes |
|---|---|---|
| `ROPS_BENCH_REPEAT` | `2` | The floor, not a target — a 50%-flaky test needs ≥10 repetitions to show its base rate. |
| `ROPS_BENCH_PREP` | — | **Required** (or pass `--no-prep`). A shell command run ON THE REMOTE before EACH repetition, to return the ground to a known state: `docker compose -p x restart db`, `redis-cli flushall`, `rm -rf .cache`. A failing prep aborts the bench rather than measuring an unknown state. See below. |
| `ROPS_MAX_LOAD` | `0.2 x cores` | `bench` refuses, and `doctor --measure` reports a failure, above this 1-minute load average. The default is SCALED by the remote's `nproc`. |
| | | A load average is a run-queue length, so it only means something against the cores that can drain it: an absolute 4.0 is 20% utilisation on a 20-core box and 200% on a 2-core one. A 20-core host resolves to 4.00, unchanged; absent `nproc`, it falls back to an absolute 4. |
| | | A value you SET is used as typed, never scaled — scaling a number an operator wrote would make it mean something other than what they wrote. Raise it only if the host genuinely idles higher, never to get past a red gate on a busy machine, which is the exact failure the number exists to stop. |
| `ROPS_COOLDOWN_TIMEOUT` | `300` | How long a hot host is given to COOL before the gate calls it busy. `bench --repeat N` measures run 2 right after run 1's workers exit, so the 1-minute average still carries the run that ENDED — measured 12.94 → 5.46 over five minutes with nothing of ours alive. Raising it does not widen what passes, only how long rops waits. |
| `ROPS_MIN_FREE_KB` | *(unset)* | Refuse to measure when `ROPS_SCRATCH_PATH` has less than this free. OFF unless declared — see **A full scratch filesystem** below. |
| `ROPS_SCRATCH_PATH` | `/tmp` for `ROPS_MIN_FREE_KB` (plus the remote's own `$TMPDIR`); `/dev/shm` for `run`'s own note | Which filesystem `ROPS_MIN_FREE_KB` measures, and which `run` reports on after a command — two call sites, two different defaults. Set it to whatever your command actually writes to. |
| `ROPS_SCRATCH_WARN_PCT` | `85` | Above this, `run` prints a one-line warning AFTER the command — it never deletes and never changes the rc. |
| | | `bench` clears the ground between repetitions via `ROPS_BENCH_PREP`; `run` does not, and `run` is what drives a suite by hand. Measured: three full-suite `run` passes left 19 GB in `/dev/shm`, and the NEXT run died with `Errno 122 Disk quota exceeded` — surfacing as `git init` exit 128, a red test rather than a disk message. |
| `ROPS_LOGIN_SHELL` | `zsh` | What an orphaned shell looks like in `ps`. A shell with PPID 1 in state `R` is never legitimate. |

### A full scratch filesystem returns a number, not an error

`ROPS_MIN_FREE_KB` is off unless you declare it: rops cannot know what your workload writes,
and a guessed floor turns away healthy hosts. Declare it when a repeated `bench` writes real
volume, because running out of room does not announce itself.

Measured (2026-09-01, 20-core host, 32 GiB `/dev/shm`):

- one run of the suite under test wrote **6.4-6.7 GiB** of temp trees;
- pytest keeps the **last three** run directories (`_retention_count=3`), so without a prep
  step that clears them ~20 GiB stays resident;
- the run that tipped it over did **not** say "out of space". One repetition returned a
  plausible number 6s off its siblings; the next died with `INTERNALERROR` on a worker whose
  test passes in isolation.

A wrong number that does not look wrong is the failure this gate exists to stop, which is why
the check lives beside the load check rather than in the workload's own prep step.

**Size the floor for ONE run, not for the leftovers.** Set it to what a single run needs plus
headroom, and clear the previous run's trees in `ROPS_BENCH_PREP`. A floor set to
one-run x retention was measured refusing a host with 20.8 GiB free whose prep had just
cleaned it — a 223 MiB shortfall that could never have mattered, and it cost the final
repetition of a benchmark. A floor exists to stop a run that will not fit; sizing it for
files the caller already deletes makes it a second failure mode.

### `ROPS_BENCH_PREP` runs over there

It is a shell string executed on the REMOTE, so `rops` itself is not available inside it. Name the
underlying command:

```
ROPS_BENCH_PREP=rops db reset        # rc=127, command not found — measured
ROPS_BENCH_PREP=docker compose -p docintake-test -f docker-compose.test.yml up -d --force-recreate postgres-test
```

The gate correctly refuses to measure through a failing prep, so the mistake surfaces immediately
rather than as a quietly wrong number.
