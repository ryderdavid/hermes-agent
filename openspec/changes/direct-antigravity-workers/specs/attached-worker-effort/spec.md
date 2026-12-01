# Spec Delta

## Purpose

Lets each delegated task carry its own reasoning effort, for native Hermes workers and direct Antigravity workers alike. The effort is bound on the normal attached-worker path, rejected before the prompt when it cannot be honored, and shown in Threads with honest provenance.

## ADDED Requirements

### Requirement: Per-task reasoning effort for attached workers
The Harness SHALL accept an optional reasoning effort on each `delegate_task` task, for both native Hermes workers and direct Antigravity workers. The override SHALL apply only to that task and take precedence over route defaults. When omitted, the route's normal defaults SHALL remain in effect.

#### Scenario: Native Opus worker with an explicit effort
- **WHEN** Sol delegates to a native Opus 5.5 worker with Medium effort
- **THEN** the worker's invocation uses Opus 5.5 Medium and is registered to Sol's originating chat on the normal worker path
- **AND** the parent and a sibling without an override retain their normal settings.

#### Scenario: Effort omitted
- **WHEN** a task carries no reasoning effort
- **THEN** the route's normal default effort applies, exactly as before this change

### Requirement: Effort bound on the attached-worker launch path
The override SHALL be bound through the same attached-worker launch path as the chosen runtime, provider and model. The Harness SHALL NOT change the parent, any sibling or persistent configuration, and SHALL NOT create an unattached CLI session or a wrapper worker to deliver the override.

#### Scenario: Direct Antigravity worker with an explicit effort
- **WHEN** the coordinator requests Gemini Neon with a supported effort on the Antigravity route
- **THEN** the Harness launches Antigravity directly and selects the requested model and effort through options reported by its ACP session before prompting
- **AND** no Hermes model worker is inserted between the coordinator and Antigravity.

#### Scenario: Configuration untouched
- **WHEN** a task with an effort override finishes
- **THEN** config.yaml, the parent session's effort and every sibling's effort are unchanged

### Requirement: Unsupported effort rejected before the prompt
The runtime adapter SHALL resolve the supported effort values for the selected model and reject any explicit value it cannot honor before sending the task prompt. It SHALL NOT silently drop the value or fall back.

#### Scenario: Unsupported effort
- **WHEN** the selected model or runtime cannot honor an explicit effort
- **THEN** the request returns an actionable error before dispatching the task prompt, without choosing an alternate effort, route, or detached session.

### Requirement: Applying effort preserves live Threads visibility
A task with an effort override SHALL keep the same parent-owned worker ID, roster visibility, live transcript and activity delivery, and supported controls as a task without the override.

#### Scenario: Verify attached visibility before completion
- **WHEN** a native Opus 5.5 Medium worker and a direct Gemini Neon worker run from a supported chat
- **THEN** each actual worker appears in that chat's Threads while running with the correct model and available effort provenance
- **AND** new transcript or activity entries arrive without a refresh or reopen, and Stop and supported follow-up still address the same worker.

### Requirement: Effort provenance exposed honestly
Worker metadata SHALL expose the requested effort and, when known, the runtime-selected or adapter-applied effort with its provenance. The client SHALL NOT render a request or an unknown default as a confirmed runtime setting.

#### Scenario: Unknown default not shown as confirmed
- **WHEN** a worker runs on a default effort its runtime did not report
- **THEN** its metadata marks the effort as unknown or default, and the client does not display it as a confirmed setting

### Requirement: Client support is part of acceptance
Gateway and client support needed to meet the visibility and provenance requirements SHALL be part of acceptance. It SHALL NOT be deferred when the existing UI cannot display it.

#### Scenario: Existing UI cannot show provenance
- **WHEN** acceptance finds that the Android app cannot show a worker's model or effort provenance
- **THEN** the change is not accepted until the needed gateway and client support ships
