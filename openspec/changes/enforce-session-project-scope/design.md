# Design

## Context and evidence

Session `20261206_171438_166252` was filed under the profile working directory. The gateway's project catalog resolved VoiceBar to `p_7bd933ca` at `~/Code/BubbleKeyboard`. On Android revision `7836619c`, a loopback test of the production Flutter client recorded these two paths.

| First action on the same project draft | Wire evidence |
| --- | --- |
| First send | `session.resume`, then `session.create` with the selected folder |
| Open model picker, then send | The reasoning-effort read issued `session.resume`, `session.create` without a folder, then `config.get`. The later project-aware ensure issued zero RPCs. |

The original create frame and the later reported reassignment acknowledgement were unavailable. Android's existing Move action sends `session.workspace.move` over WebSocket. The handler updates stored cwd and a live session it can locate. An absent HTTP POST does not identify which session that tap affected. Paths to review include `lib/core/screens/chat_screen.dart`, `desktop_gateway_client.dart`, `projects_gateway_client.dart`, `tui_gateway/methods_session.py` and `session_workdir.py`.

The original request explicitly asked for a settings and Material audit but named neither repository. The gateway accepted 1,130 characters. SQLite row 70449 was a steer with the original prompt as display text and a wrapped 41-character steer as API content. A reconstructed model-switch and tool sequence reproduced the re-anchor from 0 to 4 and both persisted fields. The installed DirectSDK and native Claude executable delivered both exact texts to a synthetic HTTP receiver. Historical upstream bytes remain unknown. This proposal addresses the proven display defect and adds a delivery invariant.

## Decisions

### Bind before doing work

Store a versioned scope record on the canonical stored session in the owning profile. It contains a project ID or explicit unscoped state, server-resolved authorized roots, and a monotonic revision. Keep the chat creation mode (including Quick Chat) separate. Resolve folders on the host or remote execution backend that owns them. The effective terminal cwd, global active project and project-tree placement are observations, never sources of authority. A client-selected desktop or TUI context folder can be resolved to a project with explicit provenance. An ambiguous folder selection needs an owner choice.

Advertise `session_scope` with a protocol version and supported decisions. Key Android's durable draft intent and idempotent creation receipt by endpoint, profile and draft ID. On create/open, atomically establish the scope and canonical stored ID. Resume, session info, move and turn admission return that same identity and revision. The client sends its expected project/unscoped state and revision on submit and file attachment. Validate them server-side before accepting content, queuing a paid call or handing work to a worker. Reject a stale or conflicting request with a typed error and the current binding. Permit retries of the same admitted send through its existing send ID without running it twice.

In Android, route every operation that could establish the first binding through the same project-aware client. Reads used to populate a model picker may use profile defaults without creating a session. When an operation needs a session, include the retained project and explicitly chosen folder. Compare acknowledged scope on cached and in-flight binds as well as fresh creates. Until acknowledged, the header may show “VoiceBar · connecting.” A mismatch preserves the composer and attachments. Reuse the existing project header and Material request-card surfaces. Update the Android as-built header scenario that currently lets an agent “assign” a project so its refresh follows an authorized change.

### Keep Quick Chats useful

Ordinary conversation needs no directory allocation. On first file use, allocate private scratch on the execution backend, keyed by profile and stored session, and expose only that scratch and deliberately attached artifacts. Use the same scratch on reconnect. Keep it out of Git discovery and the Projects list. Preserve the existing Quick Chat auto-archive and promotion semantics. Human-visible attachments or generated files remain recoverable after archive through retained artifact storage. Reclaim scratch on permanent deletion or after successful retention of everything the transcript promises, once active jobs release their leases. Restart cleanup must be idempotent.

Expose **Project folders** through Android connection settings backed by the gateway profile's existing `desktop.repo_scan_roots`. On this Mac a user may configure `~/Code`. The trusted picker can enumerate choices there. Membership in that list grants no right for an agent to list siblings, inspect a repository, or include unrelated project material in a prompt.

### Enforce at the point of access

Resolve each operation against session, profile, revision, actor, access mode and authorized resources. Use this authority in file and search backends, Git, attachments, skills/context loading, terminal, code execution, browser file bridges and project-capable connectors. The broker must validate the resource actually opened, including aliases, symlinks and changes between validation and use. Application configuration, credentials, other sessions and the shared profile directory remain behind narrowly scoped services. A same-project Hermes worktree follows the existing owning-repository worktree policy. A directory named by the model confers no rights.

For arbitrary processes, use backend-enforced isolation with only authorized roots, private scratch and required runtime resources. Command parsing or a starting cwd alone cannot implement the guarantee. Privileged host helpers and remote connectors must apply equivalent resource checks. Inventory each supported backend and advertise capabilities only after verifying its isolation. Withhold an incapable execution route while keeping supported in-scope work available.

Give delegates, Kanban jobs, background processes and subsequent callbacks the parent's scope snapshot or a narrower one. Check its revision at dispatch, before effects, and when returning results. Terminate or drain old work before acknowledging a switch when it can still act outside the new grant. Fence late results and retries. Keep the user's transcript and switch event visible. Start a fresh provider-context generation where necessary to prevent automatic reloading of content outside the new scope. Preserve the immutable cached prefix within each valid generation.

### Owner decisions and concurrent clients

Use a dedicated blocking request and authenticated response, following the existing server-to-client request transport. The card identifies the current scope, destination, actor, operation and requested effect. Use **Bind**, **Switch project**, **Allow once** or **Deny** as appropriate. Bind/switch writes the durable scope; allow once issues a single-use grant bound to the exact operation and resource. A generic shell session or unbounded worker cannot receive an operation-specific grant. Present a switch or a narrower operation in that case.

Persist pending decisions with an opaque request ID, scope revision, stored session, owner, actor, operation, target and expiry. The first valid explicit response wins across devices. A disconnect pauses the operation and a reconnect may redisplay a still-valid card. Expiry, rejection and stale responses release no operation. Replaying a response returns its existing outcome. Model text, UI generated by the model, smart approvals, YOLO and global allowlists have no decision authority. Bind/switch is atomic with its transcript event. The existing Move UI can serve as the trusted confirmation when it presents the same details and obtains an explicit owner action.

### Verify human input at the adapter

Carry a stable admission identity and an ordered representation of the user's input through turn repair, merge, compaction, storage and adapter conversion. Keep each steer's identity separate from the original prompt's display override. Verify the admitted parts inside their intended user content at the latest locally observable provider boundary. Account for legitimate wrappers, attachments, tool-result envelopes and synthetic events. A historical occurrence of the same text cannot satisfy a new admission. Preserve tool-only continuations. Integrity failure is a typed client-visible error before upstream inference. Diagnostics can record IDs, revisions and match outcomes without logging user text, signed provider content or secrets.

## Rollout and recovery

1. Ship the gateway contract with isolated fixtures, persistence migration and capability negotiation. Existing chats retain their transcript. Require owner confirmation on ambiguous legacy filing, and keep genuinely projectless chats unscoped. A server-side policy also governs older clients and background entry points.
2. Ship Android's checked first-bind path against the versioned gateway, then desktop and TUI consumers. A mixed-version pairing must visibly refuse an operation it cannot enforce. Never silently resubmit a project turn on an unrestricted legacy transport.
3. Enable execution routes individually as confinement and consent tests pass on their actual backends. If a rollout needs rollback, preserve scope metadata and the access boundary. Disable the affected route or pause scoped tool use before reverting to a server that cannot enforce it.

## Implementation decisions to verify

Select isolation primitives per supported backend during the execution-backend inventory. Measure first-bind and warm-send overhead on the Fold8. Confirm which retained-artifact store covers archived Quick Chat outputs before enabling scratch reclamation. These choices do not change the observable guarantees in the delta specs.
