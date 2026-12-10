# session-project-scope Specification

## Purpose

Defines durable server-owned project scope, monotonic scope revisions, checked client admission, projectless Quick Chats with private scratch, and profile-scoped project discovery policy across Hermes gateway and clients.

## Requirements

### Requirement: Authoritative session scope
The gateway SHALL persist a bound project and its server-resolved roots, or an explicit unscoped state, per profile and canonical session. It SHALL maintain a monotonic scope revision. A client SHALL obtain the same scope on create, open, resume, session info and confirmed move. Process cwd, discovery folders and the global active project SHALL confer no authority.

#### Scenario: Two concurrent first binds for one draft
- **WHEN** an Android picker and a send need a server session for the same project draft at the same endpoint and profile
- **THEN** they converge on one stored ID and revision acknowledged for that project, or surface a conflict before either action performs project work

#### Scenario: A historical session has only a working directory
- **WHEN** a client resumes a legacy session without trustworthy evidence of owner-selected scope
- **THEN** it retains its transcript, starts unscoped and asks before repository access

#### Scenario: Desktop or TUI explicitly selects a project context
- **WHEN** the owner deliberately selects a registered project's folder in either client
- **THEN** the server resolves the selection in that profile and confirms its project ID and revision, even if the launch cwd or another client's active project differs

### Requirement: Project-aware client admission
Clients SHALL retain project intent across a mobile draft's binding to a stored session, reconnect and process restart. The gateway SHALL verify the expected binding and revision before prompt admission, attachment ingestion or worker dispatch. A mismatch or incapable transport SHALL preserve pending user input and surface an actionable failure. A cached response or a mobile ID alone SHALL NOT prove a binding.

#### Scenario: Open or dismiss the model picker before Send
- **WHEN** a user starts a VoiceBar chat, opens the model picker, dismisses it or selects a model, then sends “audit the app”
- **THEN** profile-only reads may complete without creating a session, every creation carries the selected scope, and the first admitted turn and confirmed header identify VoiceBar on the same stored ID

#### Scenario: An attachment or retry encounters a stale binding
- **WHEN** a pre-send attachment, reconnect, or retry observes a different project or revision for the draft
- **THEN** the client retains the text and attachments, shows the conflict, and sends no attachment contents, inference request or worker job through that binding

#### Scenario: Gateway lacks the scope contract
- **WHEN** an Android project chat connects to a gateway that cannot attest to scope or enforce a project action
- **THEN** Android explains the incompatibility, retains the draft and does not fall back to an unrestricted send

#### Scenario: Force-close after the first send
- **WHEN** the phone app is force-closed and the same chat is reopened
- **THEN** the header resolves the acknowledged project from the canonical session and the next turn reaches the same project

### Requirement: Projectless Quick Chats and project discovery
A Quick Chat SHALL support ordinary conversation with no project prompt. It SHALL allocate session-private scratch on demand for file work and retain access across turns and reconnects. Scratch SHALL stay outside the project catalog. Discovery settings SHALL apply to the owner's picker only. The UI SHALL support editing the gateway profile's discovery roots and keep deliberate project binding separate from discovery.

#### Scenario: The user attaches a file in Quick Chat
- **WHEN** a user starts a text-only Quick Chat, later attaches a CSV, generates a chart and reconnects
- **THEN** the first exchange needs no scratch, the chart and CSV are available to that chat after reconnect, the header remains projectless and another session cannot read its scratch

#### Scenario: An unassigned chat is asked to audit “the app”
- **WHEN** the chat would need a repository and the profile's Project folders include a parent such as `~/Code`
- **THEN** the user can select a project or cancel before repository enumeration by the agent, repository reads or project-worker dispatch

#### Scenario: An archived Quick Chat contains user-visible artifacts
- **WHEN** the existing auto-archive policy archives the chat or cleanup restarts during artifact retention
- **THEN** the transcript and promised artifacts remain recoverable, no active job loses its scratch, and cleanup can retry safely
