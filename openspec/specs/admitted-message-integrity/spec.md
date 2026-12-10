# admitted-message-integrity Specification

## Purpose

Defines stable admission identities for human prompts and steers through message repair, storage, and compaction, together with outbound provider-adapter integrity verification before upstream inference.

## Requirements

### Requirement: Preserve admitted prompt and steer identities
Each admitted human prompt or steer SHALL retain its own stable identity, user-visible content and ordered model-facing content through message repair, storage and replay. A merge or positional re-anchor SHALL NOT apply the original prompt's display override to a steer.

#### Scenario: Model switch before the first prompt, then steer after tools
- **WHEN** model-switch metadata precedes a human prompt and a steer arrives after tool results
- **THEN** the persisted transcript displays the prompt once and the steer once under separate identities, and a resume rebuilds the same ordered human content

#### Scenario: Two user admissions contain identical text
- **WHEN** a user repeats a previous prompt or steer, including after compaction
- **THEN** the later admission keeps its own identity and delivery acknowledgement independently of the earlier one

### Requirement: Verify human content in the outbound request
The host and provider adapter SHALL check that a newly admitted prompt or delivered steer is represented in its intended turn, with its ordered text and supported nontext parts preserved. A mismatch SHALL surface a visible failure before upstream inference. Tool-only continuations, legitimate wrapper metadata, supported attachment-only turns and background events SHALL remain valid. Production diagnostics SHALL omit raw user content.

#### Scenario: Replay the incident-shaped input through DirectSDK
- **WHEN** the 1,130-character prompt is replayed as plain text and as structured parts, and the 41-character steer is delivered after the first tool batch
- **THEN** a synthetic HTTP peer captures the full prompt verbatim in the first request and the steer in the next eligible request, each exactly once at its intended position

#### Scenario: A conversion empties or substitutes the newly admitted input
- **WHEN** the new input's text or attachment part disappears after conversion, even if the message array contains an older user row or a tool result
- **THEN** the adapter sends no upstream inference request, returns a client-visible integrity error and leaves the admission identifiable for a safe retry

#### Scenario: Tool continuation with no new human input
- **WHEN** the next inference request contains valid tool results and no newly admitted prompt or steer
- **THEN** the provider accepts the continuation without manufacturing a user message
