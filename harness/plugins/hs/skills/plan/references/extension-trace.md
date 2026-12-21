# Extension trace — test the design against ONE credible next case

Run during the scope challenge, after "who else lands on this surface". It is the
measured answer to that question, and it pulls in neither direction by default.

**Skip it** for a local fix: one owner, one call site, no contract crossing a module
boundary. Write nothing — no "extension trace: n/a" line.

## The trace

1. **Name one next case that is credible, not imagined.** A second runtime, provider,
   tenant, workflow, or policy that exists today, is on the backlog, or that the user named.
   No evidence for it ⇒ label it `[ASSUMED]` and stop: a speculative case does not buy
   structure.
2. **Walk it across the boundaries the plan draws.** For each one say which contract holds
   unchanged for the second case, what has to change, and which test or acceptance check
   in the plan would prove the contract held.
3. **Price the abstraction itself.** A seam costs code to build, a layer to read on every
   later change, and a contract to keep stable. Compare: a narrow seam now, versus keep the
   code concrete and refactor when the second case lands. Pick the cheaper one on the
   evidence from step 1.
4. **Cases that differ in what they CAN do share meaning, not mechanism.** When the next
   case lacks a capability the first one has (no stdin, no prompt, no file tool), put the
   shared semantics behind a boundary that declares capability per case, and make the
   missing capability an explicit refusal or a declared degradation — never a silent
   fallback to the first case's behaviour.

## What the trace may produce

- A normal phase task, or an acceptance check on an existing phase.
- Nothing, when the cheap option won.

It never produces a new mode, a new phase type, a registry, a factory, a plugin point or a
config layer while there is only one real case. A second real case is what earns those.
