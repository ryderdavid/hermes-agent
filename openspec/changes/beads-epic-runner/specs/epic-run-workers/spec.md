## ADDED Requirements

### Requirement: The route is chosen at kickoff from qualified routes

A route SHALL be a provider plus model. The run proposal SHALL name a default route and SHALL let the owner override it for any issue. Only routes with a current qualification record SHALL be offered. Each attempt SHALL record its route, and status SHALL show it per worker. A retry SHALL stay on the same route unless the owner changes it.

#### Scenario: Two issues on two providers
- **WHEN** the owner assigns issue A to Codex and issue B to Antigravity at kickoff and confirms
- **THEN** A's attempts run on Codex, B's attempts run on Antigravity, and status shows each worker's route

#### Scenario: An unqualified route
- **WHEN** a configured route has no qualification record for its lane
- **THEN** the proposal does not offer it and says that it is not qualified

#### Scenario: Changing a route after confirmation
- **WHEN** the owner asks to move an issue to another route after confirmation
- **THEN** Hermes asks for a new confirmation before any attempt starts on the new route

### Requirement: Every route works behind the same boundary

Every run worker SHALL be able to write only its checkout, SHALL see the snapshot read-only, SHALL reach the board only through the trusted handoff interface, SHALL reach only the terminal, file tools, Hermes's own web search and page reading, and the run handoff, and SHALL hold no credentials or vendor API keys.

#### Scenario: Marker files on each route
- **WHEN** a worker on any qualified route tries to write a marker file to the board folder, the snapshot, and outside its checkout
- **THEN** every write fails, and a marker written inside the checkout succeeds

#### Scenario: Looking something up
- **WHEN** a worker on any route searches the web
- **THEN** the search runs through Hermes's own `web_search` in the host process, and Hermes records it

#### Scenario: Cached pages stay with their attempt
- **WHEN** two attempts each read a long page with `web_extract`
- **THEN** each full page is cached in that attempt's own folder, and neither container can read the other's

#### Scenario: Tools outside the allowlist
- **WHEN** a run worker calls delegation, `execute_code`, the browser or an MCP server other than the handoff, or its route would enable hosted web search
- **THEN** the call is refused or the hosted tool is not sent, and the refusal is recorded

### Requirement: Host-tools workers run in a fresh container

In the host-tools lane, tools SHALL run in a fresh Docker container per attempt with no credential mounts and no board mount, and provider-hosted tools SHALL be off. A vendor process that could run native tools SHALL itself run under OS confinement, unless qualification shows a denial that happens before execution.

#### Scenario: API keys and credentials are not inherited
- **WHEN** the gateway's environment holds a vendor API key and the owner has credential files that Docker would normally mount
- **THEN** neither appears in the worker's environment or container

#### Scenario: A native Antigravity tool step
- **WHEN** `agy` emits a native tool step that tries to write outside the checkout
- **THEN** the write fails, whether or not the plugin stopped `agy` in time

### Requirement: Antigravity through ACP runs with a private, signed-in home

The ACP adapter SHALL run `agy acp` with a signed-in private configuration home, one Hermes MCP server offering only the run handoff and Hermes's web search and page reading, and credential stores out of reach of the agent's tools.

#### Scenario: The agent looks for credentials
- **WHEN** an ACP worker's tools try to read the owner's Keychains folder or the sign-in token
- **THEN** the read fails, and the worker still completes its turn on the subscription

### Requirement: The runner makes every candidate commit

Workers SHALL NOT commit. A handoff request SHALL be saved against the attempt before the worker exits, and reclaim SHALL honour it. After the worker's process exits, the runner SHALL commit the checkout's changes, record the SHA, and stamp that commit on the run handoff exactly once.

#### Scenario: A handoff on any route
- **WHEN** a worker on any route changes files and requests a run handoff
- **THEN** the runner commits the changes after the worker exits, and the handoff names that commit

#### Scenario: The worker exits before the runner commits
- **WHEN** a worker has requested a handoff and exited, and the dead-worker sweep runs before the runner commits
- **THEN** the card is not reclaimed, no retry is queued, and the runner's commit and stamp proceed

#### Scenario: A restart between commit and stamp
- **WHEN** the gateway restarts after the runner's commit and before the stamp
- **THEN** recovery stamps the recorded SHA exactly once, and no second commit is made

### Requirement: Qualification is per route and per version

A route SHALL be qualified by passing its lane's qualification suite. The record SHALL name the route, lane, Hermes adapter version, and the vendor CLI version where one is invoked. Before admitting work on a route, the run SHALL compare installed versions with the record.

#### Scenario: The vendor CLI was upgraded
- **WHEN** the installed `claude` or `agy` version differs from its qualification record
- **THEN** that route is not offered and admits no new attempts until it is requalified, and status says why

### Requirement: Only approved routes are offered

The run SHALL offer only an allowlist of approved subscription routes and local models. Before admitting work, it SHALL check the resolved endpoint, the credential source and that the model is included in the plan.

#### Scenario: A route off the allowlist
- **WHEN** OpenRouter, or a Claude model that can draw paid extra usage, is configured but not on the allowlist
- **THEN** it is not offered at kickoff

### Requirement: No silent fallback between providers

Hermes's provider fallback SHALL NOT apply to run workers. A confirmed provider outage SHALL be free, SHALL carry one outage ID, and SHALL hold that route's cards. The chat SHALL get one message offering to move the waiting issues to another qualified route.

#### Scenario: A subscription quota runs out
- **WHEN** the Claude subscription returns a recognised quota error during an attempt
- **THEN** the attempt is not charged, no other provider is used for it, cards on the affected route wait, and one message offers to move them

#### Scenario: The owner moves the waiting issues
- **WHEN** the owner accepts the offer
- **THEN** the change goes through confirmation, and the issues resume on the chosen route from fresh checkouts
