# Spec Delta

## Purpose

Shows external-runtime workers, starting with Antigravity ACP workers, in the existing Threads surfaces. Each worker carries its real runtime identity and truthful state, follow-ups stay in the same session, and controls appear only where the runtime supports them. Wire additions are additive, so existing Android builds keep working.

## ADDED Requirements

### Requirement: Workers appear in the existing roster
An external-runtime worker SHALL appear in `subagent.list` and the `subagent.*` events of its owning conversation like any background thread, with a `subagent_id` that stays the same across follow-ups. This SHALL hold on both the legacy JSON-RPC surface and the gateway session-authority surface.

#### Scenario: Worker listed on spawn
- **WHEN** an Antigravity worker is dispatched in a chat
- **THEN** `subagent.list` for that chat returns a row with its `subagent_id`, `goal`, `delegation_id` and `status`, and `subagent.spawn_requested` / `subagent.start` events fire as for other threads

#### Scenario: Same rows on the session-authority surface
- **WHEN** a client attached through `hermes gateway run` lists the chat's threads
- **THEN** the worker row carries the same fields as on the legacy surface

### Requirement: Real runtime identity on roster rows
Every external-worker row SHALL carry a `runtime` object: runtime kind, agent name and version, ACP session id, and model and effort, each with its source (`explicit`, `route_default`, `antigravity_default`) and confirmation state. The row's `model` SHALL be the server-reported model, never a Hermes placeholder.

#### Scenario: Identity after selection
- **WHEN** a worker has selected and confirmed its model and effort
- **THEN** its row's `runtime` reports them with source and confirmation state, and `model` is the server-reported model id

#### Scenario: Identity before handshake
- **WHEN** the worker is still starting and has no confirmed model
- **THEN** `runtime.model` is absent and `worker_state` is `starting`; no guessed model is shown

### Requirement: Truthful worker state
Every external-worker row SHALL carry `worker_state`, one of `unavailable`, `starting`, `active`, `waiting`, `idle` or `terminal`, derived only from observed runtime events. `status` SHALL keep its existing values, and terminal rows SHALL carry a terminal reason.

#### Scenario: Waiting on a permission
- **WHEN** the worker has an open permission request
- **THEN** `worker_state` is `waiting`, `status` is `running`, and the request is listed for the owning session

#### Scenario: Idle between turns
- **WHEN** a worker turn has completed and its ACP session is still open within the idle limit
- **THEN** the row shows `worker_state` `idle` and `status` `completed`, and the row is removed when the session closes

#### Scenario: Unavailable runtime
- **WHEN** a worker cannot start because the runtime is unavailable
- **THEN** no running row is shown, the task result is an error with the cause, and any row that was emitted ends `terminal` with status `error`

### Requirement: Activity streaming into the thread
The system SHALL project the worker's streamed ACP updates into the thread: agent messages, thoughts, tool calls with their status, and plans. They become `subagent.*` progress events and child transcript rows, readable through `subagent.tail` and `session.transcript`.

#### Scenario: Tool call activity
- **WHEN** the worker reports a tool call and later its completion
- **THEN** the thread's `tool_count` and `last_tool` update and the call appears as a tool row in the child transcript

#### Scenario: Final message
- **WHEN** a worker turn ends
- **THEN** its last agent message is the thread's completion summary in the existing completion turn, with a `threads` entry for the worker

### Requirement: Same-session follow-up
`subagent.continue` on an idle external worker SHALL send the text as a new prompt into the same ACP session, without replaying history into a new session. Once the session has ended, continue SHALL be refused with the reason.

#### Scenario: Follow-up while idle
- **WHEN** the user continues an idle Antigravity worker
- **THEN** the result is `dispatched`, the prompt goes to the same ACP session id, and the thread keeps its `subagent_id`

#### Scenario: Follow-up after the session ended
- **WHEN** the user continues a worker whose ACP session closed (idle limit passed, stop, or Hermes restart)
- **THEN** the result is `rejected` with an error saying the worker session ended, and no new session or replay is started

### Requirement: Capability-aware steering
An external worker SHALL report `accepting_steer` true only when steering has been verified for the installed runtime version. Otherwise a steer SHALL be refused with a reason pointing to follow-up after the turn, and the system SHALL NOT claim a mid-turn change it cannot perform.

#### Scenario: Steering not verified
- **WHEN** `subagent.steer` targets a worker whose runtime version has no verified steering
- **THEN** the steer is rejected with a reason and the row's `accepting_steer` is false

#### Scenario: No mid-turn reconfiguration
- **WHEN** a request tries to change a running worker's model or effort
- **THEN** it is refused; model and effort stay fixed for the life of the worker session

### Requirement: Stop through existing controls
`subagent.interrupt`, `/stop`, and session close or reset SHALL stop an external worker through the runtime's cancellation. The thread SHALL end `interrupted`, and an open approval or question SHALL close as cancelled.

#### Scenario: Interrupt from Threads
- **WHEN** the owning client calls `subagent.interrupt` for a running worker
- **THEN** the worker is cancelled, any open approval request is withdrawn with `request.cancel`, and the thread ends `interrupted`

### Requirement: Thread approvals for worker permissions
A worker's ACP permission request SHALL be raised as the owning session's existing `approval` server request, with `subagent_id` and `goal`. Its `choices` SHALL be limited to `once` and `deny`, and it SHALL be replayed in `open_requests` until answered or withdrawn.

#### Scenario: Approval attributed and narrowed
- **WHEN** a worker asks permission to run a command
- **THEN** the owning session receives an `approval` request carrying `subagent_id`, `goal`, the command or tool description, and `choices` `["once", "deny"]`

#### Scenario: Reconnect replays open approval
- **WHEN** the client reconnects while a worker approval is open
- **THEN** `open_requests` contains it with the same params

### Requirement: Additive wire contract
New fields SHALL be optional additions, and `status` SHALL keep its existing vocabulary. `session.info.capabilities` SHALL include `threads.external_workers` where external-worker fields may appear. Typed contracts and generated client types SHALL be updated together.

#### Scenario: Older client ignores new fields
- **WHEN** a client that does not know `runtime`, `worker_state` or `threads.external_workers` lists threads
- **THEN** every field it already reads keeps its meaning and value range, and it can still steer, stop and continue as before

### Requirement: Reconnect and restart behaviour
After a client reconnect, `subagent.list` SHALL be the source of truth for live workers and their state. After a Hermes restart, workers from the previous process SHALL NOT be shown as live, and their unfinished units SHALL report as interrupted.

#### Scenario: Gateway restart
- **WHEN** Hermes restarts while a worker was running
- **THEN** after restart the worker is not listed as live, its completion reports `interrupted`, and continuing it is rejected

### Requirement: Android acceptance check
A release containing external workers SHALL be checked on Android Threads: roster row with model and effort provenance, live state transitions, follow-up, stop and a worker approval. A gap that blocks one of these checks SHALL block acceptance until the client support ships. A gap SHALL NOT be reported as working.

#### Scenario: Android check passes unchanged
- **WHEN** the live smoke runs with the Android app attached and every check works with the current app
- **THEN** the release notes record each check as passing with the app version used

#### Scenario: Android gap blocks acceptance
- **WHEN** a check fails because the app cannot render or control something the gateway provides
- **THEN** the gap is filed against `hermes-android` with the wire fields involved, and the change is not accepted until a compatible app build passes the check
