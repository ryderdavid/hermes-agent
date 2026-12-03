# Tasks

## 0. Prerequisites

- [ ] 0.1 Bring `agent/verify/handoff.py` (from `integrate/bounded-reconciled` @ 0c0989cee6) into the live build on its own, and make it fail when `git status` cannot be read. Verify: its tests pass on the live branch, a test with an unreadable `git status` fails the gate, and the live SHA is recorded.
  - Status 2026-12-02: ported and fixed on `local/handoff-gate` @ 9b1598ce16 (worktree `~/Code/hermes-agent-handoff-gate`). Tests pass (hermes-agent-yjz); they live in `tests/verify/`. Not yet deployed to live.
- [x] 0.2 Name one staging target that is not Hermes itself, with a way to read its deployed revision, a health check and a smoke command. Verify: a manual deploy of a known revision is read back correctly and passes smoke.
  - Done 2026-12-02 for practice runs: `~/Code/hermes-epic-staging` on 127.0.0.1:18765, with `bin/deploy <sha> --op <id>` (idempotent by operation ID), `revision`, `health`, `smoke` and `stop` (hermes-agent-elj).
- [x] 0.3 Mark `beads-kanban-handoff` as superseded by this change. Verify: its proposal opens with the precedence note.
- [x] 0.4 Choose the first proof provider. Chosen 2026-12-02: Codex on the ChatGPT subscription (`codex_responses`) in the host-tools lane. Hermes runs its tools, so the Codex app server's writable-board problem does not apply. Verify: the choice is recorded in design Decision 15.

## 1. Durability

- [x] 1.1 Bind every terminal write to its attempt ID and claim: crash, timeout, iteration exhaustion (`agent/turn_finalizer.py:66`), stale-claim expiry, cancellation and run-step writes. Verify: deliver attempt A's finalizer and a Terminate aimed at A after attempt B has started. B is unchanged.
- [x] 1.2 Interruption causes. A confirmed restart requires the attempt's own owner admission and a captured restart cause. Record infrastructure metadata on the crash and timeout paths. Record one outage ID per outage. Hold ambiguous outcomes. Verify:
  - a card with one prior failure, interrupted by a captured restart, keeps a count of one;
  - a crash near an unrelated restart is charged;
  - one restart under three cards counts once.
- [x] 1.3 Durable stop on cancellation, without resetting the failure count, including the dashboard's Terminate for run cards. Verify: a terminated run card stays stopped, with an unchanged count, including when the cancellation coincides with a restart.
- [x] 1.4 Pass the configured `kanban.failure_limit` on the crash (`hermes_cli/kanban_db_dispatch.py:1312`), timeout (`:734`) and iteration-exhaustion paths. Verify:
  - with `failure_limit` 4 and no override, a second crash, timeout or exhaustion retries;
  - `max_retries` 1 blocks on the first crash.
- [x] 1.5 Explicit limits through `build_kanban_policy` (`gateway/session_kanban.py`), the elapsed-time cap, and the progress test. Verify: commits without a newly passing check or reproduced failure count as no progress, and confirmed restarts do not count.
- [x] 1.6 Worker policy with fixed denies, runtime-recorded `capability` blocks (including goal mode), preserved failed checkouts and fresh retry checkouts. Verify through Codex, including terminal and file tools and the refusal of tools outside the allowlist, with an ordinary card as a control.
- [ ] 1.7 One writer per worktree. Verify: SIGSTOP a worker and its child past the claim TTL. No new attempt starts until both are gone, and status shows the heartbeat age and last checkpoint.
- [ ] 1.8 Store outage handling, and board outage detection from gateway health. Verify: with Beads unreadable, no run card is admitted, running cards continue, and restoring Beads resumes the run without duplicates.

## 2. Runner core

- [x] 2.1 The five run tables, a board-local run step on each tick and at startup, and the executor running every external action outside the lock. Verify:
  - while a verify action, a Beads read and a staging read are each held open, an unrelated ready card on the same board is claimed on the next tick;
  - a restart mid-tick creates no duplicates.
- [x] 2.2 Result matching and pending ambiguous outcomes, with observations settling them, and external effects recorded even when paused. Verify:
  - a result for a moved head is discarded;
  - with staging still showing the old revision on the first recovery tick, the deploy stays pending and is not repeated;
  - after a lost acknowledgement, a later observation records success.
- [x] 2.3 Beads health check before confirmation, after a configuration change and after recovery (hermes-agent-y2n):
  - the resolved project (`bd context --json`);
  - effective settings, covering routing, extra repositories and the sync remote;
  - a probe issue updated and read back;
  - safe fixes offered only when the epic still resolves in the intended board;
  - the admission refusal.

  Verify against disposable repositories:
  - fork-initialised contributor routing blocks admission, with an offered fix that clears routing, extra repositories and the upstream sync remote together;
  - a create-succeeds/update-fails store fails the probe;
  - a healthy maintainer repository and its worktree pass;
  - no Beads data is moved.
- [ ] 2.4 Chat start: the proposal with probes, the bound confirmation, the required set, the base SHA, and one unfinished run per epic. Verify:
  - changing a material term forces a new confirmation;
  - a request while a run is incomplete points to it.
- [x] 2.5 Snapshot with digest, the read-only worker copy, and the Docker run-worker environment: a fresh container per attempt, the checkout writable, the snapshot and Git metadata read-only, no credential mounts and no board mount. Add the tool allowlist (terminal, file tools, Hermes `web_search` and `web_extract` running on the host with a per-attempt page cache mounted read-only, run handoff) with hosted tools off, including Codex hosted web search, and the runner commit after the worker exits. Verify with Codex and marker files:
  - the worker cannot write the board folder or the snapshot;
  - an untracked spec is readable;
  - `git status` works in the container;
  - the handoff names the runner's commit.
- [ ] 2.6 Beads claims through the executor, admission only after the claim is confirmed, recovery by issue ID, and fresh checkouts from the expected base, verified before the first write. Verify:
  - an issue claimed by another actor waits, with the owner named;
  - a dependent issue's checkout contains its integrated prerequisite.
- [x] 2.7 One admission check on every run-card claim path, parallel reservation, and status waiting reasons with peak overlap. Verify:
  - a paused run refuses a CLI claim;
  - a host limit is named with no fault logged;
  - two non-overlapping ready issues are admitted on the same tick.

## 3. Handoffs, verification and discoveries

- [x] 3.1 Trusted run membership and `chat_origin` written in the card-creation transaction. Refuse `kanban_create`, and refuse `kanban_complete` from an active run worker. Run-card versions of the worker prompt, recovery prompt and goal finalizer. Verify:
  - run cards and delegated children are refused for both calls;
  - the recovery and finalizer prompts point to the run handoff;
  - an ordinary card is unaffected.
- [x] 3.2 Stamped pending run handoffs in `review`, excluded from review selection, slot reservation, claims, approval, reopen and notifications. One charge per rejected handoff ID. Done only after verified integration. The handoff request is saved against the attempt before the worker exits, reclaim honours it, and the runner commits, records the SHA, then stamps. Verify:
  - with review dispatch on, a run card in review gets no reviewer and no notification, while a control review card does;
  - two rejected handoffs count two charges;
  - an accepted but unintegrated card keeps its dependants waiting;
  - a dead-worker sweep after the handoff request but before the commit queues no retry;
  - a restart after the commit but before the stamp stamps the existing SHA once.
- [ ] 3.3 Verification in a separate context without board access or credentials, covering ancestry, the changed-path report, checks, checkout probes, and the unreadable-status failure. Evidence bound to candidate SHA, base and probe digest. Verify: a candidate test that looks for credentials or the board finds neither, and a failing handoff returns to ready with the check named.
- [ ] 3.4 Discovery rules: stay under the existing criterion and budget, ask on a new obligation, file follow-ups, and use idempotent IDs. Verify:
  - after a kill right after filing, the next tick files nothing new;
  - a regression under an existing criterion creates no new budget;
  - a new obligation produces a question.
- [x] 3.5 Run membership checked at decomposer intake and apply, with recurrence kept blocked. Verify: a run card blocked twice stays blocked, with a question and no decomposed cards, and Triage outside runs still decomposes.

## 4. Integration and delivery

- [ ] 4.1 Private combined build, checks and probes, then a compare-and-swap ref advance, with recovery by SHA and keyed repair cards. Verify:
  - a failing combined check leaves the ref unmoved;
  - a crash after the ref moved is recorded as success without a second merge;
  - a repeated conflict yields one repair card.
- [ ] 4.2 Releasing dependants on verified integration: readiness from Beads dependencies plus integration records, card Done, and an idempotent Beads `close`. Verify: issue A → B, with a restart between A's integration and its Beads close. B becomes ready, and A is closed once.
- [ ] 4.2a Publication authorised by checkout evidence, and delivery completed by staging probes and named observations for that SHA. Follow-ups do not block, a requirement closed elsewhere triggers a question, and a staging probe without a grant is raised at confirmation. Verify each case on the disposable repository.
- [ ] 4.3 Incomplete runs: one blocker message, nothing published or deployed, "waiting on parked", and a return to active. Verify: with deploy granted and one required issue parked, nothing is published or deployed.
- [ ] 4.4 Publish, deploy with an operation ID to `~/Code/hermes-epic-staging`, staging probes, named observations, one run per staging target, and the receipt. Verify:
  - with no grant, the run ends at an open PR and a question;
  - a forced smoke failure leaves delivery open and names the running revision.

## 5. Chat control

- [ ] 5.1 `status`, `pause`, `resume`, durable questions and messages with stable IDs, answers consumed once, and run cards in Threads. Verify:
  - two pending questions and a bare "yes" produce a numbered choice;
  - a replayed answer applies once;
  - a restart between message delivery and acknowledgement shows the message once, because the receiving chat deduplicates by message ID;
  - pause refuses every claim path.

## 6. Worker providers

- [ ] 6.1 Route registry: lane, adapter and qualified versions. Covers the kickoff default route with per-issue overrides, the allowlist of approved routes with endpoint, credential-source and plan checks, the per-attempt route, status per worker, and a route change as a material term. Verify:
  - two issues on two providers run on their own providers;
  - an unqualified or unapproved route is not offered;
  - a changed provider forces a new confirmation.
- [ ] 6.2 Qualification suite, run per route and recorded with the Hermes adapter version and any vendor CLI version. It covers:
  - the boundary marker files (2.5);
  - the fixed denies (1.6) and the tool allowlist;
  - the handoff through the interface;
  - no API keys in the environment;
  - the process tree killed on cancel;
  - restart without replay;
  - quota and sign-in errors classified as provider outages.

  Verify: a route with a mismatched version is withdrawn and status names the reason.
- [ ] 6.3 Provider outages: run workers do not use `fallback_providers`. Map recognisable quota, sign-in and vendor errors per route. A confirmed outage gets one outage ID, is not charged, holds that route's cards, and sends one offer to move them. An unrecognised error holds only that attempt. Verify with a forced quota error and a forced generic error.
- [ ] 6.4 Claude on the subscription: fix replayed tool-call IDs rejected with HTTP 400 (hermes-agent-ejg), then qualify `claude-subscription-directsdk-experimental` in the host-tools lane.
- [ ] 6.5 Antigravity in the host-tools lane: install `antigravity-subscription-directsdk`, run `agy` under OS confinement limited to the checkout (unless a denial before execution is shown), and qualify. Verify that a forced native `agy` tool step cannot write outside the checkout.
- [ ] 6.6 Antigravity-only ACP adapter, built on the existing Antigravity ACP client (a general-purpose ACP adapter is deferred): start in the checkout with a prompt file, read JSON events, cancel the whole tree, provide one Hermes MCP server offering only the run handoff, `web_search` and `web_extract`, use a signed-in private configuration home with credential stores out of reach of the agent's tools, and have the runner commit. Bring in the Antigravity ACP fixes: hermes-agent-jtg (6d21a9e2dc), hermes-agent-2lh (548eb13f5b), and hermes-agent-oeo (find and fix the cause without weakening no-replay). Then qualify Antigravity through `agy acp`.
- [ ] 6.7 Local LM Studio and Ollama in the host-tools lane: qualify with a loaded model that supports tool calls, and record the model.

## 7. Acceptance

- [ ] 7.1 Happy path on a disposable repository: two dependent issues, deployed to the practice staging target, on the first proof provider. Record the run events and the receipt.
- [ ] 7.1a Run each other route's boundary and handoff tests (Claude, Antigravity in both lanes, a local model). Then run one mixed-provider delivery with the two issues on two different routes. Record each route and version with the receipt.
- [ ] 7.2 Failure cases, one at a time:
  - an interruption after a write but before its acknowledgement;
  - a lost deploy acknowledgement with the old revision still visible;
  - a crash after the integration ref moved;
  - a forced failed combined check;
  - a parked required issue beside a running independent issue;
  - a regression under an existing criterion;
  - an unlisted command;
  - a cancellation during a restart;
  - a late finalizer from a previous attempt;
  - a broken Beads setup;
  - two confirmed restarts;
  - a provider quota error mid-attempt.

  Verify each: one writer per issue, no duplicate cards, issues, merges or deploys, and restarts not charged.
- [ ] 7.3 Real overlap: two independent issues whose workers, in distinct checkouts, must both reach a barrier before either finishes. Then, separately and with the barrier disabled, time the same workload at widths one and two. Verify: both reach the barrier, the issues integrate cleanly, and the elapsed times are recorded.
- [ ] 7.4 One small real epic from the owner's phone. Disconnect, let two questions arrive, reconnect, and answer the older one; exactly its issue resumes. Use `status` and `pause`, and observe the delivered behaviour on staging. A candidate is the size of hmy-l12p. Record the run ID, PR, deployed revision and result.
- [ ] 7.5 Review 7.1–7.4 and set the default budgets from their data before allowing unattended overnight runs.
