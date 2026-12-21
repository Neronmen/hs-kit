"""`ROPS_ENV_CHECK`: what a run's `ROPS_ENV` names is there before the command runs.

Measured: `ROPS_ENV` exported `…/vsf_{lane_id}` for a lane whose database did not exist;
the suite ran, 189 skips and ~29 `PoolTimeout` failures came back, and no line named the
database. rops cannot know what "exists" means for an arbitrary value, so the repo says it:
a command run on the far side, in the run's dir, with `ROPS_ENV` exported through the same
`prelude` the run uses. Nonzero refuses the run (exit 3) and names the check, its rc, its
last lines, the env NAMES and the lane — never a value, which may hold a credential. A
check that did not answer -- cut at `TIMEOUT_S` (124) or ssh failing (255), told apart by
the rc line the far side prints after the check ends -- says that, at its own rung (124,
2): it is no finding about the env, and its fix is not a setup. A check that answered, with
any rc (its own `timeout` exiting 124 included), is its verdict.

Run OUTSIDE the lock prelude, before the command's own queue: the check must be a cheap,
read-only probe, and inside the queue it would wait out another lane's whole suite for a
seat (the cpu pool, an env lock) only to learn the database is missing. The price is a
window between the check and the run; the check is a diagnosis that names a cause, not a
guarantee the resource stays.
"""
from __future__ import annotations

import re
import secrets

import secret_patterns
from hs_family import HsFamilyError, RefusedError, UsageError
from rops.ropslib.config import LANE_TOKENS
from rops.ropslib.prog import PROG
from rops.ropslib.transport import prelude, sq

KEY = "ROPS_ENV_CHECK"
#: Seconds the check may take. A probe, not a step: past this it reads rc 124.
TIMEOUT_S = 120
#: What `transport.Host.run` answers when its timeout cut the call, and what ssh exits with
#: when it never reached the far shell: neither says anything about what ROPS_ENV names.
RC_CUT, RC_SSH = 124, 255
#: Lines of the check's output a refusal quotes.
TAIL_LINES = 10
#: A value shorter than this is not masked: `A=1` masking every `1` hides the output.
_MIN_MASKED = 4
#: `scheme://<anything>@`: a credential where the user goes, with or without a password
#: (`redis://:pw@`, a token as the user). `secret_patterns` holds the shapes it names;
#: these two have no name there and still carry a secret.
_URL_CREDS = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@")
#: `NAME=value` in a command or the check's output (`PGPASSWORD=x psql`, a DSN's
#: `password=x`, a query string's `&token=x`, `--password=x`). In a command, every
#: LEADING one -- an env prefix, `export X=`, `env X=` -- is masked whatever its name: it
#: is the env the command is handed, and a name no list foresees (`REDIS_PW`) is still a
#: credential. Anywhere else (an argument, the check's output) it is masked when NAME
#: reads as a secret (`_SECRET_NAME`) or, in a command, when the value is a declared
#: `ROPS_ENV` one; `-o BatchMode=yes` stays readable. Here, not in `secret_patterns`: that
#: table is the ship gate's, which demands a value floor (a bare `password=x` in source is
#: no finding there) and is copied family for family into the handoff redactor.
_ASSIGNED = re.compile(
    r"""(?<![^\s;&|(?`-])([A-Za-z_][A-Za-z0-9_]*)=((?:'[^']*'|"[^"]*"|[^\s;&|'"])*)""")
#: `PW` as a word of the name or its end (`REDIS_PW`, `pw`, `rootpw`, `DBPW`): a bare
#: substring masked `upward`
_SECRET_NAME = re.compile(r"PASS|PWD|(?:^|[_-])PW(?:[_-]|$)|PW$|TOKEN|SECRET|KEY|AUTH|CRED", re.I)
#: words that may stand before a leading assignment in the same simple command: the
#: builtins that assign (`export X=`), `env` (`env -i X=`), and the reserved words a
#: command may follow; an option (`-i`, `-x`) of any of them too
_BEFORE_ASSIGN = frozenset({"export", "env", "readonly", "declare", "typeset", "local",
                            "sudo", "doas", "{", "!", "if", "then", "else", "elif", "do",
                            "while", "until", "time"})
#: options of `env`/`sudo` that take the next word as their argument (`env -u HOME`,
#: `sudo -u pg`): that word stands before an assignment too
_OPT_TAKES_ARG = frozenset({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "-R",
                            "-S", "--unset", "--chdir", "--user", "--group", "--split-string"})
#: The line the check's wrapper prints after the check's group has ended: the check's rc
#: and a token fresh per call, so no line the check prints itself passes for it. The LAST
#: one with this call's token is read: whatever the check prints inside its group -- even a
#: line with the token, read off its own argv -- comes before the wrapper's. Present,
#: the check answered (any rc is its verdict, 124 and 255 too); absent, nothing is known
#: (`_unanswered`).
CHECK_RC = "__ROPS_CHECK_RC="


def _names(cfg) -> "list[str]":
    return [e.split("=", 1)[0].strip() for e in cfg.csv("ROPS_ENV")]


def _exported(cfg, host) -> "list[tuple[str, str]]":
    """Each `ROPS_ENV` value as the far shell exports it -- quotes removed, `$X` expanded
    -- asked of the shell itself, never re-implemented here: a value written quoted
    (`API_TOKEN="tok"`) reached the command as `tok`, and a mask matching the written
    form missed it."""
    names = _names(cfg)
    if not names or host is None:
        return []
    shell = cfg.get("ROPS_SHELL") or "bash"
    show = "; ".join(f'printf "%s\\0" "${{{n}}}"' for n in names)
    r = host.run(f"{shell} -c {sq(f'{prelude(cfg)} && {{ {show}; }}')}", timeout=TIMEOUT_S)
    values = (r.stdout or "").split("\0")
    # one NUL per name, or the answer is not the one asked for: nothing taken from it
    return list(zip(names, values)) if r.returncode == 0 and len(values) == len(names) + 1 else []


def mask(cfg, text: str, exported: "list[tuple[str, str]] | None" = None) -> str:
    """`text` with each `ROPS_ENV` value made `<NAME>` -- as written and, given
    `exported`, as the far shell exported it -- longest first; then every shape
    `secret_patterns` names, and any `scheme://<credential>@` made `scheme://***@`."""
    try:
        declared = cfg.csv("ROPS_ENV")
    except HsFamilyError:  # an env this run may not export: none of it is in the text either
        declared = []
    pairs = [(n.strip(), v) for n, v in (e.split("=", 1) for e in declared if "=" in e)]
    pairs += list(exported or ())
    for name, value in sorted(pairs, key=lambda p: -len(p[1])):
        if len(value) >= _MIN_MASKED:
            text = text.replace(value, f"<{name}>")
    return mask_url_credentials(_mask_assignments(text, set()))


def _declared_values(cfg) -> "set[str]":
    try:
        declared = cfg.csv("ROPS_ENV")
    except HsFamilyError:
        return set()
    return {v for v in (e.split("=", 1)[1] for e in declared if "=" in e)
            if len(v) >= _MIN_MASKED}


def _mask_assignments(text: str, declared: "set[str]", *, leading: bool = False) -> str:
    """Each `NAME=value` in `text` made `NAME=***` when NAME reads as a secret or the
    value (its quotes off) is one of `declared`; with `leading`, also every assignment a
    simple command opens with (`_is_leading`), whatever its name."""
    quoted, seps = _quoting(text) if leading else ([], [])

    def one(m: "re.Match[str]") -> str:
        value = m.group(2)
        bare = value[1:-1] if value[:1] in "'\"" and value[-1:] == value[:1] else value
        if bare and (_SECRET_NAME.search(m.group(1)) or bare in declared
                     or leading and text[m.start() - 1:m.start()] != "-"
                     and _is_leading(text, m.start(), quoted, seps)):
            return f"{m.group(1)}=***"
        return m.group(0)
    return _ASSIGNED.sub(one, text)


def _quoting(text: str) -> "tuple[list[bool], list[int]]":
    """Per character of `text`, whether it sits inside quotes; and the positions of the
    shell separators (`;`, `&`, `|`, `(`, a backtick, a newline) outside them."""
    quoted, seps, q, esc = [], [], "", False
    for i, c in enumerate(text):
        quoted.append(bool(q))
        if esc:
            esc = False
        elif c == "\\" and q != "'":
            esc = True
        elif q:
            if c == q:
                q = ""
        elif c in "'\"":
            q = c
        elif c in ";&|(`\n":
            seps.append(i)
    return quoted, seps


def _is_leading(text: str, at: int, quoted: "list[bool]", seps: "list[int]") -> bool:
    """The assignment at `at` opens its simple command: outside quotes, and before it, back
    to the last separator, only other assignments, `export`/`env`/... and their options."""
    if quoted[at]:
        return False
    start = max((i for i in seps if i < at), default=-1) + 1
    words = _ASSIGNED.sub(" ", text[start:at]).split()
    arg = False
    for w in words:
        if not (arg or w in _BEFORE_ASSIGN or w.startswith("-")):
            return False
        arg = w in _OPT_TAKES_ARG
    return True


def mask_url_credentials(text: str) -> str:
    """`text` with the shared secret shapes redacted (`secret_patterns.redact`, the one
    table) and `scheme://<credential>@` made `scheme://***@`."""
    return secret_patterns.redact(_URL_CREDS.sub(r"\1***@", text))


def mask_command(cfg, command: str) -> str:
    """A declared command (`ROPS_ENV_CHECK`, `ROPS_LANE_SETUP`) as every door prints it:
    every leading `NAME=value` (`REDIS_PW=x cmd`, `export X=`, `env -i X=`) made
    `NAME=***`, and one in an argument when NAME reads as a secret (`--password=`) or the
    value is a declared `ROPS_ENV` one; then `mask`. An argument's plain option (`-o
    BatchMode=yes`) is left as written."""
    return mask(cfg, _mask_assignments(command, _declared_values(cfg), leading=True))


def run_check(cfg, host) -> "tuple[int, str] | None":
    """`(rc, output)` of `ROPS_ENV_CHECK` on `host`, stdout and stderr in one stream;
    None when none is declared (the host is asked nothing)."""
    got = _run(cfg, host)
    return None if got is None else got[:2]


def _run(cfg, host) -> "tuple[int, str, bool] | None":
    """`(rc, output, answered)`: `answered` when this call's rc line came back, so `rc` is
    the check's own; else `rc` is the call's (124 cut, 255 ssh, or anything else)."""
    cmd = cfg.get(KEY)
    if not cmd.strip():
        return None
    shell = cfg.get("ROPS_SHELL") or "bash"
    token = secrets.token_hex(8)
    # Grouped on lines of its own, as `exec.shell_command` does: a `&`/`||`/`#` in the
    # check ends inside the group instead of reaching the cd/export chain. In a subshell,
    # so an `exit` in the check still reaches the rc line printed after the group ends.
    body = (f"exec 2>&1; {prelude(cfg)} || exit $?; (\n{cmd}\n)\n__rops_rc=$?; "
            f"printf '\\n{CHECK_RC}%s {token}\\n' \"$__rops_rc\"")
    r = host.run(f"{shell} -c {sq(body)}", timeout=TIMEOUT_S, errors="replace")
    out = r.stdout or ""
    found = list(re.finditer(r"(?:^|\n)" + re.escape(CHECK_RC) + r"([0-9]+) " + re.escape(token)
                             + r"(?=\n|\Z)\n?", out))
    if not found:  # no rc line: the transport's rc, which says nothing of the check's
        return r.returncode, out + (r.stderr or ""), False
    m = found[-1]
    return int(m.group(1)), out[:m.start()] + out[m.end():] + (r.stderr or ""), True


def problem(cfg, host) -> "str | None":
    """Why this run may not start, or None: `ROPS_ENV_CHECK` declared and nonzero. A check
    whose rc line did not come back raises instead (`_unanswered`), whatever the call's
    own rc -- cut (124), ssh (255), or anything else, 0 included: it says nothing about
    what ROPS_ENV names, and neither a pass nor a fix for an env may be read from it. A
    check that answered 124 or 255 itself is its verdict."""
    got = _run(cfg, host)
    if got is None:
        return None
    rc, output, answered = got
    if not answered:
        raise _unanswered(cfg, host, rc, output)
    if rc == 0:
        return None
    lane = cfg.get("ROPS_LANE")
    exported = _exported(cfg, host)
    tail = [ln for ln in mask(cfg, output, exported).splitlines() if ln.strip()][-TAIL_LINES:]
    rebuild = f"`{PROG} lane --name {lane}`" if lane else f"`{PROG} lane`"
    setup = cfg.get("ROPS_LANE_SETUP").strip()
    fix = (f"run {rebuild}, whose ROPS_LANE_SETUP (`{mask_command(cfg, setup)}`) should create it"
           if setup else
           f"declare ROPS_LANE_SETUP (an idempotent command creating it), then {rebuild}")
    if lane and _no_checkout(host, lane):
        fix = (f"~/rops/{lane} is not a lane checkout (no .git), so `{PROG} lane` refuses to build "
               f"over it -- look at what it holds (`ssh {host.name} ls -la ~/rops/{lane}`) and "
               f"move it aside yourself, or run on another lane (`--lane <another>`)")
    return "\n".join([
        f"rops: {_where(cfg, host, rc)}: what ROPS_ENV names is not there.",
        f"  env:   {', '.join(_names(cfg)) or '(none)'} (values not shown)",
        *(["  last lines of the check:"] + [f"    {ln}" for ln in tail] if tail
          else ["  the check printed nothing"]),
        f"  fix: {fix}; or fix {KEY} if it checks the wrong thing",
    ])


def _no_checkout(host, lane: str) -> bool:
    """`~/rops/<lane>` is there but holds no `.git`: `lane` refuses to build over a dir it
    did not make, so it is no fix to name. An unread answer is not that."""
    r = host.run(f"L=~/rops/{sq(lane)}; [ -e \"$L\" ] && [ ! -e \"$L/.git\" ] && echo no-checkout; true",
                 timeout=TIMEOUT_S)
    return r.returncode == 0 and "no-checkout" in (r.stdout or "")


def _where(cfg, host, rc: int) -> str:
    lane = cfg.get("ROPS_LANE")
    return (f"{KEY} (`{mask_command(cfg, cfg.get(KEY))}`) failed rc={rc} on "
            f"{host.name}:{cfg.get('ROPS_REMOTE_DIR', '~')}"
            + (f" (lane {lane})" if lane else " (no lane)"))


class CheckCutError(UsageError):
    """The check ran out its `TIMEOUT_S`: rc 124, the timeout rung."""
    exit_code = RC_CUT


def _unanswered(cfg, host, rc: int, output: str) -> UsageError:
    """The check's rc line did not come back: cut at `TIMEOUT_S` (rc 124, `CheckCutError`),
    ssh never reached the far shell (255), or anything else -- the wrapper killed, the
    run's dir missing, the rc line lost -- the broken rung, failing closed: never a pass
    read off the wrapper's own rc, and no fix for an env."""
    if rc == RC_CUT:
        head = (f"did not finish in {TIMEOUT_S}s — {KEY} must be a quick probe; nothing is "
                f"known about what ROPS_ENV names")
    elif rc == RC_SSH:
        head = (f"ssh failed (rc {RC_SSH}) before the check answered — {host.name} was not "
                f"reached; nothing is known about what ROPS_ENV names")
    else:
        head = (f"no rc line came back from the check (the call ended rc {rc}) — the check "
                f"or its wrapper ended before saying how the check ended; failing closed, "
                f"nothing is known about what ROPS_ENV names")
    tail = [ln for ln in mask(cfg, output).splitlines() if ln.strip()][-TAIL_LINES:]
    msg = "\n".join([f"rops: {_where(cfg, host, rc)}: {head}.", *(f"    {ln}" for ln in tail),
                     "  Nothing ran."])
    return CheckCutError(msg) if rc == RC_CUT else UsageError(msg)


def refuse_unless_ready(cfg, host) -> None:
    """`problem`, raised as the refusal rung (exit 3); an unanswered check raises its own."""
    msg = problem(cfg, host)
    if msg:
        raise RefusedError(msg + "\n  Nothing ran.")


def unmanaged_note(cfg) -> "str | None":
    """A `ROPS_ENV` value written per lane (`{lane}`/`{lane_id}`: a database per lane)
    that nothing creates (no `ROPS_LANE_SETUP`) and nothing checks (no `ROPS_ENV_CHECK`):
    a lane where it is missing shows that only as the command's own failures. Names only."""
    if not cfg.get("ROPS_ENV") or cfg.get("ROPS_LANE_SETUP").strip() or cfg.get(KEY).strip():
        return None
    per_lane = [e.split("=", 1)[0].strip() for e in cfg.raw("ROPS_ENV").split(",")
                if "=" in e and any(t in e.split("=", 1)[1] for t in LANE_TOKENS)]
    if not per_lane:
        return None
    lane = cfg.get("ROPS_LANE") or "?"
    names = ", ".join(per_lane)
    return (f"{names} names a resource per lane ({'/'.join(LANE_TOKENS)}; lane {lane}) that "
            f"nothing creates and nothing checks: where it is missing, the command just "
            f"fails. Declare ROPS_LANE_SETUP (an idempotent command creating it, run by "
            f"`{PROG} lane`) and/or {KEY} (a command that fails while it is missing, run "
            f"before every command)")
