# Tasks

Focused tests run through `scripts/run_tests.sh <files>`, never bare pytest and never the full suite. No test spawns the real `agy`. Only group 7 talks to the live CLI, and only by sending the harmless prompts listed there.

## 1. Baseline and fake ACP server

- [x] 1.1 Record the installed CLI baseline. Capture `agy --version` and `agy acp --help` output (no prompt) into `tests/fixtures/antigravity_acp/cli_baseline.txt`. Verify it shows 1.5.21 or newer, `--stdio` and `--sandbox`, and no `--model` or `--effort` flag.
- [x] 1.2 Record one real handshake without inference. Script `initialize` → `session/new` → `session/close` (or terminate), with no `session/prompt`. Save the redacted JSON-RPC frames to `tests/fixtures/antigravity_acp/handshake_1_5_21.json`. Verify the fixture shows the advertised model and thinking-level option shape (`configOptions` vs `models`) and the Neon option's exact id and name. Note the shape in design.md D5.
- [x] 1.3 Add `tests/fixtures/fake_agy_acp.py`, a standalone stdio ACP server (run with `python -I`) that replays the recorded handshake. It has scripted modes: `ok`, `auth_required`, `bad_protocol`, `hang_startup`, `no_effort_option`, `reject_set_option`, `echo_mismatch`, `permission`, `slow_cancel`, `ignore_cancel`, `crash_mid_turn`, `spawn_grandchild`, `steer`, plus `--version`. Verify with a small self-test in `tests/agent/test_fake_agy_acp.py` that each mode emits its documented frames.

## 2. ACP wire client and session lifecycle (harness core)

- [x] 2.1 Implement `agent/transports/antigravity_acp.py` (newline-delimited JSON-RPC over stdio, response, notification and agent-request queues, stderr capture, transport-lost error). Move `_snapshot_descendants` / `_reap_snapshotted` into a shared transport sibling used by Codex and Antigravity. Verify with `tests/agent/test_antigravity_acp_wire.py` against the fake server, and confirm `tests/agent/test_codex_app_server_lifecycle.py` still passes.
- [x] 2.2 Implement the availability probe and config reader (`tools/external_worker_runtime.py`): `enabled` auto/true/false, resolved command path, a version probe cached by path and mtime, the tested minimum, and the timeout and cap defaults. Verify with tests for a missing binary, an old version, an unparseable version and `enabled: false`, each producing the spec's error text and making no network call.
- [x] 2.3 Implement `agent/transports/antigravity_acp_session.py` spawn plus handshake: `initialize` with `protocolVersion: 1` and empty client capabilities, then `session/new` with the owning workspace cwd and the startup timeout. Verify the `ok`, `bad_protocol`, `hang_startup` and `auth_required` modes: the last three fail before any `session/prompt`, with the spec's messages (auth error names `agy acp --login`).
- [x] 2.4 Build the child environment with `served_profile_child_env(inherit_credentials=False)` plus the Google/Gemini key strip list and the delegated-child marker. Verify with a test that sets `GEMINI_API_KEY`, `GOOGLE_API_KEY`, a Tier-1 token and a secondary-profile `.env` value, and asserts that none reach the fake server's reported env while `HOME`, `PATH` and the cwd are correct.
- [x] 2.5 Implement cancel and teardown: `session/cancel`, a bounded wait, `session/close` when advertised, then parent-first SIGTERM, snapshot reap and SIGKILL. Verify the `slow_cancel` (ends `interrupted`, clean exit), `ignore_cancel` (forced termination noted) and `spawn_grandchild` modes, with no surviving pids (psutil check).
- [x] 2.6 Add crash-orphan records under `<HERMES_HOME>/cache/external-workers/` and a startup reaper. Verify that a matching record is reaped, that a record whose pid was recycled (create_time mismatch) is left alone, and that records are removed on normal teardown.

## 3. Model and effort selection

- [x] 3.1 Implement option discovery and exact matching (by id, or case-insensitive normalised name; zero or several matches is an error listing the options) for the model and thinking-level categories, using the shape pinned in 1.2. Verify with unit tests for exact id, exact name, a substring (refused), ambiguity (refused) and an unknown value (refused, options listed).
- [x] 3.2 Implement set-and-confirm with source precedence (task → `default_model` / `default_effort` → Antigravity default) and the provenance record. Verify against the fake server:
  - defaults send no set call and record `antigravity_default`;
  - explicit values set and confirm;
  - `reject_set_option` and `echo_mismatch` fail before `session/prompt` with requested and reported values;
  - `no_effort_option` with an explicit effort fails, and without one records `unavailable`.
- [x] 3.3 Refuse any model or effort change after the first prompt. Verify that a test trying to re-select mid-session gets the refusal and that no set call is sent.

## 4. Projection, turn runtime and dispatch

- [x] 4.1 Implement `agent/transports/antigravity_acp_projector.py`: message and thought chunks become deltas, `tool_call` / `tool_call_update` become one assistant tool_call plus one tool result with deterministic ids, and `plan` becomes a progress note. Verify with `tests/agent/test_antigravity_acp_projector.py`, which asserts strict role alternation, at most one assistant and one tool entry per item, and stable ids across replay.
- [x] 4.2 Implement `agent/antigravity_runtime.py::run_antigravity_acp_turn`. The prompt content is the goal plus context only, with no system prompt or tool bridge. Add `api_mode: "antigravity_acp"` in `agent/agent_init.py`, and turn the `conversation_loop.py` external-runtime dispatch into a `{api_mode: handler}` table. Verify that a fake-server turn returns the final message, that the recorded `session/prompt` content has no tool schemas or bridge text, and that the Codex app-server tests (`tests/agent/test_codex_app_server_integration.py`) still pass.
- [x] 4.3 Map runtime failures (process exit, transport loss, turn timeout) to a terminal error naming the stage, with no retry or fallback. Verify the `crash_mid_turn` mode and a turn-timeout case: the result status is `error` / `timeout`, and no second process or other route is started.

## 5. Delegation integration and per-task effort

- [x] 5.1 Add the per-task fields `worker_runtime` (an enum, present only when the runtime is available) and `worker_model`, plus the shared `reasoning_effort`. Add all three to `RESERVED_TASK_PARAMETERS` and add the one-sentence description guidance. Verify with tests for:
  - schema deterministic bytes for the same config;
  - fields absent when disabled or unavailable, and such a task refused alone;
  - a plugin declaring a reserved name refused at schema build.
- [x] 5.2 Route `worker_runtime: antigravity` tasks to the external runtime and leave every other task's route unchanged, with no `fallback_providers` on Antigravity routes. Verify with a mixed batch (Antigravity task, Gemini API provider task, default task): only the first starts the fake `agy`, the other routes are byte-identical to the pre-change routes, and the main chat agent's model is unchanged.
- [x] 5.3 Implement native per-task `reasoning_effort` (design D6): it takes precedence over the route effort; an unsupported or unresolvable value is refused before prompting instead of being clamped or silently passed through. Verify with tests: a native Opus 5.5 child sends `medium` through the selected adapter while the parent and a sibling keep their settings; unsupported and unresolvable values send no prompt; config.yaml is unchanged afterwards.
- [ ] 5.4 Enforce concurrency (`max_workers` plus `delegation.max_concurrent_children`) and the owning workspace (session cwd or isolated worktree, configured `add_dirs` only). Verify that with the cap reached a third worker queues or is refused with the cap in the error and no extra process starts, and that the fake server receives the expected cwd.
- [x] 5.5 Map ACP permission requests to thread approvals (`choices: ["once", "deny"]`, `allow_once` / `reject_once` only, no reuse of session approval memory, no-client rule per D9, cancel → `cancelled` plus `request.cancel`). Verify the `permission` mode in each case, and assert that `allow_always` / `reject_always` are never sent, even when the user answers "session" or "always".
- [ ] 5.6 Attach provenance (runtime kind, agy version, protocol version, ACP session id, model and effort with requested, value, source and state; native children carry `kind: hermes` with effort provenance) to result entries and child transcripts, redacted. Verify with tests on completed, failed and interrupted results, checking each field and redaction of a planted secret in stderr.
- [ ] 5.7 Document the new config keys (commented) in `cli-config.yaml.example` and `hermes_cli/config.py` defaults, the delegation paragraph in `tools/AGENTS.md`, and a user page under `website/docs/` covering setup, sign-in, the no-fallback rule and terms. Verify that `python scripts/check` passes the docs and size checks, and that the documented `agy acp --login` fix matches the error text.

## 6. Threads projection and controls (gateway)

- [x] 6.1 Extend `tui_gateway/contracts/`: a `WorkerState` enum, a `WorkerRuntime` model, and optional `worker_state` / `runtime` on `SubagentSnapshot`, with `status` unchanged. Regenerate `apps/shared/src/gateway-contract.*`. Verify with `scripts/gen_gateway_contracts.py --check` and `tests/tui_gateway/contracts/` focused files.
- [ ] 6.2 Populate `worker_state` and `runtime` in registry records from observed runtime events (starting, active, waiting on an open permission, idle, terminal with reason), and set `model` to the server-reported id. Verify with roster tests through the fake server for each state, including "no guessed model while starting" and "unavailable runtime emits no running row".
- [x] 6.3 Serve the same fields on the session-authority surface (`gateway/session_ancillary.py`), and add the `threads.external_workers` capability key there and in `methods_threads.py`. Verify with tests that list a worker on both surfaces and get identical worker fields, and that the capability key is present.
- [x] 6.4 Gate steering with `VERIFIED_STEER_VERSIONS` (initially empty). Verify that `subagent.steer` on an unverified version returns a rejection with the follow-up reason and `accepting_steer: false`, and, with the fake server's `steer` mode and the version added in-test, that steer sends a concurrent `session/prompt` and reports `queued`.
- [ ] 6.5 Route `subagent.interrupt`, `/stop` and session close or reset to the runtime cancel. Verify the thread ends `interrupted`, an open approval is withdrawn via `request.cancel`, and a non-owner session's interrupt is refused with the existing ownership error.
- [x] 6.6 Implement same-session continue: a bounded idle-worker map keyed by `subagent_id` with owner checks and idle expiry, and a `subagent.continue` branch that re-attaches the live session instead of replaying history. Verify that a follow-up while idle reaches the same `acp_session_id` with `dispatched`, and that a follow-up after idle expiry, stop or simulated restart is `rejected` with "worker session ended" and starts no new session.
- [ ] 6.7 Restart and reconnect behaviour: on startup, workers from a previous process are not listed live and their units report `interrupted`, and `subagent.list` after a reconnect reflects current state. Verify with a restart-simulation test (ledger rows plus orphan records) and a reconnect test that shows `open_requests` replays an open worker approval.
- [ ] 6.8 Add "§10 External workers" to `docs/coordinator-threads.md` (fields, worker states, choices narrowing, continue and steer semantics, capability key, session-authority parity). Verify every field name in the section matches the contract models (contract test or manual diff against the generated TS).

## 7. Live release acceptance (harmless, opt-in)

- [ ] 7.1 Add `scripts/smoke/antigravity_worker_smoke.py`, a manual tool outside the test suite. It drives a real Hermes session that delegates `worker_runtime: antigravity` tasks with the prompt "Reply with exactly: ok. Do not use tools." and prints redacted provenance. Verify that `--dry-run` prints the planned steps without spawning `agy`.
- [ ] 7.2 Run the default smoke: no `worker_model` and no `reasoning_effort`. Verify the result is `ok`, the model and effort provenance are `antigravity_default` with the server-reported values, no option-set call was sent, there was no permission request, and the process exited cleanly.
- [ ] 7.3 Run the explicit smoke with the exact Neon option id from 1.2 and one explicit advertised thinking level. Then send a same-session follow-up ("Reply with exactly: ok again."), then a stop during a harmless longer prompt ("Count slowly from 1 to 200, one number per line."). Verify:
  - model is `explicit, confirmed`;
  - effort is `acknowledged` (never "applied");
  - the follow-up reuses the `acp_session_id`;
  - the stop ends `interrupted` within the cancel timeout with no orphan pids.

  Record whether a mid-turn prompt steered. Only then add the version to `VERIFIED_STEER_VERSIONS`, in a separate commit.
- [ ] 7.4 Write the results into `docs/releases/<version>.md`: agy version, both provenance blocks, the follow-up, the stop, and the steer finding. Set the tested minimum version in code to the smoked version. Verify that the release notes file exists and that the minimum constant matches.

## 8. Android Threads acceptance

- [ ] 8.1 With the Android app attached to the smoke session from 7.2 and 7.3, check:
  - the roster row shows the worker with its model and effort provenance;
  - states move live (starting → active → idle → terminal) without a refresh;
  - follow-up from the app reaches the same worker;
  - Stop works;
  - a worker approval (use a harmless permissioned action such as creating a file in a scratch dir) shows only once/deny.

  Verify by recording each check as pass or gap, with the app version, in the release notes.
- [ ] 8.2 For each gap found (design D13 G1–G4 or new): file a `hermes-android` bead or issue naming the wire fields, and for G2 either add `subagent.continue` on the session-authority surface here (with tests) or record that the app uses the legacy surface. Verify every blocking gap has a linked fix, and that the change is marked accepted only after a compatible app build passes 8.1.
- [ ] 8.3 Check the native-worker side of attached-worker-effort on Android. A native Opus 5.5 Medium worker and the Neon worker should run from the same chat: both appear live with correct model and effort provenance, an unknown default is not shown as confirmed, and Stop and follow-up address the same worker. Verify by recording the result in the release notes.

## 9. Integration checks

- [ ] 9.1 Run the focused test files from groups 1–6 together through `scripts/run_tests.sh <files>`, plus the existing delegation, Codex app-server and coordinator-threads test files they touch. Verify everything is green with no `⚠ FLAKY` entries.
- [ ] 9.2 Run `python scripts/check` and `scripts/gen_gateway_contracts.py --check`. Verify both pass (size, complexity, boundary lint, generated contracts current).
- [ ] 9.3 Run `openspec validate direct-antigravity-workers --strict`, and re-read the specs against the implemented behaviour (impl-validator). Verify validation passes and every scenario maps to a passing test or a recorded smoke or Android check.

## Workflow follow-up

- Commit locally after each verified task group (atomic commits). Pushing, release tagging and deployment follow `docs/FORK.md` and need explicit approval.
- Archive the change after review and after the Android acceptance in group 8 is satisfied, then verify the archived specs.
