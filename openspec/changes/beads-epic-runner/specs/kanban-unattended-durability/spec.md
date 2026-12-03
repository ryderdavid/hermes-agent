## ADDED Requirements

### Requirement: Terminal writes are bound to their attempt

Every write that ends, charges, stops or releases a run-card attempt SHALL carry the expected attempt ID and claim and compare them in the same transaction. This SHALL cover crash, timeout, iteration exhaustion, stale-claim expiry and cancellation. A write from an earlier attempt SHALL have no effect.

#### Scenario: A late finalizer
- **WHEN** attempt A's iteration finalizer arrives after attempt B has started
- **THEN** B's failure count, claim and status are unchanged

#### Scenario: A late Terminate
- **WHEN** a Terminate aimed at attempt A arrives after attempt B has started
- **THEN** B keeps running

### Requirement: Only confirmed restarts and provider outages are free

An attempt's end SHALL be recorded with its cause, identity, retry eligibility and accounting effect. A confirmed infrastructure interruption SHALL require the attempt's own owner admission and a captured restart cause. A bare interrupted row, a dead PID or a nearby restart SHALL NOT suffice. This cause and a confirmed provider outage SHALL be the only free causes. One outage SHALL carry one outage ID and count once against the run's ceiling.

#### Scenario: A restart with prior failures
- **WHEN** a card with one prior failure is interrupted by a captured restart of its own admission
- **THEN** its failure count stays at one

#### Scenario: A crash near a restart
- **WHEN** a worker crashes for its own reasons near an unrelated restart
- **THEN** it is charged as a worker failure

#### Scenario: One outage, several lanes
- **WHEN** one restart interrupts three running cards
- **THEN** the run's free-interruption count rises by one

### Requirement: A provider outage is free only with evidence

A confirmed provider outage SHALL require a recognisable quota, sign-in or vendor error from the attempt's route. An unrecognised failure SHALL hold only that attempt for reconciliation, with no automatic retry, charge or fallback.

#### Scenario: A confirmed provider outage
- **WHEN** an attempt ends with a recognised subscription quota error
- **THEN** it is not charged, and it carries the outage ID shared by every card held on that route

#### Scenario: An unrecognised provider error
- **WHEN** an attempt ends with a generic error that matches no known quota, sign-in or vendor error
- **THEN** only that attempt is held for reconciliation, and it is neither retried, charged nor moved to another provider

### Requirement: Ambiguous outcomes are held

Transport loss SHALL reconnect to a surviving attempt. An outcome that cannot be read SHALL be held for reconciliation rather than charged or retried.

#### Scenario: A dropped connection
- **WHEN** a worker client loses its connection and the attempt survives
- **THEN** the client reconnects to the same attempt

### Requirement: Cancellation stays cancelled

Cancelling a run card, including through the dashboard's Terminate, SHALL write a durable stop before the claim is released and SHALL NOT reset the failure count. No admission path SHALL re-dispatch a stopped card until the owner resumes it.

#### Scenario: Terminate a run card
- **WHEN** the owner terminates a running run card
- **THEN** it does not run again until resumed, and its failure count is unchanged

#### Scenario: Cancellation during a restart
- **WHEN** a cancellation and a gateway restart happen together
- **THEN** the card stays stopped

### Requirement: The configured failure limit applies when a card has no override

Crash, timeout and iteration-exhaustion accounting SHALL use the card's `max_retries` when set, else the configured `kanban.failure_limit`.

#### Scenario: A non-default global limit
- **WHEN** `kanban.failure_limit` is 4, a card has no override, and it crashes, times out or exhausts its budget for the second time
- **THEN** it is retried, not blocked

#### Scenario: The card override wins
- **WHEN** a card has `max_retries` 1 and `kanban.failure_limit` is 4
- **THEN** its first crash blocks it

### Requirement: A finite budget with a real progress test

Run cards SHALL use explicit per-card turn and runtime limits and a per-issue elapsed-time cap. Progress SHALL mean a newly passing acceptance check or a newly reproduced failure recorded in the handoff. Only charged attempts SHALL count toward parking.

#### Scenario: Commits without progress
- **WHEN** attempts produce commits but no newly passing check or reproduced failure
- **THEN** they count as attempts without progress

#### Scenario: Free interruptions
- **WHEN** attempts are interrupted by confirmed restarts
- **THEN** they do not count toward parking

### Requirement: Workers cannot run destructive or publishing commands

Run-card workers SHALL be limited to editing and testing in their assigned checkout; the runner makes the commit. Pushing, deploying, branch deletion, `reset --hard`, `clean -f`, force operations, reading credential stores, and the goal's never list SHALL be denied. When approval is needed with nobody attached, the runtime SHALL record a `capability` block naming the command in chat. A failed checkout SHALL be preserved, and a retry SHALL use a fresh checkout.

#### Scenario: Through a delegated tool
- **WHEN** a run-card worker runs `git clean -f` through its terminal or a delegated tool
- **THEN** it is denied, and an ordinary card's behaviour is unchanged

#### Scenario: An unlisted command in goal mode
- **WHEN** a goal-mode run-card worker requests a command that needs approval
- **THEN** the card blocks with kind `capability`, and the command is named in chat

### Requirement: One writer per worktree

A silent worker's reservation SHALL be kept until it and every process it started are confirmed gone.

#### Scenario: Reclaimed while alive
- **WHEN** a card is reclaimed while its previous worker or a child process still runs
- **THEN** no new attempt starts until those processes are gone

### Requirement: A store outage stops new work, not progress

If Beads or the board cannot be read, or a write's result is unknown, the admission check SHALL refuse new run claims, running cards SHALL continue, and the run SHALL reconcile before acting again. A board outage SHALL be detected from gateway health and recorded after recovery.

#### Scenario: Beads is unavailable
- **WHEN** Beads cannot be read
- **THEN** no new run card is admitted, running cards continue, and status says Beads is unavailable
