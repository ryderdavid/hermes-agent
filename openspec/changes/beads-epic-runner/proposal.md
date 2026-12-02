# Proposal

## Why

Ryder's working pattern is: brainstorm in a chat, save the visual artifacts, draft an OpenSpec change, then create a Beads epic that covers the work. The missing step is handing that epic to Hermes in one sentence ("implement epic X and deploy it to staging") and having it finish, quickly and without supervision, in a way he can trust.

The bar is that Hermes is where Ryder wants to work. If a run stalls silently, ships something incomplete, or makes him debug the orchestration instead of his product, he will go back to a commercial tool, and the feature has failed. Reliability, visibility and speed matter more than feature count.

An earlier draft of this change used an AI "foreman" card to coordinate the run. An adversarial review showed that design could not work with live Kanban: a root card wakes only when all of its children are done, worker cards cannot list or unblock cards, run cards could fall into Triage after a repeated block, and a parked requirement could still be deployed. It also had more moving parts than one owner on one Mac needs.

This version replaces the foreman with a small, fixed program that runs on Kanban's existing dispatcher tick. AI does the implementation work and answers genuinely unclear questions. It does not run the loop.

## What Changes

- Add an **epic run**: started from a chat with one sentence. Hermes proposes the repository, fork branch, staging target, required issues, a probe per acceptance criterion and the deploy grant. The run starts when Ryder confirms that exact proposal. There is one unfinished run per epic.
- **Beads must be healthy before work is admitted.** The run checks that the repository's board resolves, that no contributor routing applies, that any sync remote is the fork, and that a write succeeds. If any check fails, it admits nothing and offers a safe one-step fix. It never moves data.
- **A board-local run step** on the dispatcher tick. Every external read and every slow action runs in a small deterministic executor outside the lock. Results count only if they still match the run. Ambiguous outcomes stay pending until observed.
- **Work starts from the right code and owner.** The issue is claimed in Beads before a writer starts, and each attempt gets a fresh checkout from the current integration head.
- **Workers on any qualified route, behind one permission boundary.** A route is a provider plus model. The default route is chosen at kickoff, with per-issue overrides. A worker sees only its checkout and a read-only snapshot. Checks run in a separate context with no board access and no credentials.
  - Host-tools lane, where Hermes runs the tools: Codex and Claude on their subscriptions, Antigravity through its subscription plugin, and local models.
  - External-agent lane, where the vendor's agent runs its own tools: Antigravity through ACP.
  - Workers run in a fresh Docker container with only allowlisted tools, and the runner makes every commit.
  - Approved subscription routes and local models only, and no silent fallback between providers.
  - The open Antigravity ACP fixes and the Claude replay fix ship with this change.
- **Runner-controlled handoffs.** Run cards wait in Review, untouched by ordinary review dispatch, and become Done only once their work is integrated.
- **Integration never moves the branch early.** The combined commit is built and checked privately, then the ref advances by compare-and-swap.
- **Delivery against a frozen required set:** a PR on the fork and, with a grant, a staging deploy under an operation ID, with probes run there. A parked required issue sends one blocker message, and nothing is published.
- **Parallel by rule, through one admission check on every claim path.** Status shows the current writers, why the next issue waits, and peak overlap. The speedup is proven by timing one workload at widths one and two.
- **Discoveries stay inside the confirmed scope.** A new obligation becomes a question. Run cards never reach the auto-decomposer.
- **The chat is the control surface:** `status`, `pause`, `resume`, and durable questions answered once.
- **Unattended durability** (second capability):
  - every terminal write bound to its attempt;
  - only captured restarts are free;
  - cancellation that stays cancelled;
  - the configured failure limit on every failure path;
  - a finite budget with a real progress test;
  - workers that cannot publish or destroy;
  - one writer per worktree;
  - store outages that stop new work, not progress.

## Capabilities

### New Capabilities

- `beads-epic-runner`: A chat-started run that takes one Beads epic to a verified, integrated pull request and, when granted, a staging deployment, with parallel work across independent issues.
- `kanban-unattended-durability`: The runtime guarantees a run needs to survive restarts, long work, approvals and retries without a person watching.
- `epic-run-workers`: Choosing worker providers at kickoff, qualifying each provider for its lane, and enforcing one permission boundary across Codex, Claude, Antigravity and local models.

### Modified Capabilities

None. This change reuses the issue-to-card link format and stable-key idea from `beads-kanban-handoff`, but not its held-card intake or its two-writers-per-issue lanes. It reuses the revision-bound handoff gate (`agent/verify/handoff.py`) from `bounded-harness-execution`, without depending on the rest of that change.

## Impact

- Backend: a run record and run step in Kanban, dispatcher accounting fixes, the worker client's interruption handling, a per-run work budget, worker permission policy for run cards, a decomposer exclusion, chat commands for runs, and the handoff gate.
- No Android change is required. Threads and the Board stay read-only places to watch.
- Hermes deploying itself is out of scope. It needs the external restart helper to own drain, activation, smoke test and recovery, and gets its own change.
- Worker providers: a confined run-worker environment, a qualification suite, an Antigravity-only ACP adapter, and the Antigravity ACP and Claude replay fixes.
- Depends on the handoff gate in the live build (ported, not yet deployed), the practice staging target (`~/Code/hermes-epic-staging`, done), and the first proof provider (Codex on the subscription, chosen).
