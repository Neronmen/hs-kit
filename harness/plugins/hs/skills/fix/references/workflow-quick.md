# Quick Workflow

Fast scout-diagnose-fix-verify cycle for simple issues.

## Steps

### Step 1: Scout (Minimal)
Locate affected file(s) and their direct dependencies only.
- Read error message → identify file path
- Check direct imports/dependencies of affected file
- Skip full codebase mapping


### Step 2: Diagnose (Abbreviated)
Activate `hs:debug` skill.

- Read error message/logs
- **Capture pre-fix state:** Record exact error output (this is your verification baseline)
- Identify root cause (usually obvious for simple issues)
- Skip parallel hypothesis testing for trivial cases


### Step 3: Fix & Verify
Implement the fix directly.
- Make minimal changes
- Follow existing patterns

**Parallel Verification:** run typecheck and lint as parallel `Bash` tool calls in one message.

**Before/After comparison:** Re-run the EXACT pre-fix command; compare output.

Parallel exploration: spawn read-only scouts per `hs:scout`.


### Step 4: Review + Prevent
Use `@code-reviewer` subagent for quick review with explicit side-effect sweep.

Prompt: "Quick review of fix for [issue]. Check: (a) acceptance criteria met, (b) no regression to business logic in blast-radius from Step 1 scout, (c) no breaking changes to public contracts (signatures, schemas, APIs, env vars), (d) follows existing patterns, (e) no new lint/type/build errors. Return a verdict (PASS / PASS_WITH_RISK / BLOCKED) with findings. Explicitly flag any side effects."

See HARD-GATE-NO-SIDE-EFFECTS in SKILL.md — on reviewer-flagged regression → `AskUserQuestion` with 2-4 options (revert / narrow / update dependents / accept).

**Prevention (abbreviated for Quick):**
- Type errors/lint: type system IS the test → regression test optional
- Bug fixes: add at least 1 test covering the fixed scenario
- Still require before/after comparison of verification output

**Review handling:** See `references/verify-and-gate.md`


### Step 5: Report
Report summary to user (root cause, files changed, prevention).


### Step 6: Finalize

Mirrors `SKILL.md` Step 6 (gate → commit → optional sync/journal). Only the gate + commit are required; the rest are conditional.

1. **If the fix is part of a plan** → activate `hs:project-manager` to sync plan/task status, update progress, hydrate Claude Tasks. (No active plan → skip.)
2. Docs: update `docs/` inline — quick mode is the small-work lane; spawn `@docs-manager` only when the measured diff earned delegation.
3. `TaskUpdate` to mark Claude Tasks complete.
4. Commit inline at main (ask user first; conventional commit; AI attribution per the repo's own commit convention, none declared ⇒ no AI reference) — spawn `@git-manager` only when the measured diff earned delegation or the user asks.
5. Optional: `/hs:remember` to capture a repeatable failure mode; skip a one-off.


## Skills/Subagents Activated

| Step | Skills/Subagents |
|------|------------------|
| 1 | `hs:scout` (minimal) or direct file read |
| 2 | `hs:debug` |
| 3 | Parallel `Bash` for verification |
| 4 | `@code-reviewer` subagent |
| 5 | Report |
| 6 | `hs:project-manager` (if plan active), `@docs-manager`, `@git-manager`, `/hs:remember` (optional) |

**Extra:** `hs:context-engineering` if dealing with AI/LLM code

## Notes

- Skip if review fails → escalate to Standard workflow
- Total steps: 6
- No planning phase needed
- Pre-fix state capture is STILL mandatory (even for quick fixes)
- Step 6: gate + commit are required; `hs:project-manager` sync-back applies only when the fix is part of a plan; journaling is optional
