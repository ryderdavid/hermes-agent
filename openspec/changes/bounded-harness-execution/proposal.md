## Why

Interactive changes take too long when the coordinator gives a worker the whole backlog, a foreground command blocks chat, or optional checks delay handoff. The Harness needs independently enforceable controls for scope, effort, verification, and responsiveness.

## What Changes

- Give each attached worker one scoped outcome, a checkpoint, and an enforceable execution budget. Preserve progress and work on expiry.
- Run independent coding lanes concurrently in pinned sibling worktrees and reconcile reviewed results in a separate integration checkout.
- Keep model and effort separate from verification depth; honor explicit supported choices on the visible worker.
- Resolve verification with deterministic project rules and a fast auxiliary decision model only for ambiguity. Record required versus optional evidence and gate the requested delivery target accordingly.
- Answer questions during active work and report meaningful findings rather than tool-call receipts.
- Replace repeated APK packaging steps with a deterministic recipe, and measure answer latency, first usable result, and verified delivery separately.

## Capabilities

### New Capabilities

- `bounded-job-execution`: scoped visible jobs, effort, deadlines, in-flight replies, and verifiable handoff.

### Modified Capabilities

None.

## Impact

Harness delegation and job state, gateway turn scheduling, verification runner and auxiliary routing, and the private Android build workflow. Reuse existing Threads UI and Beads; no new Android controls or project tracker required. Direct Antigravity implementation stays in its own change.
