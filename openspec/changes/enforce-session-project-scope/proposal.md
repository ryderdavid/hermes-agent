# Keep a Hermes chat in its chosen project

## Why

A user opened a settings audit expecting VoiceBar. Hermes searched the host, selected Hermes Material, and dispatched three workers there before the user discovered the mistake. Opening the model picker before the first send reproduces a missing project binding on Android, and the gateway currently lets an agent read a different repository without an owner decision.

## What Changes

- Bind a project draft to its selected project before any client action can create a server session. Check the canonical session, project and revision before accepting a turn or attachment. Show the confirmed project in the header across reconnects and app restarts.
- Keep intentionally projectless Quick Chats projectless. Allocate private scratch when files are needed. Let the user configure project discovery folders independently of chat access.
- **BREAKING for clients or execution backends that assume unrestricted host access.** Enforce project access before discovery by the agent, context loading, tool execution or delegation. Require an explicit owner decision before first repository access from an unassigned chat or access to a different project.
- Support one precisely bounded operation or a deliberate project switch. Record a switch in the transcript, fence existing work and apply it by the next turn.
- Preserve the identities of the original prompt and subsequent steers through provider conversion and history replay. Reject a missing admitted input before inference.

## Capabilities

### New Capabilities

- `session-project-scope` — durable project intent, checked turn admission, projectless scratch and client behavior.
- `project-access-control` — enforcement for tools and workers, owner consent and safe transitions between projects.
- `admitted-message-integrity` — fidelity of accepted human input and its durable transcript.

### Modified Capabilities

The gateway's existing OpenSpec catalog has no capability for these behaviors. Hermes Material's project, header, model-picker and approval UI consume this contract.

## Impact

The authoritative change lives in `hermes-agent`, based on `local/epic-runner`. It covers the gateway and dashboard, session storage, tool dispatch, workers, provider adapters and client protocol. The companion Android implementation belongs in `hermes-material` on a branch based on `main`. Desktop and TUI use the same gateway authority.

| Engineering issue | Responsibility |
| --- | --- |
| `hmy-v0fk` | Android draft, picker, binding and header |
| `hermes-agent-cbq` | Session contract, admission and reassignment |
| `hermes-agent-wem` | Tool and worker confinement |
| `hermes-agent-9oa` | Owner consent |
| `hermes-agent-j8b` | Steer identity and provider integrity |

The first release milestone is a physical Fold8 VoiceBar chat that survives opening the model picker, first send and force-close with the same server-acknowledged binding. The P0 stays open until a foreign read and a delegated read demonstrably wait for owner consent.
