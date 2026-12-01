# Design: direct Antigravity workers

## Context

See proposal.md (Why) for motivation, and the three specs for the behaviour contract. This section covers only the current code and the outside facts that shape the approach.

Current code:

- **Delegation.** `tools/delegate_tool.py` builds each child as an `AIAgent`. Routes come from a delegation provider (`agent/delegation_provider.py`, the `ROUTE_KEYS` vocabulary, resolved in `tools/delegate_tool_routes.py`), and `delegation.backend` selects the provider. The provider only answers "which route"; core owns the lifecycle. That covers registry, background units, stop fan-out, `subagent_id`, transcripts, `message_parent`, continue, approvals and progress events. Raw route fields (`model`, `provider`, ...) are reserved and never model-facing (`RESERVED_TASK_PARAMETERS`). Today effort is per route only (`TaskRoute.reasoning_effort` → `override_reasoning_effort`). The native path clamps an unsupported effort to the nearest weaker level (`agent/reasoning_effort.py::clamp_effort`).
- **The existing ACP path is a model wrapper.** `agent/acp_client.py::ACPClient` is an `external_process` provider. It opens a short-lived ACP session per request, flattens the conversation into one prompt and adds a `<tool_call>` bridge preamble. This change does not use or extend it.
- **The external-runtime precedent is Codex app-server.** A child with `api_mode="codex_app_server"` hands each turn to `agent/codex_runtime.py::run_codex_app_server_turn`. That uses `agent/transports/codex_app_server.py` (wire), `codex_app_server_session.py` (session), and `codex_event_projector.py` (items → OpenAI-shaped messages, one assistant and one tool entry per item). The child still lives in the normal registry, so Threads, steer, stop and transcripts work unchanged. Dispatch is `agent/conversation_loop.py:1625`, a single `if api_mode == "codex_app_server"`.
- **Threads wire.** `docs/coordinator-threads.md` (the Android contract), `tui_gateway/methods_subagents.py` / `methods_threads.py`, and the typed models in `tui_gateway/contracts/` (`SubagentSnapshot`, `SubagentStatus` — a closed WireEnum) generated into `apps/shared/src/gateway-contract.*`. The session-authority surface (`gateway/session_ancillary.py`) serves `subagent.list/tail/steer/interrupt`. It has no `subagent.continue`, `subagent.reply` or thread capability keys (coordinator-threads Deviation 1).
- **Android parsing.** `hermes-android` `lib/core/services/thread_wire.dart` reads `status` as a lower-cased string of up to 40 characters, `model` as a string of up to 200 characters, and `accepting_steer` as a bool. It ignores unknown keys.

Outside facts:

- **Official ACP docs** (https://antigravity.google/docs/ide/extensions/acp/):
  - Model and Thinking level (`Low`, `Medium`, `High`, `Extra`, `Max`) are exposed as session options that clients show as pickers.
  - Sending a prompt while a turn runs steers that turn.
  - Cancel ends open tool calls and abandons pending permission requests.
  - Load, resume, list and close of sessions are supported.
  - Auth failure is `-32000`.
  - Flags include `--sandbox`, `--agent`, `--add-dir`, `--process-per-session` and `--dangerously-skip-permissions`.
  - Logs are written under `~/.gemini/antigravity-cli/log/`.
- **The installed CLI** (`agy --version` → `1.5.21`, `agy acp --help`) confirms stdio JSON-RPC and those flags. It has no `--model`, `--effort` or thinking flag.
- **Antigravity FAQ** (https://antigravity.google/docs/faq/): running the unmodified harness through supported interfaces is permitted, including wrapping it with a third-party UI via ACP or calling it as a tool or subagent from another harness. Repurposing the harness as a raw model proxy for an external agent loop or inference backend is prohibited, as is sharing, pooling or reselling credentials or entitlements.
- **`agy acp --help` on 1.5.21** also lists `--stdio` ("Use stdio JSON-RPC transport (default)"), `--log-file` and `--login`.

## Goals / Non-Goals

**Goals:**
- An Antigravity worker is a real attached thread whose model loop and tools are Antigravity's own. Hermes is only an ACP client and a projector.
- One per-task `reasoning_effort` path for native and Antigravity workers. Each value is checked against what the selected runtime supports, never clamped silently.
- Reuse the delegation lifecycle (registry, units, stop fan-out, continue, approvals, progress) instead of building a parallel worker system.
- Every failure ends in an error before any prompt, or a terminal error after one. No fallback.

**Non-Goals:**
- Using ACP session load/resume across a Hermes restart. The docs list it, but this change does not rely on it.
- ACP elicitation forms, IDE MCP bridging (`--ide-mcp-port`), `--process-per-session`, and HTTP MCP servers configured by the client.
- Offering Hermes tools to the worker, or Hermes file-system or terminal client capabilities.
- Changing the main chat's model or effort, the `/model` or `/reasoning` UX, or the wider verification policy.
- Editing the user's config.yaml or `.env`. Only code defaults and `cli-config.yaml.example` change.

## Decisions

### D1. An external-runtime `api_mode` on a normal child, not a provider wrapper or a separate worker system
An Antigravity worker is a delegated `AIAgent` child with `api_mode="antigravity_acp"`. Each turn goes to `agent/antigravity_runtime.py::run_antigravity_acp_turn`, mirroring Codex app-server. The child keeps its `subagent_id`, registry record, transcript, units, stop fan-out and approval scope for free.
- *Why:* Codex app-server has already proven this shape for "external agent loop shown as a Hermes thread". Every Threads feature comes from the registry, so a separate worker table would mean re-implementing roster, steer, stop, continue and approvals.
- *Alternatives:* (a) An `external_process` model provider built on `ACPClient`. Rejected: it is the model-wrapper pattern (one prompt per request, tool bridge), and the user and the FAQ rule it out. (b) A standalone worker manager outside delegation. Rejected: it duplicates the lifecycle and needs a second Threads source. (c) A delegation-provider plugin answering `api_mode`. Rejected: providers must not own lifecycle, and only one backend is active per session, so it would clash with `advanced-delegation`.
- The `conversation_loop.py` dispatch becomes a small table `{api_mode: turn_handler}` holding `codex_app_server` and `antigravity_acp`, per the "name ladders become dict → handler" rule.

### D2. Module layout (harness core owns the backend)
- `agent/transports/antigravity_acp.py` is the wire speaker. It handles newline-delimited JSON-RPC 2.0 over stdio, uses one reader thread for responses, notifications and agent→client requests plus one stderr capture, and has no projection logic. It may share small helpers with `codex_app_server.py`: `_snapshot_descendants` and `_reap_snapshotted` move to a shared sibling.
- `agent/transports/antigravity_acp_session.py` owns one worker session: spawn, version probe, `initialize`, `session/new`, option resolution, `session/prompt`, `session/cancel`, close, teardown, and the idle timer.
- `agent/transports/antigravity_acp_projector.py` maps `session/update` notifications to OpenAI-shaped messages and progress callbacks:
  - `agent_message_chunk` / `agent_thought_chunk` are deltas.
  - `tool_call` / `tool_call_update` become an assistant tool_call plus a tool result, with deterministic ids from ACP `toolCallId`.
  - `plan` becomes a progress note.
  - Each item yields at most one assistant entry and one tool entry.
- `agent/antigravity_runtime.py` is the turn entry point. It drives the session for one prompt, feeds the projector into the agent's messages and callbacks, and returns the turn result.
- `tools/external_worker_runtime.py` holds the availability probe and config reading for `delegation.external_workers.antigravity`. It is a library, not a registered tool.
- *Why:* this matches the facade + siblings rule and the file and complexity ratchets, and keeps every Antigravity-specific line out of the gateway.

### D3. Model-facing task fields
- `worker_runtime` is an enum `["antigravity"]`, present only when the runtime is enabled and available at tool-build time.
- `worker_model` is a free string. It is valid only with `worker_runtime`, because the advertised list is known only after the handshake and must not enter the cached schema.
- `reasoning_effort` is a free string, shared by every task.
- All three names go into `RESERVED_TASK_PARAMETERS`, so plugins cannot redefine them. Undeclared use is refused per task (the existing `TaskRoute.error` path).
- The `delegate_task` description gains one sentence, only when the runtime is offered: use `worker_runtime="antigravity"` only when the user explicitly asks for an Antigravity, `agy` or Gemini-via-Antigravity worker.
- *Why:* the schema stays deterministic per session for prompt caching. Free strings avoid freezing the advertised model list or effort vocabulary into the prompt, and validation happens at the boundary that knows the truth.
- *Alternative:* enums from the docs (`Low`..`Max`). Rejected: they would drift from what an account actually advertises, and the native ladder differs (`minimal`..`ultra`).

### D4. Routing: Antigravity is chosen only by `worker_runtime`
Route resolution checks `worker_runtime` first. With `antigravity`, the task's route is built from `delegation.external_workers.antigravity` and never from the delegation provider. Without it, routing is unchanged. A task asking for a Gemini model by `provider`/`model` keeps that route. `fallback_providers` is never attached to an Antigravity route.
- *Why:* the scope is explicit requests only, and unrelated Gemini routes must not move.

### D5. Model and effort selection from advertised session options
After `session/new`, read the server's advertised session config options. The ACP `configOptions` are entries with `id`, `name`, `category` (e.g. `model`, `thought_level`), `currentValue` and `options`, set by `session/set_config_option`. If agy 1.5.21 advertises model state through the older `models` / `session/set_model` shape instead, use that, and only if it is advertised. The exact shape is pinned by a recorded handshake fixture (task 1.2). Hermes never sends an option the server did not advertise.
- **Pinned shape (task 1.2, `tests/fixtures/antigravity_acp/handshake_1_5_21.json`, agy 1.5.21):** `session/new` returns BOTH shapes. `configOptions` holds `model` (category `model`, base ids such as `gemini-4-neon` "Gemini 4 Neon", `gemini-4-carbon`, `gemini-4-hydrogen`, `claude-opus-5-5`, `claude-sonnet-5-5`, orchestrators; current `gemini-4-neon`), `thought_level` (category `thought_level`: `low` Low, `medium` Medium, `high` High, `xhigh` "Extra"; current `high`) and `mode`. The legacy `models` block lists combined ids (`gemini-4-neon-high`, ...; `currentModelId` `gemini-4-neon-high`). Hermes selects only through `configOptions` / `session/set_config_option` (model first, then the thinking level re-read from the reply) and treats `models` as display-only. The Neon option is id `gemini-4-neon`, name `Gemini 4 Neon`. `agentCapabilities.sessionCapabilities` advertises `close`, `load`, `resume`, `list`.
- **Match rule:** an exact option `value`/id, else a case-insensitive, whitespace-normalised display `name`, else a known model alias whose canonical ID is advertised (for example, `Gemini Neon` → `gemini-4-neon`). No substring or fuzzy matching. Zero or several matches is an error that lists what was advertised.
- **Confirmation:** after setting, the server's reported `currentValue` must equal the requested value. Otherwise the worker fails before any prompt.
- **Source precedence:** task value → `delegation.external_workers.antigravity.default_model` / `default_effort` → Antigravity default (nothing is sent; the reported `currentValue` is recorded).
- **Provenance states:** model is `explicit | route_default | antigravity_default`, with `confirmed: bool`. Effort is `acknowledged` (set and echoed), `antigravity_default` (not set; current value as reported), or `unavailable` (no thought-level option advertised and none requested).
- **Wording:** effort is "acknowledged by the server", never "applied". The release smoke shows only that the server echoed it.
- *Alternatives:* CLI flags (none exist), `--agent` presets (they select an agent, not a model), and mapping Hermes effort names onto Antigravity levels (that would be an invented equivalence). All rejected.

### D6. Native workers: explicit per-task effort is checked, never clamped
For a native child, a task's `reasoning_effort` becomes `TaskRoute.reasoning_effort` and takes precedence over the backend route's value. It is parsed with `parse_reasoning_effort`. If `route_supported_efforts(provider, model, api_mode)` excludes the value, or neither that lookup nor the selected adapter can establish support and exact mapping, the task is refused before prompting instead of going through `clamp_effort`. Roster rows and results distinguish the requested value, the value sent by the adapter, and any runtime acknowledgment; a value sent is not proof of internal reasoning behavior.
- *Why:* the attached-worker-effort spec forbids silently dropping or downgrading an explicit request. Route-level and config efforts keep their current clamp, because only explicit per-task overrides are in scope.

### D7. Lifecycle and timeouts
- **Spawn:** `<agy> acp`, plus `--sandbox` when `sandbox` is true (default true) and one `--add-dir <dir>` per configured extra directory. The command is a resolved absolute `agy` path; a configurable `command` is allowed. It never adds `--dangerously-skip-permissions`, `--process-per-session` or `--agent` unless one is configured. The process starts in a new process group, with stdin and stdout pipes, stderr captured and redacted.
- **Version probe:** `agy --version` with a 5 s timeout, cached per binary path and mtime. The tested minimum is set to the version proven by the live smoke (baseline 1.5.21). `initialize` sends `protocolVersion: 1`, `clientCapabilities: {}` (no fs or terminal), and `clientInfo` naming Hermes. It requires a supported `protocolVersion` in the reply.
- **Timeouts and limits** (code defaults, documented in `cli-config.yaml.example`):

  | Key | Default | Purpose |
  |---|---|---|
  | `startup_timeout_seconds` | 30 | spawn through `session/new` and option selection |
  | `turn_timeout_seconds` | inherits `delegation.child_timeout_seconds` | one prompt turn |
  | `idle_timeout_seconds` | 600 | how long a finished worker stays open for follow-up |
  | `cancel_timeout_seconds` | 10 | wait after `session/cancel` before termination |
  | `max_workers` | 2 | live worker cap; workers also count against `delegation.max_concurrent_children` |

- **Teardown order:** `session/close` if advertised, then close stdin, then SIGTERM the recorded parent, wait for its grace period, then SIGTERM the snapshotted descendants, then SIGKILL survivors. This is the parent-first rule from `tools/AGENTS.md`, with psutil identity checks.
- **Crash-orphan records:** `{pid, create_time, argv token, owner home}` under `<HERMES_HOME>/cache/external-workers/` (0700). They are written at spawn, removed at teardown, and reaped at gateway or CLI start only when pid, start time and argv all match.
- **Triggers:** gateway shutdown, session close or reset, `/stop`, and idle expiry all go through one `close_worker(reason)`.

### D8. Environment and authentication
The child environment comes from `tools/environments/local.py::served_profile_child_env(target_home=<owning profile home>, inherit_credentials=False)`, which drops launch-profile residue and Hermes secrets. Hermes also strips `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_GENAI_*`, `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CLOUD_PROJECT` and `GOOGLE_CLOUD_LOCATION`, so `agy` uses only its own cached sign-in. It keeps `HOME` and `PATH`, and adds the delegated-child Kanban marker via `delegated_child_subprocess_env`. Hermes never calls `authenticate`. A `-32000` reply produces the "run `agy` or `agy acp --login` once" error.
- *Why:* the FAQ forbids sharing credentials or entitlements, and an `agy` driven by a Hermes-held key would be exactly that.
- *Trade-off:* users who sign `agy` in only via `GEMINI_API_KEY` must sign in once interactively. This is stated in the error and the docs.

### D9. Permissions and approvals
`session/request_permission` (agent→client) becomes the owning session's existing `approval` server request, with `subagent_id`, `goal`, the tool title and kind, and `choices: ["once", "deny"]`.
- `once` selects the server's `allow_once` option and `deny` selects `reject_once`.
- `allow_always` / `reject_always` are never selected.
- A cached "session" answer from Hermes's own approval memory is not reused for ACP requests.
- With no answering client: under `delegation.subagent_approval: auto` with `subagent_auto_approve: true`, Hermes selects `allow_once`; in every other case it selects `reject_once`.
- On cancel, pending requests get `{outcome: cancelled}` and a `request.cancel` event goes to the client.
- The request is replayed through `open_requests`.
- *Why:* this reuses Threads approvals and keeps every grant to one request in one session.

### D10. Threads projection fields (additive)
- **`SubagentSnapshot` additions:**
  - `worker_state` is a new WireEnum: `unavailable`, `starting`, `active`, `waiting`, `idle`, `terminal`.
  - `runtime` is an object: `kind`, `agent` (`antigravity`), `agent_version`, `protocol_version`, `acp_session_id`, `model{requested, value, source, confirmed}`, `effort{requested, value, source, state}`, `terminal_reason?`.
- Native children carry `runtime.kind = "hermes"` with model and effort provenance, which satisfies attached-worker-effort.
- `status` stays a `SubagentStatus`. Idle maps to `completed` plus `worker_state: idle`.
- `model` is set to the server-reported model id.
- `accepting_steer` is false unless D11 allows steering.
- Capability key `threads.external_workers` is added to `methods_threads.py`'s list and to the session-authority `session.info`.
- The same fields go on `gateway/session_ancillary.py` rows.
- Contracts are regenerated (`scripts/gen_gateway_contracts.py`), and `docs/coordinator-threads.md` gains a "§10 External workers" section.
- *Why:* new `status` values would break the closed enum and Android's state mapping. Separate fields are additive, and Android already ignores unknown keys.

### D11. Steering is version-gated; follow-up uses the same session
- The docs say a prompt sent during a turn steers it. Hermes keeps a `VERIFIED_STEER_VERSIONS` set, filled only by the live smoke (task 7.3). It starts empty, so `accepting_steer` is false and `subagent.steer` returns a rejection pointing to follow-up. When a version is verified, steer sends a concurrent `session/prompt` and reports the existing `queued` acknowledgement.
- **Follow-up:** while a worker is `idle`, its session object stays referenced from a bounded "idle external workers" map keyed by `subagent_id` (owner-checked like the registry). `subagent.continue` for such an id skips `delegate_tool_continue`'s history replay. It dispatches a normal background unit whose child re-attaches the live session and sends `session/prompt` with the text. The same `acp_session_id` appears in the result. Once the session has closed, continue is rejected.
- There is no `session/load` / resume in this change.
- **Mid-turn model or effort changes** are refused: the options are set only before the first prompt.

### D12. Gateway responsibilities
The gateway only projects and controls.
- It forwards `subagent.interrupt` and `/stop` to the child's interrupt, which the runtime turns into a cancel.
- It routes approvals.
- It serves the new fields.
- It refuses non-owners through the existing exact-ownership checks.

No ACP code is imported under `gateway/` or `tui_gateway/`.

### D13. Client gaps (identified, acceptance-blocking where they block a check)
These come from reading how `hermes-android` `lib/core/services/thread_wire.dart` parses roster rows, plus the coordinator-threads deviations. Rendering behaviour was not inspected, so G3 and G4 are suspected rather than confirmed. Each is confirmed or cleared in task group 8.

| # | Gap | Effect | Owner |
|---|---|---|---|
| G1 | No rendering of `runtime` or `worker_state` | Android shows only the `model` string and a status, with no effort provenance and no "waiting/idle" state | hermes-android companion change |
| G2 | The session-authority surface lacks `subagent.continue`, `subagent.reply` and thread capability keys | Follow-up from Android on a `gateway run` socket is unavailable | this repo: add `subagent.continue` to `gateway/session_ancillary.py`, or document the legacy surface as required |
| G3 | Approval card may assume the full choice list | A narrowed `["once", "deny"]` may render "always" buttons | verify; app fix if needed |
| G4 | An idle row with `status: completed` may be hidden as finished | The user cannot see that a follow-up is possible | verify; app fix if needed |

The app is not edited from this repo. Acceptance (external-worker-threads, "Android acceptance check") waits for each blocking gap's fix.

### D14. Testing approach
- **Fake ACP server:** `tests/fixtures/fake_agy_acp.py` is a standalone script run with `-I`. It speaks the recorded agy handshake shapes, and scripted modes drive the boundary tests in task groups 2–6. Every test uses it; none spawns the real `agy`.
- **Live smoke:** `scripts/smoke/antigravity_worker_smoke.py` is a manual, opt-in script and is not part of the test suite. It uses one harmless no-tool prompt ("Reply with exactly: ok"):
  - run 1 uses defaults;
  - run 2 uses the exact advertised Neon id and one explicit effort;
  - then a follow-up in the same session;
  - then a stop during a longer harmless prompt.

  Its output is recorded in the release notes. The Android checks run against the same session.

## Risks / Trade-offs

- [agy's ACP option wire shape differs from the ACP spec, or changes between versions] → Pin it with a recorded fixture of the 1.5.21 handshake. Fail closed (unavailable or unsupported) on unknown shapes. Version-gate with a tested minimum.
- [The server echoes an effort it does not actually use] → Report only "acknowledged". The spec forbids claiming verification.
- [Idle workers hold processes and memory] → `idle_timeout_seconds`, the `max_workers` cap, and closing on session close and shutdown.
- [A forced kill leaves agy's own children] → Snapshot descendants before SIGTERM, then reap survivors, plus crash-orphan records.
- [The model starts Antigravity workers for vague "use Gemini" asks] → Description guidance requires an explicit Antigravity request, and the field exists only when the runtime is available. Unrelated Gemini provider routes are untouched.
- [Users who authenticate agy only by API key find it fails under Hermes] → Clear error with the `agy acp --login` fix. This is deliberate under the FAQ.
- [The Android gaps hold up acceptance] → They are named now (D13), so a companion app change can run in parallel.
- [Native explicit-effort refusal is stricter than today's clamp] → Only task-level overrides are refused. Config and route efforts keep clamping.
- [The ACP permission request shape varies (options without a `kind`)] → If no `allow_once` / `reject_once` kind can be identified, answer `cancelled` and end the turn with an error. Never guess.

## Migration Plan

- Additive and default-safe. With `delegation.external_workers.antigravity.enabled: auto` and no `agy` installed, nothing changes: no schema fields, no new behaviour. With `agy` installed, the new task fields appear from the next session (`/new`), the usual rule for prompt-state changes.
- The wire changes are additive, so older clients keep working. Contracts are regenerated in the same commit as the model change.
- Rollback: set `enabled: false`, or deploy the previous release tag (`docs/FORK.md`). No state-schema change. Orphan records live in a cache directory, safe to delete.
- Release: follow `docs/FORK.md`. The release notes carry the live-smoke and Android check results and the tested `agy` version.

## Open Questions

- Should G2 (continue on the session-authority surface) ship in this change, or should the Android check run against the legacy `/api/ws` surface? Both satisfy the specs. Decide when task 8.1 finds which surface the production app uses.
- The exact display name and id of the Neon model option on Ryder's account are learned from the recorded handshake (task 1.2). No spec or design decision depends on them.
