## Purpose

Deliver useful work quickly while preserving live visibility, explicit effort, and sufficient evidence for each handoff.

## ADDED Requirements

### Requirement: Bounded attached execution
The Harness SHALL record one outcome, a scope and evidence checkpoint, effective worker route and effort, and an execution budget per bounded job. It SHALL preserve partial progress at expiry and prevent further work under that budget without explicit renewal. It SHALL distinguish cooperative stopping from confirmed termination.

#### Scenario: Worker reaches its deadline
- **WHEN** a bounded attached worker reaches its deadline before handoff
- **THEN** it takes no new work steps, preserves its worktree and last checkpoint, and shows the deadline outcome in Threads without stopping the parent chat.

#### Scenario: Requested effort is unavailable
- **WHEN** the visible route cannot honor explicit model or effort
- **THEN** the Harness reports that before dispatch and does not silently substitute a route.

### Requirement: Verification policy
The Harness SHALL use deterministic job and project rules first and a dedicated fast classifier only for ambiguous cases. The classifier SHALL return Validate, Focused, Thorough, or Unsure and cannot waive project requirements. Unavailable, invalid, or timed-out results SHALL use project policy without a main-model retry. The Harness SHALL reconcile against final scope and bind required evidence to the exact deliverable. Optional checks SHALL not delay handoff.

#### Scenario: Preview, local edit, and migration
- **WHEN** a standalone preview, narrow typography patch, and migration use their respective delivery paths
- **THEN** the preview needs render evidence only, the patch needs its focused checks plus applicable artifact gates, and the migration cannot hand off without required migration checks.

### Requirement: Parallel coding lanes
For coding fan-out, the Harness SHALL launch independent attached lanes concurrently up to configured capacity. Native and direct Antigravity workers SHALL execute in distinct worktrees pinned to one committed base per repository. The Harness SHALL report capacity or isolation blockers without falling back to a shared checkout.

#### Scenario: Two independent coding lanes in one repository
- **WHEN** a user starts two independent attached coding lanes from one revision
- **THEN** both run at the same time in different worktrees and neither writes into the parent checkout.

### Requirement: Isolated reconciliation
The Harness SHALL retain each lane's branch, base, checkpoint and evidence for coordinator-led reconciliation in a separate integration worktree. The coordinator SHALL verify the combined revision before handoff; unresolved conflicts SHALL leave lane checkpoints intact.

#### Scenario: Reconcile parallel checkpoints
- **WHEN** two independent lanes return reviewed commits
- **THEN** the coordinator reconciles and verifies them without modifying either worker's branch.

### Requirement: Responsive coordination and measured delivery
The Harness SHALL allow the originating chat to answer a side question from available state without waiting for or stopping the attached worker. It SHALL surface the first useful result, blockers and changes of approach, and separately record answer latency, first usable result, and verified delivery. Repeatable build mechanics SHALL run through a named recipe without per-step model decisions.

#### Scenario: Side question during a build
- **WHEN** the user asks about an active build while other work is queued
- **THEN** the current state or known blocker is delivered in the chat before unrelated coordinator work resumes, without requiring a refresh or stopping the build.
