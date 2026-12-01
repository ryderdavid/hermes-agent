## Context

The delegation seam is `tools/delegate_tool.py` and `tools/delegate_tool_child_run.py`; Threads exposes worker state through `tui_gateway/methods_subagents.py`. The existing verification runner and stop hook live in `agent/verify/` and `agent/verify_hooks.py`. Direct Antigravity and attached effort are a separate change; use its route contract rather than implement a second resolver.

## Goals / Non-Goals

- Shorten time to first usable result and verified handoff while keeping chat available.
- Bootstrap on native attached workers; no new Android screen, tracker, or general workflow DSL.

## Decisions

1. Start with one attached leaf on a pinned revision. Give it exact paths, existing evidence, one blocking check, a five-minute checkpoint and ten-minute stop rule. Bound individual commands now; use real per-task runtime limits on later beads once available. Review only the evidence for that slice; required repository gates remain intact. A cap is not a reason to discard partial work or claim a running command has stopped.
2. Put deadline and checkpoint in shared job state; prevent new steps when the deadline expires and use existing cancellation at safe boundaries. Record queued, running, stopping and terminal distinctly. Keep explicit effort independent of scope and verification.
3. Keep reply handling independent of worker completion. Status lookup needs no model; questions requiring interpretation get a bounded read-only turn. Stop and scope edits remain explicit control actions. A saturated worker pool should queue or fail visibly, not trap chat in an inline join.
4. The verification contract names blocking and optional checks plus delivery target. Resolve deterministic defaults first; use one short, bounded, low-effort auxiliary call only for ambiguity. Bind evidence to the final source and artifact using existing runner and ledger. Signatures and required merge/release gates remain independent.
5. Start with one pinned private ARM64 APK recipe. Record stage timestamps for the preview, typography, and migration replays; use practical measured results, not a promised speedup.
6. For explicit coding fan-out, reuse the native worktree machinery for both native and direct Antigravity workers. Pin the base once per repository before launching independent lanes, provision distinct worktrees, and use the real worker cwd rather than prompt-only hints. Required isolation fails closed; it must not alter the parent checkout or substitute its cwd. Schedule independent lanes up to configured capacity without waiting for unrelated lanes, and show capacity or provisioning blockers. Return base, worktree, branch, checkpoint and evidence per lane. Reconcile reviewed changes in a separate integration worktree; validate the combined revision and leave conflicts visible without rewriting or discarding a worker's branch.

## Risks / Trade-offs

Deadlines cannot safely kill all steps instantly; expose stopping until cleanup is confirmed. One writer per checkout prevents conflicting partial changes. Use one feature worktree per active integration, not per bead unless writers must run concurrently. Integrate verified checkpoints; retire worktrees only after confirming no unique or dirty work, active session, deployment, or shared state dependency remains.
