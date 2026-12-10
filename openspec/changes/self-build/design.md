# Design

## Context

Hermes already has the pieces: a durable message queue per session, transcript rows that can be
written between turns, a notifier tick that reaches chats, Beads boards in both repositories, a
live-deploy script with health check and rollback, and worktrees under `<repo>/.worktrees/`.
Self-build connects them. The two repositories are the Android app (`hermes-compose`, branch
`main`) and the gateway (`hermes-agent`, branch `local/epic-runner`).

## Patterns adopted

**(a) Issue-to-fix agents** (GitHub Copilot coding agent, Sweep, SWE-agent, OpenHands). They share
one loop: an issue is the unit of work; the agent gets an isolated branch; it plans, edits and runs
the tests; a human reviews the result before it merges.

- *Adopted:* one issue per request, created before any code changes; one branch and one worktree
  per issue; the agent never works on the release branch; the result is a reviewable artifact (a
  tagged dev build plus its notes) and merging is a separate, human step.
- *Adopted, stricter:* the runner, not the agent, runs the checks and decides pass or fail. Sweep
  and Copilot let CI be the judge for the same reason: an agent that reports its own success is
  not evidence. The agent may run tests while it works; only the runner's run counts.
- *Adopted:* a bounded repair loop. SWE-agent and OpenHands retry on failing tests; unbounded
  retries burn time on a wrong approach. One repair round, then the run fails with the log.
- *Not adopted:* pull requests as the review surface. There is one owner and no remote review; the
  dev build installed on the owner's device is a better review than a diff.

**(b) Linear's agent interaction guidelines.** An agent that is assigned work should say so at
once, show what it is doing in the place the work was asked for, ask instead of guessing, never
take an irreversible step on its own, and leave the human able to stop it.

- *Adopted:* an immediate acknowledgement in the conversation that names the issue; a visible
  `phase_text` on every step; `needs_input` with a concrete question and options when the target is
  unclear, instead of a guess; `abandon` at any time before promote; a notice back in the
  originating chat when the build is ready or the run failed.
- *Adopted:* the agent is not the actor of record for release. Promote and rollback are the
  owner's, and the run shows which actions are possible now (`actions`).
- *Adopted:* failure is a state with a reason, not silence: `error.phase`, `error.summary` and a
  log tail, and the run stays in the list.

**(c) Release channels (Chrome, Firefox) and Android install rules.** Chrome and Firefox ship the
same code through canary/dev/beta/stable; a build is promoted between channels, never rebuilt
ad hoc on the stable channel, and each channel can be rolled back to its previous build.

- *Adopted:* two channels per target, each with `current` and `previous`. Publishing moves
  `current` to `previous`. A failed build never touches a channel, so `previous` is always a build
  that worked.
- *Adopted:* every published build is an annotated git tag (`dev/<bead>-<attempt>`,
  `v<version>`, `live/<stamp>-<bead>`), so any build can be reproduced and returned to.
- *Adopted from Android:* the dev build has its own application id (`…compose.dev`) so it installs
  beside the release app, as Chrome Canary installs beside Chrome. Android refuses an APK with a
  lower `versionCode` or a different signing certificate. So every dev build keeps one
  `versionCode` (an older dev build installs over a newer one: rollback works), and the stable
  build's certificate is checked against the pinned release certificate before it is published.
  A stable rollback cannot downgrade, so it rolls forward: revert the merge, bump the version,
  release again.

## Decisions

1. **State on disk, not in the session database.** `<HERMES_HOME>/selfbuild/`: one JSON file per
   run, `channels.json`, `events.jsonl`, build artifacts, per-run logs. Writes are atomic and held
   under one file lock. The gateway and the dashboard are separate processes on one home; both read
   and write the same store.
2. **Process-agnostic service.** `SelfBuildService` runs in whichever process took the request. A
   run records its owner process; the events log is tailed so every process forwards changes made
   by the other to its own clients.
3. **One run at a time per repository** (a lock file in the repository's git directory). Runs for
   the app and for the gateway proceed in parallel.
4. **The worker is a child process** with its own session and a wall-clock budget; abandon and
   timeout kill the process group. It gets a prompt file (request, context, rules) and reports
   through `.selfbuild/summary.md` or `.selfbuild/blocked.md`, which are never committed.
5. **Tag handling before everything.** `_handle_message` checks the tag first. A viewer's message
   that is queued behind a busy turn is filed when it is queued (`AuthorityConnection.submit`),
   keyed by its admission id, so the queue entry later finds the run instead of filing a second.
6. **Transcript rows through a retry queue.** A running turn refuses outside writes, so the user
   row, the acknowledgement and later notices are queued and written when the turn ends.
7. **Gateway promote is detached.** The live deploy restarts the process that started it. The
   deploy command runs in its own session and leaves an exit code in a file; the next process to
   look finishes the run. The release branch moves only after the live deploy reported healthy.
8. **Dev gateway.** `<gateway repo>/.worktrees/dev-channel`, profile `dev`, API 8652, dashboard
   9121, launchd labels `ai.hermes.dev.gateway` and `ai.hermes.dev.dashboard`. Deploy checks out
   the commit, restarts, polls health, and returns to the previous commit when unhealthy. Its own
   `selfbuild.enabled` is false: a dev gateway does not build itself.
9. **Off by default**, and only the owner's messages are taken as requests. Anyone else's
   `@Hermes` is ordinary text.

## Risks

- The worker runs unattended with approvals off inside its worktree. It is a full agent on the
  owner's machine. Mitigation: owner-only trigger, its own worktree, the runner commits only what
  is in that worktree, and nothing ships without checks and an owner promote.
- A gateway restart kills runs it owns. They become `failed` / `interrupted` and are retryable.
- Stable app rollback publishes a new version; a device keeps the bad build until it updates.
