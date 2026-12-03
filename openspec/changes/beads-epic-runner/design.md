# Design

## Context

Who owns what:
- OpenSpec states what to build.
- Beads owns issues, issue dependencies, scope and resolution.
- Kanban owns jobs, attempts and handoffs, and the run records added here.
- The originating chat is where Ryder starts, steers and is told the result. Threads and the Board are read-only places to watch.

Relevant live behaviour (`local/overnight-2026-12-02` @ a877af773f):
- **Dispatcher.** The dispatcher ticks every 60 s under a non-blocking per-board lock. A competing tick skips the board, and the embedded watcher visits boards one after another, so anything slow inside a tick, including a slow read, delays later work.
- **Graph and worker tools.**
  - A card waits for all of its parents.
  - Workers cannot see `kanban_list` or `kanban_unblock`.
  - The worker prompt (`agent/prompt_builder.py`), the recovery prompt (`agent/kanban_turn_recovery.py`) and the goal finalizer (`hermes_cli/goals.py`) all direct workers toward `kanban_create` or `kanban_complete`.
- **Blocking and Triage.**
  - Goal-mode workers may not block themselves with kind `capability`.
  - A second same-kind block after an unblock routes a card to Triage.
  - The decomposer selects Triage cards by status and applies its result directly.
- **Failure accounting.**
  - `_record_task_failure` supports `infrastructure=True`.
  - On the crash and timeout paths, `end_run=False` skips the code that records infrastructure metadata.
  - The crash, timeout and iteration-exhaustion paths do not pass the configured `kanban.failure_limit`.
  - Failure writers identify a card by task ID only, and act on whichever attempt is current.
- **Completion, review and reclaim.**
  - `complete_task` marks the card done, ends the attempt, clears its failure count, recomputes dependants and runs cleanup.
  - Entering `review` ends the implementer attempt without releasing dependants.
  - Review dispatch is on by default (`kanban.review_dispatch`): it opens a reviewer attempt, uses a worker slot, and can notify the chat.
  - The dashboard can approve a review card to Done.
  - Manual `reclaim_task`, including the dashboard's Terminate, resets the failure count to 0.
- **Owner admission.** `owner_admitted` records the owner database, session, request, PID and process birth identity for each board attempt, and a reader exists (`hermes_cli/kanban_owner_recovery.py`). A graceful restart captures an interrupt reason (`gateway/session_settlement_recovery.py`). A bare `interrupted` row does not show the cause.
- **Threads.** A card appears in a chat's Threads only through a `chat_origin` event written in the creating transaction (`tools/kanban_tools.py` helper).
- **Workspaces and sandboxes.**
  - The worktree resolver can reuse an existing branch or checkout.
  - The Codex worker sandbox adds the Kanban root, the folder holding the board database, as writable.
- **Verification.** `agent/verify/runner.py` runs project commands with the caller's environment and allows 600 s per phase.
- **Budgets.** `build_kanban_policy` is in `gateway/session_kanban.py`.
- **Beads.** On bd 1.2.2, contributor routing makes every update and close fail with "store is read-only" (upstream #8039). `bd init` turns it on by itself when a repository has both `origin` and `upstream` remotes. `bd ready` excludes `in_progress` issues, including the run's own claims.

## Goals / Non-Goals

**Goals**
- One sentence in a chat carries an epic to a verified PR and, when granted, a staging deployment.
- Independent issues run in parallel, and Ryder can see what limits the parallelism.
- A run survives restarts and lost acknowledgements, never reports delivery of work that is not on the delivered revision, and never charges or stops the wrong attempt.
- Ryder can understand, steer and recover a run from his phone.

**Non-Goals**
- An AI coordinator that runs the loop.
- An always-on picker that chooses epics by itself.
- More than one repository or one staging target per run, in this change.
- Merging to a fork's `main`. Delivery ends at a PR, plus a staging deploy when granted.
- Hermes deploying itself (a separate change).
- Two writers on one issue, AI-proposed splitting, and growing the required set automatically.
- Status mirroring between Beads and Kanban, Beads remote-sync automation, and Android UI work.

## Decisions

### 1. Board-local run step; everything external in the executor

Run state lives in five tables:
- `epic_runs`;
- `epic_run_requirements`: the required set;
- `epic_run_actions`: reserved actions;
- `epic_run_questions`: durable questions and messages;
- `epic_run_events`: run-level history. Card-attempt history stays in the existing task events.

The **run step** runs on each tick and at gateway startup, under the board lock. It reads and writes only the board database. It accepts or rejects finished actions, reserves new ones, and records what changed.

The **executor** is one small deterministic gateway component, not an agent card. It runs every action outside the lock:
- `observe`: read Beads, the fork, the PR, staging, and Beads health;
- `claim`: claim an issue in Beads;
- `close`: close an issue in Beads, idempotently, once its agreed criteria have accepted evidence on the integrated revision;
- `verify`, `integrate`, `publish`, `deploy`, `smoke`.

It reuses the existing verifier and process-management code. It runs at most one `integrate`, `publish` or `deploy` per run at a time, and a small bounded number of `verify` actions.

Each action names its run, kind, inputs (expected head, candidate SHA, target) and a stable key. The run step accepts a result only if the action still matches the run's current state. An outcome that is unknown or ambiguous stays pending until an `observe` action settles it. A real external effect that happened while the run was paused is still recorded.

### 2. Starting a run

Ryder writes one sentence. The chat agent proposes, in one message:
- the repository, the fork branch and the staging target;
- the required issues, and each acceptance criterion with its **probe**: what it checks, the expected result, and whether it runs on a checkout, on staging, or as a named observation by Ryder;
- the deploy grant;
- the current width (how many issues could start now) and what limits it;
- any material choices it could not resolve, as questions.

Ryder confirms in one message. The confirmation binds to that exact proposal. The run records the repository identity, the confirmed base SHA and the originating chat.

There is at most one **unfinished** run per epic, whether active, paused or incomplete. A new request points to it.

### 3. Beads is healthy before work is admitted

The run checks the repository's Beads setup before confirmation, after any Beads configuration change, and after recovery. During normal operation, confirmed claims and closes are fresh evidence that writes work. The checks:
1. **The board.** The resolved project (for example `bd context --json`) is the intended board. That covers a worktree resolving to its main checkout, as well as an explicit `.beads/redirect`.
2. **Effective settings.** Taken together (`bd config show` and git config), they show no contributor routing and no `repos.additional`. Fork initialisation can set routing, an extra repository and an upstream sync remote all at once, so changing the role alone is not enough.
3. **The sync remote.** Any Beads sync remote is the owner's fork, never an upstream remote.
4. **A real write.** A dedicated probe issue is updated and read back through the same write path that claims use. A successful create does not prove that a claim will succeed.

On failure, the run admits no new work and says why in plain words in `status` and gateway health. It offers a one-step fix for the safe cases (setting the role, removing routing or extra repositories, adding a redirect, removing an upstream sync remote), but only when the epic still resolves in the intended board. It never moves Beads data.

### 4. The required set and source identity

At confirmation, the run freezes its required set: issue IDs, criteria and probes. Delivery is measured against this set.

A writer is admitted only after a `claim` action has claimed the issue in the authoritative rig, as the run's actor. An issue claimed by another owner waits, with the owner named. Recovery looks up the run's claimed issues by ID, not through `bd ready`.

Each attempt has an **expected base**: the integration head when the attempt is reserved. Its worktree is a fresh checkout created from that exact SHA. Repository, branch and base are verified immediately before the first write.

### 5. A frozen snapshot behind a permission boundary

At confirmation, the run step copies these into a snapshot under the board's root and records the digest:
- the OpenSpec change;
- the referenced visuals;
- the required set with probes;
- the check commands, read from the base SHA.

Every worker, whatever its provider, works behind the same boundary:
- it can write only its assigned checkout;
- it can read the snapshot but not change it;
- it writes to the board only through the trusted handoff interface;
- it reaches only an allowlist of tools: terminal, file tools, Hermes's own web search and page reading, and the run handoff;
- it holds no credentials and no API keys. Provider sign-in stays outside the worker's tools.

How each provider meets that boundary is Decision 15.

### 6. Provisional handoffs the runner alone controls

Run cards do not call `kanban_complete`. The worker prompt, the recovery prompt and the goal finalizer all direct run cards to the run handoff instead.

**The run handoff.** A worker ends an attempt by requesting a run handoff. Workers do not commit. The request is saved against the attempt before the worker exits, so the dead-worker sweep treats that exit as a pending handoff, not a crash, and queues no retry. After the worker's process exits, the runner commits the checkout's changes, records the commit's SHA on the request, and then moves the card to `review`, stamped as a pending run handoff. If a restart lands after the commit but before the stamp, recovery stamps the recorded SHA once and makes no second commit. The stamp holds:
- a handoff ID;
- the candidate commit the runner made;
- the changed paths;
- per-criterion evidence;
- any discoveries, each with an item ID.

The card's checkout and failure count are preserved.

**The runner alone moves the card.** A stamped run card is excluded from:
- ordinary review selection and slot reservation;
- direct review claims, approval and reopen;
- review notifications.

**Accepted** means it passed verification. The card stays in Review until its commit is integrated and the combined checks pass. Only then does it become Done, so dependants start from code that contains it.

**Rejected** returns it to ready with the reason named. That is one charge, bound to the handoff ID.

A worker can instead end with **blocked on a discovery**.

### 7. Verification runs where the candidate cannot reach

`verify` runs the candidate's checks in a separate execution context with no access to the board, publisher credentials or deployment authority. It:
- checks that the candidate descends from its expected base;
- reports changed paths;
- runs the snapshot's check commands through `agent/verify/handoff.py`, which fails when `git status` cannot be read;
- runs each checkout probe.

Candidate evidence is bound to the candidate SHA, its expected base and the probe digest. A sibling advancing the integration head calls for a fresh combined check, but does not invalidate candidate evidence.

### 8. Integration without moving the branch early

`integrate` works in steps:
1. Build the combined commit in a private worktree.
2. Run the checks and checkout probes on it.
3. Advance the integration ref only if it still points at the expected old SHA (a compare-and-swap update).

During recovery:
- the proposed SHA at the ref counts as success;
- the old SHA means not yet applied;
- any other SHA is held for inspection.

A conflict keeps both commits and reserves one repair card, keyed by the conflicting commits and the expected head.

**Releasing dependants.** Inside the run, an issue counts as satisfied for dependency purposes as soon as its commit is integrated and its checkout criteria pass on the integrated revision. The run step computes readiness from the epic's Beads dependencies plus its own integration records, not from `bd ready`. The issue's run card becomes Done, and the executor's `close` action closes the Beads issue idempotently. A restart between integration and closeout leaves the dependant ready, and the issue is closed exactly once.

In v1, declared scope is a scheduling estimate. Overlap is settled by serialised integration and the combined checks. Changed paths are reported in the evidence.

### 9. Delivery

Permission to publish and deploy is separate from proof of delivery.

**Ready to publish** once all three hold:
- every checkout criterion has accepted evidence on the final combined revision;
- no attempt or integration is outstanding;
- no question blocks a required issue.

Readiness to publish authorises:
1. **Publish.** `publish` pushes that revision to the fork branch and opens or updates the PR.
2. **Deploy**, with a grant. `deploy` puts the revision on the staging target, passing an operation ID. The practice target (`~/Code/hermes-epic-staging`) accepts `--op` and never redeploys a repeated ID. One run holds the staging target from deploy until delivery is complete or abandoned. That includes the wait for any named observation that needs staging.

**Delivered** once:
- **Smoke:** `smoke` has run the staging probes against that SHA;
- **Named observation:** for each criterion that is a named observation, Ryder has confirmed it in chat for that SHA.

A failed smoke leaves delivery open, and the chat is told which revision staging is running. If a required probe needs staging and the goal has no deploy grant, the proposal says so at confirmation, and Ryder chooses: grant a staging deploy, or change the probe.

A required issue closed outside the run without run evidence is not counted. The run asks whether to verify it, re-run it, or drop it from the required set.

### 10. Parked issues and incomplete runs

An issue is parked with its last evidence when its charged attempts run out without progress, or when its elapsed-time cap is reached. Dependants show "waiting on parked <id>". Independent issues continue.

When nothing is outstanding and a required issue is parked, the run becomes `incomplete`. It sends one blocker message with the integrated SHA, the parked issue and the decision needed. It publishes nothing and deploys nothing.

The run keeps its identity. Resolving the blocker, or an explicit scope change, returns it to `active`.

### 11. Parallel by rule, through one admission check

**Start everything ready.** Every tick reserves a writer for every ready required issue, up to the lane cap, unless its declared scope overlaps a running issue. Unscoped issues run alone.

**One admission check.** Every claim path for a run card goes through one shared check: the dispatcher, ordinary ready and review claims, and the CLI. It requires all of these:
- the run is active and not paused;
- Beads is healthy and reconciled;
- the issue's claim is confirmed;
- the scope is free;
- there is real dispatcher capacity.

**What status shows:**
- the current writers;
- the actual reason the next issue waits (lane cap, scope overlap, dependency, owner claim, a named capacity limit, cooldown, paused, or Beads unavailable);
- peak observed overlap.

A free lane with ready work and no reason is logged as a fault.

### 12. Discovered work

Run cards are stamped with trusted run membership, and with `chat_origin`, in the card-creation transaction. Membership refuses `kanban_create` for run cards and their delegated children.

A discovery names what was found, its scope, and either:
- the existing required criterion it affects, with the failing check or observation;
- an existing issue it matches; or
- nothing more, if it is an unrelated follow-up.

Rules:
- **A discovery under an existing criterion** stays under that criterion and its budget. It is filed as a Beads child and blocks the discovering issue. A worker cannot waive a failed criterion.
- **A genuinely new obligation** becomes a question: Ryder decides whether it joins the required set.
- **Anything else** is a follow-up filed under the epic and listed in the receipt.

Filing is idempotent. The discovery ID is `<handoff-id>:<item-id>`. It is recorded before the Beads child is filed, and the child carries it in its external reference. Discoveries are processed before closeout.

### 13. Decomposition

Run membership is checked at decomposer intake and when a decomposition is applied. The block-recurrence route keeps a run card blocked with a question instead of moving it to Triage. Triage outside runs is unchanged.

### 14. The chat is the control surface

**Commands.** `status`, `pause`, `resume`, and answers. `status` shows:
- the current writers and the next issue's waiting reason;
- each running card's time since its last heartbeat and its last verified checkpoint;
- parked and done issues;
- outstanding questions;
- the last receipt.

**Questions.** Each question has a durable ID tied to the run, the issue and the chat.
- A bare answer is accepted only when exactly one question is pending. Otherwise Hermes lists the questions, numbered.
- An answer is consumed once. A redelivered reply does nothing.
- It resumes only its issue.

**Messages.** Every message the run sends has a stable ID and is recorded before delivery is retried, so a restart cannot duplicate or lose it. Hermes sends:
- one message per question;
- one blocker message when an incomplete condition changes;
- one final receipt on delivery: the PR, the deployed revision, the observed results, follow-ups, peak overlap, and elapsed time.

### 15. Worker providers

Hermes is multi-model, and a run is too. The provider is chosen at kickoff, not fixed in code.

**Two lanes.** Providers differ in who runs the tools, and that decides how the boundary is enforced.

- **Host-tools lane.** Hermes runs the agent loop and every tool. The vendor only returns model output. One confined run-worker environment covers this lane:
  - Codex on the ChatGPT subscription (`openai-codex`, `codex_responses`), the owner's default;
  - Claude on the Pro/Max subscription through the `claude-subscription-directsdk-experimental` plugin, which launches the `claude` CLI with no native tools (`--tools ''`) and an MCP helper that rejects every call;
  - Antigravity on its subscription through the `antigravity-subscription-directsdk` plugin, which drives `agy`;
  - local LM Studio and Ollama through the OpenAI chat format.

- **External-agent lane.** The vendor's own agent runs the loop and tools in its own sandbox. In this change that is Antigravity through `agy acp` (Agent Client Protocol), with an Antigravity-only adapter built on the existing Antigravity ACP client. A general-purpose ACP adapter is deferred (hermes-agent-iq5).

**The confined environment is Docker.** Hermes's terminal backend is `local` today, which confines nothing. Hermes file tools already run through the terminal's environment, so a Docker environment confines both. Each attempt gets a fresh container with:
- the checkout mounted writable;
- the snapshot mounted read-only, and the repository's Git metadata read-only so `git status` and `git diff` work;
- no automatic credential mounts, and the board folder not mounted at all.

The provider client runs in the Hermes process on the host, so provider sign-in never enters the container. Kanban checkouts are linked worktrees whose Git metadata lives outside the checkout, which is one more reason the runner, not the worker, makes the commit (Decision 6).

**Only allowlisted tools.** Run workers get the terminal, the file tools, Hermes's own `web_search` and `web_extract`, and the run handoff. Hermes's web tools run in the host Hermes process behind one narrow interface, on both lanes. They behave the same on every provider and are logged by Hermes. The search backend's credentials stay on the host. Extracted pages are cached in a folder for that attempt only, mounted read-only into its container, instead of the shared host cache. Fetched pages are untrusted input, and the worker prompt says so. A page that tells the worker to do something can reach no further than the container. Delegation, `execute_code`, the browser, other MCP servers and provider-hosted tools stay off until each enforces the same limits. That includes the Codex Responses hosted `web_search`, which would replace Hermes's own search on Codex alone.

**Antigravity in the host-tools lane needs more than the plugin's guard.** The plugin stops `agy` when it sees a native tool event, but nothing shows the stop happens before the tool runs. So `agy` itself runs under OS confinement that limits it to the checkout, unless qualification shows a denial that happens before execution.

**Antigravity through ACP.** The adapter starts `agy acp` in the checkout with a prompt file, reads its events, and kills the whole process tree on cancel. It runs `agy` with a private configuration home that is already signed in, gives it one Hermes MCP server offering only the run handoff, `web_search` and `web_extract`, and keeps credential stores out of reach of the agent's tools. An empty private home would hide the cached sign-in, and the catalog plugin's macOS workaround links the owner's Keychains folder. Qualification checks both. The runner makes the commit here too.

**Only qualified routes are offered.** A route is a provider plus model. It is offered at kickoff only after it passes its lane's qualification suite (task 6.2). The record names the route, lane, Hermes adapter version, and the `claude` or `agy` version where one is invoked. Codex through `codex_responses` invokes no vendor CLI, so its record pins the Hermes adapter version. Before admitting work, the run compares installed versions with the record. A mismatch withdraws that route until it is requalified, and status says why.

**Approved routes only.** The run offers only an allowlist of approved subscription routes and local models. Before admitting work, it checks the resolved endpoint, the credential source and that the model is included in the plan. Some Claude models can draw paid extra usage even when signed in with a subscription, so those stay off the allowlist. Worker environments drop vendor API keys.

**Kickoff.** The proposal names a default route, and the owner can override it for any issue. Each attempt records its route, and status shows it per worker. A retry stays on the same route unless the owner changes it. Changing a route after confirmation is a material term.

**Provider outages need evidence.** Hermes's `fallback_providers` does not apply to run workers.
- A **confirmed provider outage** is a recognisable quota, sign-in or vendor error from the route. Codex and Claude expose these errors. ACP reports a missing sign-in at startup. A confirmed outage is free, gets one outage ID, holds that route's cards, and sends one message offering to move them, which goes through confirmation.
- An **ambiguous failure**, such as an ACP turn error that arrives as a generic failure, holds only that attempt for reconciliation, with no automatic retry, no charge and no fallback.

**Antigravity fixes that ship with this change.** The ACP lane carries three open fixes, which land before Antigravity ACP is qualified:
- canonical session resume (hermes-agent-jtg, checkpoint 6d21a9e2dc);
- worker identity and progress in Threads (hermes-agent-2lh, checkpoint 548eb13f5b);
- restart without replay (hermes-agent-oeo, cause not yet found).

The bounded read-only `agy` lane (hermes-agent-7w5) is a separate feature and is not required.

**Order.** The first full proof is Codex on the subscription (chosen by the owner on 2026-12-02). After that, each route passes its boundary and handoff tests before it is offered:
1. Claude and Antigravity in the host-tools lane, after the Claude replay fix (hermes-agent-ejg);
2. Antigravity through ACP;
3. local models, when a loaded model supports tool calls.

## Durability decisions

### 1. Every terminal write is bound to its attempt

Every write that ends, charges, stops or releases an attempt carries the expected attempt ID and claim, and compares them in the same transaction. This covers:
- crash, timeout, iteration exhaustion and stale-claim expiry;
- cancellation;
- the run step's own writes.

A late write from an earlier attempt does nothing.

The record of an attempt's end holds its cause, identity, retry eligibility and accounting effect.

**Confirmed infrastructure interruption.** This needs the attempt's own owner admission, plus a captured restart cause recorded where the owner knows it. A bare `interrupted` row, a dead PID or a nearby restart is not enough. Its metadata is also recorded on the crash and timeout paths.

**Confirmed provider outage.** A recognisable quota, sign-in or vendor error from the attempt's route (Decision 15). It holds that route's cards.

Only these two causes are free. One outage carries one outage ID, which counts once against the run's free-interruption ceiling (default 5).

**Other outcomes.**
- **Transport loss:** the client reconnects to a surviving attempt.
- **Ambiguous outcome:** held for reconciliation, with no automatic retry, charge or fallback.

### 2. Cancellation stays cancelled

Cancelling a run card, including through the dashboard's Terminate, writes a durable stop before the claim is released, and does not reset the failure count. No admission path re-dispatches a stopped card until Ryder resumes it.

### 3. The configured failure limit applies when a card has no override

The crash, timeout and iteration-exhaustion paths pass the configured `kanban.failure_limit`. A card's own `max_retries` keeps winning.

### 4. A finite budget with a real progress test

The goal records explicit per-card limits on turns and runtime, and a per-issue elapsed-time cap across retries. **Progress** means a newly passing acceptance check, or a newly reproduced failure the handoff records. Only charged attempts count, and free interruptions are excluded. Defaults are tuned from acceptance data.

### 5. What workers may do

Workers edit and test in their assigned checkout. The runner makes the commit (Decision 6). Workers do not push, deploy, delete branches, `reset --hard` or `clean -f`. A failed attempt's checkout is preserved, and a retry gets a fresh checkout.

When approval is needed and nobody is attached, the runtime records a `capability` block naming the command in chat. These hard denies always apply: pushing anywhere, force operations, reading credential stores, and the goal's never list.

Everything in this decision is tested through each qualified provider, including its terminal and file tools, the refusal of tools outside the allowlist, and the recovery and finalizer prompts, with an ordinary card as a control. This is part of the qualification suite.

### 6. One writer per worktree

A silent worker's reservation is kept until it and every process it started are confirmed gone.

### 7. Store outages

If Beads or the board is unreadable, or a write's result is unknown, the admission check refuses new run claims, running cards continue, and the run reconciles before acting again. A board outage is detected from gateway health and recorded after recovery.

## Risks / Trade-offs

- **Fixed rules are less flexible than an AI coordinator.** Uncovered cases become questions.
- **Five tables and an executor.** Each table holds one kind of fact with its own identity. The executor runs fixed operations without an agent session.
- **Probes can be weak.** Ryder sees each probe at confirmation, and bug-fix probes are checked against the base when practical.
- **Scope as an estimate can let collisions through.** Serialised integration, the combined checks and keyed repair cards contain them.
- **Several providers widen what must be proven.** The host-tools lane shares one confined environment, so adding a model there is cheap. Each external agent is qualified on its own, and a vendor CLI update removes it until it is requalified.
- **Vendor CLIs change without notice.** Version checks and requalification contain this. A provider outage waits and asks instead of falling back.

## Migration Plan

Durability changes only make accounting more accurate. Runs are opt-in, and boards without runs are unchanged. The Beads health check runs only for repositories a run uses.

Order:
1. A practice run on a disposable repository.
2. Failure cases one at a time.
3. A real overlap test, with timing at widths one and two.
4. One small real epic from Ryder's phone.
5. Overnight runs.

To stop, say `pause`.

## Deferred

- Merging to a fork's `main`. Draft PRs for incomplete runs.
- Hermes deploying itself, with the restart helper owning the whole cycle. The test is a candidate gateway that never starts.
- Several repositories or staging targets per run.
- Metered routes such as OpenRouter. The bounded read-only `agy` lane (hermes-agent-7w5).
- The Codex app server as a worker route. Its sandbox currently makes the board's folder writable.
- A general-purpose ACP adapter. It would split the generic wire layer out of the Antigravity client, offer Hermes's file and terminal methods to the agent, and deny the agent's own write tools through its permission requests. Other ACP agents, such as Gemini CLI, would then need only qualification.
- Muse Code. Its subscription works only through the `muse` CLI, and too much about running it under Hermes is unknown. It would join the external-agent lane later.
- Two attempts on one issue. AI-proposed splitting.
- Automatic growth of the required set. Scope as an enforced boundary.
- Per-stage width forecasts, waiting-time breakdowns and `/workers/active` presentation.
- Beads remote-sync automation. The version-controlled backup of Beads databases is tracked as `personal-n9xv`.
- Android Board and Workflow views of a run.
