## ADDED Requirements

### Requirement: A person starts each run with one bound confirmation

A run SHALL start only after a person confirms Hermes's proposal in a chat. The proposal SHALL state the repository, fork branch, staging target, required issues, the worker route (provider and model) for each issue, each criterion's probe with its expected result and where it runs, the deploy grant, the current width with its limit, and unresolved choices. The confirmation SHALL bind to that exact proposal.

#### Scenario: A one-sentence start
- **WHEN** the owner writes "implement epic X and deploy it to staging" and confirms the proposal
- **THEN** one run is created with the confirmed required set, probes, base SHA, originating chat and deploy grant

#### Scenario: A material term changes
- **WHEN** a material term changes before the confirmation is applied
- **THEN** Hermes asks again, and the earlier confirmation does not start the run

#### Scenario: Nobody starts a run
- **WHEN** an epic's issues become ready and no person has started a run
- **THEN** no run and no run cards exist for that epic

### Requirement: One unfinished run per epic

There SHALL be at most one unfinished run per epic, whether active, paused or incomplete. A request for another run SHALL point to the unfinished one.

#### Scenario: Asking again while incomplete
- **WHEN** a run is incomplete and the owner asks to run the epic again
- **THEN** no second run is created, and the chat is pointed to the existing run

### Requirement: Beads is healthy before work is admitted

Before confirmation, after a Beads configuration change, and after recovery, the run SHALL check that the resolved project is the intended board, that the effective settings show no contributor routing or extra repositories, that any sync remote is the owner's fork, and that a probe issue can be updated and read back. On failure it SHALL admit no new work, report why, and offer a safe fix only if the epic still resolves in the intended board. It SHALL NOT move Beads data.

#### Scenario: Contributor routing
- **WHEN** the repository's Beads setup routes writes to a read-only store
- **THEN** no run card is admitted, status says the Beads store is read-only, and Hermes offers to set the role or add a redirect

#### Scenario: An upstream sync remote
- **WHEN** the Beads sync remote points at an upstream remote
- **THEN** the run refuses to start and offers to remove that remote

#### Scenario: Create works but claims fail
- **WHEN** creating an issue succeeds but updating one fails
- **THEN** the check fails on the probe update, and no run card is admitted

### Requirement: The run step is board-local

The run step SHALL run on each tick and at gateway startup and SHALL read and write only the board database while holding the board lock. Beads reads and claims, fork, PR and staging observations, verification, integration, publication, deployment and smoke checks SHALL run as executor actions outside the lock.

#### Scenario: A slow external read
- **WHEN** a Beads or staging read hangs for several minutes
- **THEN** an unrelated ready card on the same board is still claimed on the next tick

#### Scenario: A long check
- **WHEN** a verify action takes several minutes
- **THEN** an unrelated ready card on the same board is still claimed on the next tick

### Requirement: Action results are accepted only when they still match

A result SHALL be accepted only if its action still matches the run's current state. An unknown or ambiguous outcome SHALL stay pending until an observation settles it. A real external effect SHALL be recorded even if the run was paused while it happened.

#### Scenario: A stale result
- **WHEN** an action finishes after the run's expected head has moved
- **THEN** its result is discarded and the reason recorded

#### Scenario: Staging still shows the old revision
- **WHEN** a deploy's acknowledgement is lost and staging still reports the old revision on the first recovery tick
- **THEN** the deploy stays pending and is not repeated under a new operation ID

#### Scenario: A deploy succeeded but was not recorded
- **WHEN** staging accepted a deploy and the gateway died before recording it
- **THEN** a later observation records success, and the deploy is not repeated

### Requirement: Work starts from the right code and the right owner

A writer SHALL be admitted only after the run has claimed the issue in the authoritative Beads rig. An issue claimed by another owner SHALL wait, with the owner named. Recovery SHALL find the run's claimed issues by ID. Each attempt SHALL get a fresh checkout from its expected base, with repository, branch and base verified before the first write.

#### Scenario: A dependent issue starts
- **WHEN** issue B becomes ready after issue A has been integrated
- **THEN** B's checkout starts from an integration revision that contains A

#### Scenario: Someone else owns the issue
- **WHEN** a required issue is claimed by another actor
- **THEN** no writer starts for it, and status names the owner

### Requirement: Workers work from a frozen snapshot behind a permission boundary

At confirmation, the run SHALL freeze a snapshot of the OpenSpec change, referenced visuals, the required set with probes, and check commands from the base SHA, and SHALL record its digest. Whatever its provider, a worker SHALL be able to write only its checkout, SHALL see the snapshot read-only, and SHALL write to the board only through the trusted handoff interface.

#### Scenario: The spec is untracked
- **WHEN** the OpenSpec change exists only as untracked files at run start
- **THEN** every worker can read it from the snapshot

#### Scenario: A worker tries to change the evidence
- **WHEN** a worker's shell tries to write to the board folder or the snapshot
- **THEN** the write fails, and the recorded digest still validates

### Requirement: Handoffs are provisional and runner-controlled

Run cards SHALL hand off by moving to review with a stamped pending run handoff, keeping their checkout and failure count. Stamped run cards SHALL be excluded from ordinary review selection, slot reservation, direct claims, approval, reopen and review notifications. A rejection SHALL return the card to ready as one charge bound to the handoff ID.

#### Scenario: Review dispatch is enabled
- **WHEN** ordinary review dispatch is on and a run card enters review
- **THEN** no reviewer attempt starts for it and no review notification is sent, while an ordinary review card is dispatched as before

#### Scenario: Two bad handoffs
- **WHEN** an issue's handoff is rejected twice in a row without progress
- **THEN** two charges are counted, and the issue parks when its budget is exhausted

### Requirement: Done means integrated

An accepted run card SHALL stay in review until its commit is in the integration branch and the combined checks pass. Only then SHALL the run treat the issue as satisfied, computing readiness from Beads dependencies plus its own integration records. It SHALL then mark the card done and close the Beads issue idempotently.

#### Scenario: Accepted but not integrated
- **WHEN** a candidate passes verification but is not yet integrated
- **THEN** the card stays in review, and no dependant becomes ready

#### Scenario: A restart between integration and closeout
- **WHEN** issue A is integrated and the gateway restarts before A's Beads issue is closed
- **THEN** dependant B becomes ready, and A's Beads issue is closed exactly once

### Requirement: Verification runs where the candidate cannot reach

Candidate checks SHALL run in a separate execution context without access to the board, publisher credentials or deployment authority. Verification SHALL check ancestry from the expected base, report changed paths, run the snapshot's checks and checkout probes, and fail when `git status` is unreadable. Evidence SHALL be bound to the candidate SHA, its expected base and the probe digest.

#### Scenario: A candidate looks for credentials
- **WHEN** a candidate's test reads environment variables or tries to reach the board
- **THEN** no publisher or deployment credential is present and the board is unreachable

#### Scenario: Checks fail in a clean context
- **WHEN** a handoff's checks fail
- **THEN** the card returns to ready with the failing check named

### Requirement: Integration moves the branch only after it passes

The run SHALL build each combined commit privately, run the checks and checkout probes on it, and advance the integration ref only if the ref still holds the expected old SHA. In recovery, the proposed SHA SHALL count as success, the old SHA as not applied, and any other SHA SHALL be held for inspection. A conflict SHALL keep both commits and create one repair card keyed by the conflicting commits and expected head.

#### Scenario: Combined checks fail
- **WHEN** a combined commit fails a check
- **THEN** the integration ref does not move, and the failure is recorded

#### Scenario: A crash after the ref moved
- **WHEN** the gateway dies after the ref advanced but before the result was recorded
- **THEN** recovery sees the proposed SHA and records success without merging again

#### Scenario: A repeated conflict
- **WHEN** the same conflict is seen on several ticks
- **THEN** exactly one repair card exists for it

### Requirement: Delivery is measured against the confirmed required set

Publication and a granted deploy SHALL be authorised when every checkout criterion has accepted evidence on the final combined revision, no attempt or integration is outstanding, and no question blocks a required issue. Delivery SHALL be complete only when staging probes and named observations confirm that SHA. Follow-ups SHALL NOT block. A required issue closed outside the run without run evidence SHALL NOT count, and the run SHALL ask how to treat it.

#### Scenario: An open follow-up
- **WHEN** every required criterion is met and a follow-up remains open
- **THEN** delivery proceeds, and the receipt lists the follow-up

#### Scenario: A requirement closed elsewhere
- **WHEN** a required issue is closed by someone else and its change is not on the integration branch
- **THEN** the run does not deliver and asks whether to verify, re-run or drop it

### Requirement: Granted delivery goes to staging and is observed

Once authorised, the run SHALL publish the exact revision and open or update the PR on the owner's fork. With a deploy grant, it SHALL deploy that revision with an operation ID, run the staging probes, and collect any named observation. One run SHALL hold the staging target until delivery is complete or abandoned. A failed smoke SHALL leave delivery open and name the revision staging runs. A staging probe without a deploy grant SHALL be raised at confirmation.

#### Scenario: Deployment is not granted
- **WHEN** publication is authorised and the goal has no deploy grant and no staging probe
- **THEN** the run ends at an open PR, and the receipt asks whether to deploy

#### Scenario: A staging probe without a grant
- **WHEN** a proposed criterion needs a staging probe and the goal has no deploy grant
- **THEN** the proposal asks the owner to grant a staging deploy or change the probe before confirmation

#### Scenario: The staging smoke fails
- **WHEN** the probes fail on staging
- **THEN** delivery stays open, and the chat is told the revision staging is running

### Requirement: A parked requirement blocks delivery

An issue SHALL be parked with its last evidence when its charged attempts run out without progress or its elapsed-time cap is reached, and independent issues SHALL continue. When nothing is outstanding and a required issue is parked, the run SHALL become incomplete, send one blocker message, and publish and deploy nothing. It SHALL keep its identity and return to active when the blocker is resolved or scope changes.

#### Scenario: A required issue is parked with deploy granted
- **WHEN** every other required issue is integrated, one is parked, and deployment is granted
- **THEN** nothing is published or deployed, and one blocker message names the parked issue and the decision needed

#### Scenario: A dependent waits on a parked issue
- **WHEN** issue B depends on parked issue A
- **THEN** status shows B as "waiting on parked A"

### Requirement: Independent issues run in parallel through one admission check

Every tick SHALL reserve a writer for every ready required issue, up to the lane cap, unless its declared scope overlaps a running issue. Unscoped issues SHALL run alone. Every claim path for a run card SHALL pass one admission check requiring an active unpaused run, healthy Beads, a confirmed claim, free scope and real dispatcher capacity.

#### Scenario: Two independent issues are ready
- **WHEN** two ready issues have non-overlapping scope and capacity allows two workers
- **THEN** both are admitted on the same tick

#### Scenario: A direct claim while paused
- **WHEN** a run is paused and a run card is claimed through the CLI or ordinary dispatch
- **THEN** the admission check refuses it

### Requirement: Status shows what limits parallelism

Status SHALL show the current writers, the actual reason the next issue waits, and peak observed overlap. A free lane with ready work and no reason SHALL be logged as a fault.

#### Scenario: A capacity limit
- **WHEN** a host or profile limit stops a second worker
- **THEN** status names that limit as the reason, and no fault is logged

### Requirement: Workers report discoveries instead of creating cards

Run cards SHALL carry trusted run membership and `chat_origin`, written in the card-creation transaction. Run cards and their delegated children SHALL NOT create cards. The worker prompt, recovery prompt and goal finalizer SHALL direct run cards to the run handoff.

#### Scenario: A worker tries to create a card
- **WHEN** a run card or its delegated child calls `kanban_create`
- **THEN** the call is refused with a pointer to the handoff

#### Scenario: The recovery prompt
- **WHEN** a run card's turn is recovered
- **THEN** the recovery prompt directs it to the run handoff, not to `kanban_complete`

### Requirement: Discoveries stay within the confirmed scope

A discovery under an existing required criterion SHALL stay under that criterion and its budget, be filed as a Beads child, and block the discovering issue. A genuinely new obligation SHALL become a question. Any other discovery SHALL be a follow-up. The discovery ID `<handoff-id>:<item-id>` SHALL be recorded before filing and carried in the child's external reference.

#### Scenario: A regression under an existing criterion
- **WHEN** a worker reports a failing check under an existing criterion
- **THEN** a Beads child is filed under that criterion, the discovering issue depends on it, and no new budget is created

#### Scenario: A new obligation
- **WHEN** a worker reports something the confirmed criteria do not cover but that seems required
- **THEN** the owner is asked whether to add it to the required set

#### Scenario: The process dies after filing
- **WHEN** the gateway stops after the Beads child is filed but before the run records it
- **THEN** the next tick finds the child by discovery ID and files nothing new

### Requirement: Run cards never reach the decomposer

Run membership SHALL be checked at decomposer intake and when a decomposition is applied. A run card reaching the block-recurrence limit SHALL stay blocked with a question instead of moving to Triage. Triage outside runs SHALL behave as before.

#### Scenario: The same block twice
- **WHEN** a run card blocks for the same reason after being unblocked
- **THEN** it stays blocked, the question appears in chat, and no decomposed cards appear

### Requirement: The originating chat controls the run

In the originating chat, `status` SHALL show the current writers, the next waiting reason, each running card's heartbeat age and last verified checkpoint, parked and done issues, outstanding questions, and the last receipt. `pause` SHALL stop new admissions by every path, and `resume` SHALL restart them. Run cards SHALL appear in that chat's Threads.

#### Scenario: Pause stops every path
- **WHEN** the owner says `pause` while a run card waits to be claimed
- **THEN** no path admits it until `resume`

### Requirement: Questions and messages are durable and consumed once

Each question SHALL have a durable ID tied to its run, issue and chat. A bare answer SHALL be accepted only when exactly one question is pending, SHALL be consumed once, and SHALL resume only its issue. Every run message SHALL have a stable ID recorded before delivery is retried.

#### Scenario: Two questions pending
- **WHEN** two questions are pending and the owner replies "yes"
- **THEN** Hermes lists both, numbered, and asks which one the answer is for

#### Scenario: A replayed answer
- **WHEN** the same answer is delivered twice
- **THEN** it is applied once

#### Scenario: Reconnecting after a disconnect
- **WHEN** the phone reconnects after two questions arrived and the owner answers the older one
- **THEN** exactly that question's issue resumes

#### Scenario: Restart during message delivery
- **WHEN** the gateway restarts between delivering a message and recording the acknowledgement
- **THEN** the owner sees the message once

### Requirement: One receipt per delivery

A delivered run SHALL send one receipt with the PR, the deployed revision, observed results, follow-ups, peak overlap and elapsed time. An incomplete run SHALL send one blocker message each time its blocking condition changes.

#### Scenario: A run is delivered
- **WHEN** a run is delivered
- **THEN** exactly one receipt arrives in the originating chat
