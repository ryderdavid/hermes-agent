# Spec Delta

## Purpose

Runs an explicitly requested Gemini/Antigravity worker as a direct, unmodified ACP session with the user's installed Antigravity CLI (`agy acp`). The selected model and thinking level are confirmed from the server's advertised options, there is no fallback, and the lifecycle, environment and approvals are bounded and owned by the spawning conversation.

## ADDED Requirements

### Requirement: Explicit opt-in routing
The system SHALL start an Antigravity worker only for a delegated task that explicitly selects the Antigravity worker runtime. No other route SHALL resolve to Antigravity, including the main chat, Gemini API provider routes, configured delegation models, delegation backends and fallback chains.

#### Scenario: Task selects the Antigravity runtime
- **WHEN** a `delegate_task` task sets `worker_runtime` to `antigravity`
- **THEN** that task runs as an Antigravity ACP worker and no other task in the call changes route

#### Scenario: Unrelated Gemini use is untouched
- **WHEN** a task or the main chat uses a Gemini model through a configured Gemini API provider without selecting the Antigravity runtime
- **THEN** it runs on that provider exactly as before, and no `agy` process is started

#### Scenario: Runtime fields offered only when usable
- **WHEN** a session's tools are built and the Antigravity runtime is disabled, or no ACP-capable `agy` is installed
- **THEN** the `delegate_task` schema omits `worker_runtime` and `worker_model`, and a task that sends them is refused alone with an error naming the cause

### Requirement: Direct unmodified ACP client
The system SHALL act as a standard ACP client of `agy acp` over stdio. It SHALL send the task's goal and context as the prompt and add no system prompt, tool-call bridge or flattened conversation. It SHALL NOT expose the worker as a chat model or proxy model inference through it.

#### Scenario: Prompt content is the task only
- **WHEN** a worker turn starts
- **THEN** the `session/prompt` content is the task goal and its supplied context, with no Hermes tool schemas or tool-call instructions

#### Scenario: Worker owns its tools
- **WHEN** the worker runs commands or edits files
- **THEN** it does so with Antigravity's own tools, and Hermes advertises no file-system or terminal client capability during `initialize`

### Requirement: Installation, version and handshake checks
Before sending any prompt, the system SHALL confirm that the configured `agy` binary exists, reports a version at or above the tested minimum, supports ACP, and completes `initialize` with a protocol version Hermes supports. If any check fails, the worker SHALL be reported unavailable with the cause and fix.

#### Scenario: Binary missing
- **WHEN** a task selects the Antigravity runtime and `agy` cannot be resolved
- **THEN** the task fails before spawn with an error saying Antigravity CLI is not installed and how to configure its path

#### Scenario: Version below tested minimum
- **WHEN** `agy --version` reports a version below the tested minimum
- **THEN** the task fails before `session/new` with the installed and required versions

#### Scenario: Handshake rejected
- **WHEN** `initialize` returns an error, an unsupported protocol version, or no reply within the startup timeout
- **THEN** the process is terminated and the task fails with the handshake error, and no prompt is sent

### Requirement: Antigravity owns authentication
The system SHALL rely only on the credentials the user cached with `agy` itself. It SHALL NOT pass Hermes provider keys or other Hermes secrets to the worker, and SHALL NOT call ACP `authenticate` on the user's behalf.

#### Scenario: Not signed in
- **WHEN** the ACP server answers with "Authentication required" (code -32000)
- **THEN** the task fails before any prompt with an error telling the user to run `agy` or `agy acp --login` once, and Hermes tries no other credential or route

#### Scenario: Scrubbed environment
- **WHEN** the worker process is spawned
- **THEN** its environment contains none of Hermes' Tier-1 secrets or model-provider keys (including `GEMINI_API_KEY` and `GOOGLE_API_KEY`), and has the served profile's home and working directory

### Requirement: Exact model selection from advertised options
When a model is requested explicitly or by a configured route default, the system SHALL resolve it by exact option ID, normalized display name, or a known alias whose canonical ID is advertised, in that order. The system SHALL set the resolved option through ACP and confirm the server reports it as current.

#### Scenario: Exact model selected
- **WHEN** the task requests a model matching exactly one advertised model option
- **THEN** Hermes sets that option through ACP, the server's reported current value equals it, and the prompt is sent

#### Scenario: Natural shorthand for Gemini Neon
- **WHEN** a task requests `Gemini Neon` and the server advertises `gemini-4-neon`
- **THEN** Hermes selects and confirms `gemini-4-neon`, not an orchestrator variant

#### Scenario: Advertised combined model identifier
- **WHEN** the requested model is a legacy catalog entry that resolves to one advertised model and thinking-level pair
- **THEN** Hermes sets and confirms the model and thinking level separately through ACP
- **AND** a conflicting separate thinking level at the same precedence is rejected before prompting

#### Scenario: Unsupported or ambiguous model
- **WHEN** the requested model matches no advertised option, or more than one
- **THEN** the task fails before any prompt with an error listing the advertised model options, and no other model is tried

#### Scenario: Model selection not acknowledged
- **WHEN** the server rejects the change, or reports a current value other than the requested one
- **THEN** the task fails before any prompt and the error carries both the requested and reported values

### Requirement: Exact effort selection from advertised options
When a thinking level is requested by the task's `reasoning_effort` or a configured route default, the system SHALL match it exactly against the thinking-level session option the server advertises, set it through ACP, and require the server to report it as current. Effort SHALL be reported as acknowledged by the server, never as verified in effect.

#### Scenario: Effort selected
- **WHEN** the task requests a thinking level the server advertises
- **THEN** Hermes sets it, the server reports it as current, and provenance records the effort as `acknowledged`

#### Scenario: Effort option not advertised
- **WHEN** an effort is requested and the server advertises no thinking-level option, or none of its values matches
- **THEN** the task fails before any prompt, listing the advertised values if any, and no flag or alternative mechanism is tried

### Requirement: Antigravity defaults preserved when omitted
When neither the task nor a configured route default names a model or effort, the system SHALL send no change for that option. It SHALL record the current value the server reports, marked as Antigravity's default.

#### Scenario: Defaults kept
- **WHEN** a task selects the Antigravity runtime with no `worker_model` or `reasoning_effort`, and no route default is configured
- **THEN** Hermes sends no option change, and provenance records the server-reported model and effort with source `antigravity_default`

#### Scenario: Route default applies
- **WHEN** the task omits `worker_model` and a default model is configured for the Antigravity route
- **THEN** the configured default goes through the same exact selection, with source `route_default`, and fails the same way if it is unsupported

### Requirement: No fallback on failure
The system SHALL NOT retry a failed Antigravity worker on another model, delegation backend, provider, credential or billing source. Every failure SHALL end in a clear error naming the stage and the fix.

#### Scenario: Runtime failure mid-turn
- **WHEN** the `agy` process exits or the ACP transport breaks during a turn
- **THEN** the thread ends in a terminal error naming the stage, and no replacement worker or model run is started

### Requirement: Bounded lifecycle and process cleanup
The system SHALL bound every worker with startup, turn, idle and cancel timeouts and a per-runtime concurrency cap. It SHALL tear down each worker process tree parent-first and leave no orphans after normal end, stop, session close or Hermes shutdown.

#### Scenario: Concurrency cap reached
- **WHEN** a task selects the Antigravity runtime while the configured maximum number of workers is running
- **THEN** it waits like any other background unit or is refused with the cap in the error, and no extra process is started

#### Scenario: Shutdown with live workers
- **WHEN** the owning session closes or Hermes shuts down while workers are live
- **THEN** every worker is cancelled, waited on up to the cancel timeout, then terminated, and its descendants are reaped

#### Scenario: Crash orphan reaped
- **WHEN** Hermes starts after a crash left a recorded worker process alive
- **THEN** the process is terminated only if its pid, start time and command line match the record

### Requirement: Cancellation with bounded wait
Stopping a worker SHALL send ACP `session/cancel`, withdraw its pending permission requests, and wait up to the cancel timeout for the turn to end. If it does not end in time, the process SHALL be terminated.

#### Scenario: Cooperative cancel
- **WHEN** a stop is requested and the server ends the turn with stop reason `cancelled` within the cancel timeout
- **THEN** the thread ends with status `interrupted` and the process is closed cleanly

#### Scenario: Cancel timeout
- **WHEN** the turn has not ended when the cancel timeout passes
- **THEN** the process tree is terminated, the thread ends `interrupted` and the result notes that a forced termination happened

### Requirement: Owned workspace and authorization
A worker SHALL run in the spawning session's resolved workspace, or in its isolated worktree, and add no workspace directory beyond what is configured. Only the owning conversation SHALL control it or answer its requests.

#### Scenario: Foreign session control refused
- **WHEN** a session that does not own the worker tries to steer, stop, continue or answer it
- **THEN** the request is refused with the existing ownership error and the worker is unaffected

### Requirement: Scoped permission decisions
The system SHALL route each ACP permission request to the owning session as a thread approval. It SHALL answer only with a one-time allow or a one-time reject, never with a persistent "always" option. No decision SHALL carry over to another session or worker.

#### Scenario: Person approves once
- **WHEN** the owning session's user approves an ACP permission request
- **THEN** Hermes selects the server's one-time allow option for that request only

#### Scenario: Nobody can answer
- **WHEN** no client attached to the owning session answers approvals and auto-approval is not configured
- **THEN** Hermes selects the one-time reject option and the turn continues or ends as the server decides

#### Scenario: Persistent options never chosen
- **WHEN** the server offers `allow_always` or `reject_always` options
- **THEN** Hermes never selects them, and a user's "session" or "always" answer is applied only to the current request

### Requirement: Provenance and redaction
Every worker result and transcript SHALL record its runtime provenance: runtime kind, `agy` version, ACP protocol version, ACP session id, and the requested, selected and reported model and effort with their sources. Logged or projected text SHALL be redacted with the existing secret redaction.

#### Scenario: Provenance on completion
- **WHEN** a worker turn completes, fails or is interrupted
- **THEN** the result entry carries the provenance fields, and the effort's state is one of `acknowledged`, `antigravity_default` or `unavailable`

### Requirement: Release acceptance with live smoke
A release containing this runtime SHALL pass one harmless live smoke against the installed `agy`. It covers a default-model run, a run with an explicit model and explicit effort, a same-session follow-up, a stop, and a check of the roster on Android Threads.

#### Scenario: Default and explicit runs accepted
- **WHEN** the smoke runs a no-tool, one-line prompt with defaults and then with the exact advertised Neon model id and an explicit effort
- **THEN** the first records `antigravity_default` values, the second records the requested values as acknowledged, and both complete without any permission request
