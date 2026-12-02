## ADDED Requirements

### Requirement: The provider is chosen at kickoff from qualified providers

The run proposal SHALL name a default worker provider and model and SHALL let the owner assign another qualified provider to any issue. Only providers with a current qualification record SHALL be offered. Each attempt SHALL record its provider and model, and status SHALL show them per worker. A retry SHALL stay on the same provider unless the owner changes it.

#### Scenario: Two issues on two providers
- **WHEN** the owner assigns issue A to Codex and issue B to Antigravity at kickoff and confirms
- **THEN** A's attempts run on Codex, B's attempts run on Antigravity, and status shows each worker's provider and model

#### Scenario: An unqualified provider
- **WHEN** a configured provider has no qualification record for its lane
- **THEN** the proposal does not offer it and says that it is not qualified

#### Scenario: Changing a provider after confirmation
- **WHEN** the owner asks to move an issue to another provider after confirmation
- **THEN** Hermes asks for a new confirmation before any attempt starts on the new provider

### Requirement: Every provider works behind the same boundary

Every run worker SHALL be able to write only its checkout, SHALL see the snapshot read-only, SHALL reach the board only through the trusted handoff interface, and SHALL hold no vendor API keys. In the host-tools lane Hermes SHALL enforce this with a confined run-worker environment that also confines Hermes's file tools. In the external-agent lane the adapter SHALL run the vendor agent with its sandbox on, a private configuration home, and the run handoff as its only Hermes tool.

#### Scenario: Marker files in each lane
- **WHEN** a worker on any qualified provider tries to write a marker file to the board folder, the snapshot, and outside its checkout
- **THEN** every write fails, and a marker written inside the checkout succeeds

#### Scenario: API keys are not inherited
- **WHEN** the gateway's environment holds a vendor API key
- **THEN** the worker's environment does not contain it

#### Scenario: Git is read-only inside the agent's sandbox
- **WHEN** an external agent's sandbox keeps `.git` read-only and the agent changes files
- **THEN** the runner makes the candidate commit from the checkout after the turn, and the handoff names that commit

### Requirement: Qualification is per lane and per CLI version

A provider SHALL be qualified by passing its lane's qualification suite. The record SHALL name the provider, lane, adapter version, vendor CLI version and models tested. Before admitting work on a provider, the run SHALL compare the installed CLI version with the record.

#### Scenario: The vendor CLI was upgraded
- **WHEN** the installed `claude`, `agy` or `muse` version differs from its qualification record
- **THEN** that provider is not offered and admits no new attempts until it is requalified, and status says why

### Requirement: Metered providers are opt-in

Providers SHALL be classed as subscription, local or metered. Metered providers SHALL NOT be offered unless the owner enables them in configuration.

#### Scenario: Default configuration
- **WHEN** OpenRouter or the Meta Model API is configured and metered providers are not enabled
- **THEN** neither is offered at kickoff

### Requirement: No silent fallback between providers

Hermes's provider fallback SHALL NOT apply to run workers. A quota, sign-in or vendor outage SHALL be recorded as a provider outage with one outage ID, SHALL NOT be charged, and SHALL hold that provider's cards. The chat SHALL get one message offering to move the waiting issues to another qualified provider.

#### Scenario: A subscription quota runs out
- **WHEN** the Claude subscription returns a quota error during an attempt
- **THEN** the attempt is not charged, no other provider is used for it, Claude's cards wait, and one message offers to move them

#### Scenario: The owner moves the waiting issues
- **WHEN** the owner accepts the offer
- **THEN** the change goes through confirmation, and the issues resume on the chosen provider from fresh checkouts

### Requirement: Muse Code runs on the subscription with Contributor mode off

Muse Code SHALL run in the external-agent lane through the `muse` CLI. The adapter SHALL always turn Contributor mode off, keep the sandbox on, and configure no MCP server other than the run handoff.

#### Scenario: Contributor mode
- **WHEN** a Muse Code worker starts
- **THEN** it runs with Contributor mode off, and qualification fails if the CLI reports it on
