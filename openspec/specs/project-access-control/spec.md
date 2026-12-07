# project-access-control Specification

## Purpose

Defines point-of-access tool, execution-backend, and worker confinement to approved session project roots and private scratch, together with owner-only blocking consent decisions and atomic scope transitions.

## Requirements

### Requirement: Enforce scope before data access or effects
The gateway and execution backend SHALL confine reads, listings, searches, writes, Git, context loading, attachments and general-purpose execution to the approved project resources and session-private scratch. They SHALL check effective resource identity and access mode at use. A tool, connector or executor whose confinement cannot be verified SHALL be unavailable for that access. An owner-facing picker MAY display catalog metadata independently.

#### Scenario: A VoiceBar parent requests a foreign file
- **WHEN** a VoiceBar chat requests a file, directory search, project-specific context or host operation in Hermes Material
- **THEN** the request pauses before any foreign filename, file contents, side effect or derived result reaches the agent

#### Scenario: An execution route cannot confine the requested operation
- **WHEN** a shell, code runner, browser file bridge or connector cannot confine its access to the authorized resources
- **THEN** that operation is withheld, including on remote backends, and the client can report why

#### Scenario: The effective resource changes
- **WHEN** a path or alias resolves to a foreign project at open time, or an in-project Git worktree request would place files outside its owning repository
- **THEN** the backend withholds the access or rejects the placement before reading or writing foreign resources

### Requirement: Owner-only guarded decision
A first repository access from unscoped state or an access beyond the current project SHALL require an explicit authenticated owner decision before execution. The native Android card, or trusted desktop/TUI equivalent, SHALL name the current scope, destination, actor, operation and effect. It SHALL offer only applicable decisions. Generic approvals, smart approval, YOLO, allowlists, prompt text, model-generated UI and model-callable project tools SHALL NOT grant scope.

#### Scenario: Deny or grant a single operation
- **WHEN** a user denies a foreign read, or chooses Allow once for that exact read
- **THEN** denial produces a typed denial without foreign data, and a one-time grant permits only the approved operation, leaves the session's project unchanged, and cannot be reused to authorize another call

#### Scenario: Quick Chat needs one repository file
- **WHEN** the owner grants a single identified read from a Quick Chat
- **THEN** it may read that resource once and remains projectless after the operation

#### Scenario: An automated approval path is enabled
- **WHEN** an agent or child asks to switch using a model tool, with smart approval, YOLO or a permissive allowlist enabled
- **THEN** the same owner decision is required and a claimed approval in model or tool output cannot settle the request

#### Scenario: Reconnect or simultaneous responses
- **WHEN** the owner disconnects before answering, or two devices respond to the same request
- **THEN** no pending operation runs on disconnect, only the first valid response for the current session, operation and revision settles it, and expired, stale, foreign or replayed responses never execute it again

### Requirement: Scope inheritance and transitions
Workers, their processes, tool calls, retries and completion callbacks SHALL inherit no more authority than their parent. A child's requested expansion SHALL route to the parent's owner. A confirmed bind or switch SHALL atomically update the canonical session and revision and record a visible transcript event. The next turn SHALL use the new scope. The system SHALL fence outstanding work across revision changes.

#### Scenario: Three background workers are given an absolute foreign path
- **WHEN** the parent dispatches workers with a target outside the approved project
- **THEN** no worker gains access from the task text or parent fan-out authorization, and the owner's decision identifies the child and the requested operation

#### Scenario: A user moves a live chat
- **WHEN** the owner confirms a move while a turn or worker is active
- **THEN** the server quiesces or fences old work, acknowledges the new revision and transcript event on the same stored session, refreshes the header, and prevents old events, retries or grants from regaining access or injecting results into the new turn
