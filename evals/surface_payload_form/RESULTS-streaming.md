# Step 0 with streaming on: Direct JSON against A2UI Express

openspec `surface-streaming` task 4.1 (design SS9), bead `hermes-agent-dc5.21`. It re-runs the
`surface-guardrails-and-baseline` Step 0 harness (task 0.2, first run in `RESULTS.md`) with streaming on and
applies GB-D5 to the new numbers. Run 2026-12-07 between 20:35 and 20:43 UTC. Ten fixture cards, one run per
card per form per model, up to three repair turns. 60 runs, no route errors, no reruns. Antigravity is not in
this run: it has no route that streams to Hermes, and its row is bead dc5.23.

## For design.md "Step 0 results" (streaming on)

Time to first control here is the first control that stays: the first streamed part of the turn whose call the
gateway accepts (or the accepted surface, if that turn streamed nothing). "Accepted surface" is when the
gateway accepted the call; it is what time to first control was with streaming off, for these same runs.

| Provider / model | Form | Pass@1 validation | Repair turns (mean) | Time to first control (median, streaming on) | Time to first streamed part (median) | Accepted surface (median) | Decision, 20% line adopted | Decision, 20% line not adopted |
|---|---|---|---|---|---|---|---|---|
| 1. Claude Opus 5.5 / Sonnet 5.5 | Direct JSON | 17/20 (85%) | 0.25 | 4.6 s | 4.3 s | 7.9 s | | |
| 1. Claude Opus 5.5 / Sonnet 5.5 | Express | 18/20 (90%) | 0.10 | 3.8 s | 3.5 s | 5.4 s | switch to Express: Pass@1 no lower, fewer repair turns (TTFC 18% faster, short of 20%) | switch to Express: Pass@1 no lower, fewer repair turns |
| 2. Codex gpt-6.2-sol | Direct JSON | 9/10 (90%) | 0.10 | 4.7 s | 4.6 s | 10.0 s | | |
| 2. Codex gpt-6.2-sol | Express | 10/10 (100%) | 0.00 | 4.3 s | 4.3 s | 7.8 s | switch to Express: Pass@1 no lower, fewer repair turns (TTFC 10% faster) | switch to Express: Pass@1 no lower, fewer repair turns |
| 3. Antigravity gemini-4-neon (after `surface-mcp-bridge`) | Direct JSON | | | | | | default (bead dc5.23) | |
| 3. Antigravity gemini-4-neon (after `surface-mcp-bridge`) | Express | | | | | | | |

**GB-D5 verdict with streaming on: both providers flip to Express under both readings of the 20% line.** In
both cases the win comes from fewer repair turns, not speed, so whether the owner adopts the 20% line does not
change the outcome here. The margins are thin:

- **Claude.** Express needed 2 repair turns in 20 runs, Direct JSON 5. With streaming, Express's first control
  that stays is 18% faster (3.8 s against 4.6 s), short of 20%. Measured at the accepted surface, as with
  streaming off, Express would be 32% faster (5.4 s against 7.9 s).
- **Codex.** The whole difference is one card: Direct JSON's `bug_report` wrote a TextField variant
  `multiline` (allowed: `longText`, `number`, `shortText`, `obscured`) and needed one repair. Streaming TTFC is
  only 10% faster with Express. At the accepted surface it is 22% faster (7.8 s against 10.0 s).
- **Per model, the result flips from the first run.** In `RESULTS.md` (streaming off) Opus alone would have
  moved to Express and Sonnet would not. Here Sonnet alone moves (Express 10/10 against 7/10, 31% faster) and
  Opus stays (Express 8/10 against 10/10). With n = 10 per arm, per-model results swing on two or three cards.
  The provider rows decide, as design.md says.
- Guess: a second pass of the same 60 runs could reverse either provider. If Ryder wants a stricter bar before
  changing `ui_surfaces.payload_forms`, that second pass is the minimum. This bead does not change the config.

## What streaming changed

- **Streaming roughly halves time to first control in both forms.** Medians, accepted surface to first control
  that stays: Claude Direct JSON 7.9 s to 4.6 s, Claude Express 5.4 s to 3.8 s, Codex Direct JSON 10.0 s to
  4.7 s, Codex Express 7.8 s to 4.3 s. Every accepted turn streamed at least one part (60/60).
- **Streaming narrows the gap between the forms.** Express's TTFC advantage falls from 32% to 18% on Claude and
  from 22% to 10% on Codex. Express payloads are still 25 to 45% shorter, so the call finishes sooner. But
  Direct JSON in the new order sends its root early, while Express often sends nothing until a whole statement
  ends.
- **Express streams per statement.** When a model writes the whole card as one statement (for example
  `root = Card(DecisionCard(...))`), the SDK's first message arrives with the last characters of the
  arguments, so streaming gains nothing. This happened in 5 of 30 accepted Express turns (Opus and Sonnet
  `pg_upgrade`, Sonnet `weekly_steps` and `deploy_pipeline`, Codex `nas_compare`). For those runs the first
  control that stays matches the accepted surface (for example 3.7 s against 3.8 s). No Direct JSON turn did
  this, because the guidance puts the root alone in `createSurface`.
- **A first part is often just the root**: an empty Card frame, with the content behind it in one large
  component (a DecisionCard, Diagram or Chart) that arrives near the end. The probe did not record which
  components each part carried, so these numbers do not say when the first *content* control appeared. That is
  open; see Limits.

## How it was run

- **Code.** Worktree `bead/dc5-21` at `193bcd02c7` (base `local/epic-runner` `3a985378f6`: surface streaming
  dc5.20, catalog v1.1, the streamable-order guidance dc5.25), plus the harness changes in that commit.
- **Streaming path, in process.** The harness gives each model turn an `agent.tool_arg_stream` listener
  (`stream_probe.StreamProbe`), as `tui_gateway/methods_surfaces.py` attaches one to a session agent. Each
  route feeds the gateway's own stream consumer: for the DirectSDK plugin's chunks, the chat-completions
  `_ToolCallAccumulator`; for Codex's Responses events, `_consume_codex_event_stream`. Each `ui_render` call's
  fragments go to `ui_surfaces.streaming.SurfaceStream` (the A2UI SDK's `open_stream`, 50 ms batching), as
  `_surface_stream_fragment` feeds them. Each part `SurfaceStream.feed` returns is one `ui.surface.stream`
  event the gateway would send. The card resolves as a new surface at revision 1 against catalog v1.1, as for
  a v1.1 viewer. Acceptance is still `_checked_arguments` plus `compile_surface`, as in `RESULTS.md`. Both
  routes pass the gateway's own gate (`_surface_stream_route_ok`): the plugin declares
  `streams_tool_arguments`, and Codex is not a `process://` route.
- **Measures**, from the first request of the run:
  - Time to first streamed part: the first `ui.surface.stream` part of any turn. A part from a refused turn
    counts here, because the user saw it before it was withdrawn.
  - Time to first control that stays: the first part of the accepted turn, or the accepted surface if that
    turn streamed nothing.
  - Accepted surface: when the call was accepted, as `ttfc_s` was in `RESULTS.md`.
  - Pass@1 and repair turns are unchanged from `RESULTS.md`.
  - Each attempt in a run file also records when the first argument fragment arrived and when the SDK emitted
    its first message. It records parts, messages and fragments, whether the stream stopped early, and how
    many argument characters had arrived when the call's `name` was known and when the first message came.
- **Prompts.** Express gets the shipped `A2UI_GUIDE` unchanged. The Direct JSON tool guide swaps only the
  syntax part, as before, now in the streamable order: `createSurface` with only the root and `dataModel`, then
  one `updateComponents`, parents before children. Its rules mirror the shipped ones, including the nesting
  limit and the v1.1 honesty line (`provenance`, `unit`, `as_of`). The old split silently dropped the honesty
  line from the Direct JSON arm. The system prompt is now the gateway's own per-form section
  (`prompt_section(..., payload_form=...)`, dc5.4 and dc5.25). This replaces the stand-in form line the first
  run used, so the arms differ only in their "Writing a card" section and tool guide.
- **Routes**, through subscription sign-ins only, as in `RESULTS.md`:
  - Claude: the `claude-subscription-directsdk-experimental` plugin 0.3.4. It now loads from the copy vendored
    in this repo (with the dc5.20 argument-delta patch), not from `~/.hermes/plugins`. It drives the signed-in
    `claude` CLI 2.1.319 with reasoning effort set to medium.
  - Codex: `openai-codex` on `chatgpt.com/backend-api/codex`, built by Hermes' `ResponsesApiTransport`, with
    `HermesAgent/0.23.0` and openai 2.54.0 headers and reasoning set to medium. The access token was read in
    memory from the Hermes auth store; it was not refreshed or written.
  - No API keys and no metered routes. Each process ran under `env -i` (HOME, USER, LOGNAME, PATH, LANG and
    TMPDIR only), with `HERMES_HOME` on a scratch home outside `~/.hermes`.

### Differences from the first run that are not streaming

These rows are not a clean streaming on/off pair against `RESULTS.md`. Since that run, the guide gained the
catalog facts behind most of its refusals: DecisionCard `recommendation` is a choice id, Diagram `direction` is
`down|right`, Text `variant` is `caption|body`, Sparkline `latest` is text, and calls nest at most 5 deep. The
guide also gained the v1.1 honesty fields and the streamable order. Pass@1 moved accordingly: Claude Direct
JSON went from 80% to 85% and Express from 70% to 90%; Codex Direct JSON from 70% to 90% and Express from 90%
to 100%. Streaming does not change what the model writes. Claude's plugin runs the same CLI either way, and
Codex always streams. For the speed effect of streaming alone, compare the "Accepted surface" and "Time to first
control" columns of this run, which come from the same model turns.

In the live gateway, both forms get the same tool description (Express syntax and example), and only the
system prompt section differs. The harness gives the Direct JSON arm its own tool guide, as the first run did,
so that each form is measured with its own syntax.

## Why calls were refused (first tries and repairs)

| Refusal | Runs | Cause |
|---|---|---|
| TextField check written with `call` and no `condition` | Opus express, Sonnet json (`bug_report`) | The guide lists checks (`required`, ...) without how a TextField carries them |
| Malformed JSON (missing comma) | Sonnet json `pg_upgrade` (twice), `deploy_pipeline` (twice) | Form-specific |
| Diagram node `shape` `circle` | Opus express | Allowed shapes (`box`, `pill`, `diamond`) are not in the guide |
| TextField `variant` `multiline` | Codex json | Allowed variants (`longText`, `number`, `shortText`, `obscured`) are not in the guide |

Two of the four causes are guide gaps that either form can hit (TextField checks, `shape`, `variant`); the
fourth, malformed JSON, is Sonnet in Direct JSON only. These are Discoveries for the guide, not for this bead.

## Per model (GB-D5 applied per model, for reference)

| Provider / model | Form | Pass@1 validation | Repair turns (mean) | Time to first control (median, streaming on) | Time to first streamed part (median) | Accepted surface (median) | Accepted turn streamed | Decision, 20% line adopted | Decision, 20% line not adopted |
|---|---|---|---|---|---|---|---|---|---|
| 1. Claude claude-opus-5-5 | Direct JSON | 10/10 (100%) | 0.00 | 4.7 s | 4.7 s | 8.1 s | 10/10 | default (stays) | default (stays) |
| 1. Claude claude-opus-5-5 | Express | 8/10 (80%) | 0.20 | 6.3 s | 4.6 s | 8.2 s | 10/10 | no clear win: Express Pass@1 is lower | no clear win: Express Pass@1 is lower |
| 1. Claude claude-sonnet-5-5 | Direct JSON | 7/10 (70%) | 0.50 | 3.4 s | 2.7 s | 5.3 s | 10/10 |  |  |
| 1. Claude claude-sonnet-5-5 | Express | 10/10 (100%) | 0.00 | 2.3 s | 2.3 s | 3.8 s | 10/10 | switch to Express: Pass@1 no lower, fewer repair turns and median TTFC at least 20% faster | switch to Express: Pass@1 no lower, fewer repair turns |
| 2. Codex gpt-6.2-sol | Direct JSON | 9/10 (90%) | 0.10 | 4.7 s | 4.6 s | 10.0 s | 10/10 |  |  |
| 2. Codex gpt-6.2-sol | Express | 10/10 (100%) | 0.00 | 4.3 s | 4.3 s | 7.8 s | 10/10 | switch to Express: Pass@1 no lower, fewer repair turns | switch to Express: Pass@1 no lower, fewer repair turns |


## Secondary measures


| Provider | Model | Form | Runs | Route errors | Pass@1 | Mean repairs | Median TTFC | Median first-reply latency | Median first-reply output tokens | Median a2ui chars | Wrote the form asked |
|---|---|---|---|---|---|---|---|---|---|---|---|
| claude-subscription-directsdk-experimental | claude-opus-5-5 | Direct JSON | 10 | 0 | 10/10 | 0 | 8.065 s | 8.055 s | 850 | 1237.5 | 10/10 |
| claude-subscription-directsdk-experimental | claude-opus-5-5 | Express | 10 | 0 | 8/10 | 0.2 | 8.218 s | 6.619 s | 649 | 723 | 10/10 |
| claude-subscription-directsdk-experimental | claude-sonnet-5-5 | Direct JSON | 10 | 0 | 7/10 | 0.5 | 5.303 s | 4.46 s | 692 | 915.5 | 10/10 |
| claude-subscription-directsdk-experimental | claude-sonnet-5-5 | Express | 10 | 0 | 10/10 | 0 | 3.788 s | 3.772 s | 512 | 671 | 10/10 |
| openai-codex | gpt-6.2-sol | Direct JSON | 10 | 0 | 9/10 | 0.1 | 10.017 s | 10.009 s | 419 | 920 | 10/10 |
| openai-codex | gpt-6.2-sol | Express | 10 | 0 | 10/10 | 0 | 7.773 s | 7.732 s | 335.5 | 628.5 | 10/10 |


Medians across the first try: the first `ui_render` argument fragment arrived after 3.9 s (Opus, Direct JSON),
3.2 s (Opus, Express), 1.3 s and 1.2 s (Sonnet), 2.2 s and 2.1 s (Codex). The call's `name` was known within
the first 25 to 52 argument characters on every run, so the gateway's wait for the name before it resolves the
card never held a stream back. Four first tries stopped streaming early because the SDK refused the payload
mid-stream: Opus Express twice, Sonnet Direct JSON once and Codex Direct JSON once. The compile then refused
each of them (`invalid_payload`). Sonnet's malformed-JSON first tries streamed no part at all.

## Every run

| Card (kind) | Model | Form | First try | Repairs | First streamed part | First control that stays | Accepted surface | Parts (first turn / accepted turn) | Run id |
|---|---|---|---|---|---|---|---|---|---|
| bug_report (form) | claude-opus-5-5 | express | invalid_payload | 1 | 3.0 s | 8.5 s | 10.2 s | 1 / 6 | `s0s-016eaa26aea7` |
| bug_report (form) | claude-opus-5-5 | json | valid | 0 | 4.7 s | 4.7 s | 8.1 s | 8 / 8 | `s0s-45333a98b9c7` |
| deploy_pipeline (diagram) | claude-opus-5-5 | express | invalid_payload | 1 | 2.8 s | 9.7 s | 12.5 s | 1 / 2 | `s0s-1268091a8ad2` |
| deploy_pipeline (diagram) | claude-opus-5-5 | json | valid | 0 | 4.0 s | 4.0 s | 7.0 s | 2 / 2 | `s0s-0279f45fca05` |
| home_services (status) | claude-opus-5-5 | express | valid | 0 | 3.9 s | 3.9 s | 6.2 s | 11 / 11 | `s0s-ed3217aa5abb` |
| home_services (status) | claude-opus-5-5 | json | valid | 0 | 3.5 s | 3.5 s | 7.5 s | 15 / 15 | `s0s-07a2ff8f1373` |
| launch_timeline (timeline) | claude-opus-5-5 | express | valid | 0 | 5.4 s | 5.4 s | 7.1 s | 11 / 11 | `s0s-5cab7f89bf25` |
| launch_timeline (timeline) | claude-opus-5-5 | json | valid | 0 | 6.3 s | 6.3 s | 9.1 s | 10 / 10 | `s0s-d062d9010e33` |
| nas_compare (comparison) | claude-opus-5-5 | express | valid | 0 | 7.0 s | 7.0 s | 10.6 s | 5 / 5 | `s0s-da99a960c111` |
| nas_compare (comparison) | claude-opus-5-5 | json | valid | 0 | 7.0 s | 7.0 s | 11.2 s | 4 / 4 | `s0s-dc68fcfad8f0` |
| pg_upgrade (decision) | claude-opus-5-5 | express | valid | 0 | 7.5 s | 7.5 s | 7.7 s | 1 / 1 | `s0s-ca93602a3d2d` |
| pg_upgrade (decision) | claude-opus-5-5 | json | valid | 0 | 4.6 s | 4.6 s | 7.8 s | 2 / 2 | `s0s-5d8616e7db7a` |
| release_checklist (checklist) | claude-opus-5-5 | express | valid | 0 | 6.7 s | 6.7 s | 8.8 s | 13 / 13 | `s0s-6fd9592df143` |
| release_checklist (checklist) | claude-opus-5-5 | json | valid | 0 | 6.4 s | 6.4 s | 12.4 s | 13 / 13 | `s0s-1135fb3d15e0` |
| savings_calc (calculator) | claude-opus-5-5 | express | valid | 0 | 2.8 s | 2.8 s | 4.0 s | 7 / 7 | `s0s-2c94f76cc005` |
| savings_calc (calculator) | claude-opus-5-5 | json | valid | 0 | 3.0 s | 3.0 s | 5.0 s | 5 / 5 | `s0s-ea5b40bf75a0` |
| server_metrics (dashboard) | claude-opus-5-5 | express | valid | 0 | 3.3 s | 3.3 s | 5.4 s | 6 / 6 | `s0s-f65c4af4942d` |
| server_metrics (dashboard) | claude-opus-5-5 | json | valid | 0 | 4.7 s | 4.7 s | 8.0 s | 9 / 9 | `s0s-c53afbf97765` |
| weekly_steps (chart) | claude-opus-5-5 | express | valid | 0 | 5.9 s | 5.9 s | 9.8 s | 6 / 6 | `s0s-6e646f45ae8e` |
| weekly_steps (chart) | claude-opus-5-5 | json | valid | 0 | 5.5 s | 5.5 s | 9.8 s | 6 / 6 | `s0s-2c95765027cd` |
| bug_report (form) | claude-sonnet-5-5 | express | valid | 0 | 2.0 s | 2.0 s | 3.4 s | 6 / 6 | `s0s-d0293dde28d3` |
| bug_report (form) | claude-sonnet-5-5 | json | invalid_payload | 1 | 2.1 s | 7.6 s | 10.1 s | 2 / 8 | `s0s-bdfc6430cbd6` |
| deploy_pipeline (diagram) | claude-sonnet-5-5 | express | valid | 0 | 3.7 s | 3.7 s | 3.8 s | 1 / 1 | `s0s-128bd80c69d5` |
| deploy_pipeline (diagram) | claude-sonnet-5-5 | json | malformed_json | 2 | 7.1 s | 12.3 s | 14.2 s | 0 / 2 | `s0s-e2fa5cb365d8` |
| home_services (status) | claude-sonnet-5-5 | express | valid | 0 | 2.2 s | 2.2 s | 3.2 s | 8 / 8 | `s0s-23be04e65c41` |
| home_services (status) | claude-sonnet-5-5 | json | valid | 0 | 2.2 s | 2.2 s | 4.0 s | 9 / 9 | `s0s-fe33784fe5f3` |
| launch_timeline (timeline) | claude-sonnet-5-5 | express | valid | 0 | 2.3 s | 2.3 s | 3.7 s | 5 / 5 | `s0s-638a3d971efc` |
| launch_timeline (timeline) | claude-sonnet-5-5 | json | valid | 0 | 2.2 s | 2.2 s | 4.3 s | 9 / 9 | `s0s-b5fab6bdc810` |
| nas_compare (comparison) | claude-sonnet-5-5 | express | valid | 0 | 4.1 s | 4.1 s | 6.0 s | 2 / 2 | `s0s-6e208aacb561` |
| nas_compare (comparison) | claude-sonnet-5-5 | json | valid | 0 | 3.1 s | 3.1 s | 5.0 s | 3 / 3 | `s0s-d95a4bff9e2c` |
| pg_upgrade (decision) | claude-sonnet-5-5 | express | valid | 0 | 3.7 s | 3.7 s | 3.8 s | 1 / 1 | `s0s-43cf6650fe24` |
| pg_upgrade (decision) | claude-sonnet-5-5 | json | malformed_json | 2 | 7.6 s | 13.5 s | 15.0 s | 0 / 2 | `s0s-eef6b548e028` |
| release_checklist (checklist) | claude-sonnet-5-5 | express | valid | 0 | 2.2 s | 2.2 s | 3.8 s | 10 / 10 | `s0s-55165f40f5ae` |
| release_checklist (checklist) | claude-sonnet-5-5 | json | valid | 0 | 5.4 s | 5.4 s | 8.2 s | 10 / 10 | `s0s-391426247f1d` |
| savings_calc (calculator) | claude-sonnet-5-5 | express | valid | 0 | 2.3 s | 2.3 s | 2.8 s | 2 / 2 | `s0s-35eff885bf6b` |
| savings_calc (calculator) | claude-sonnet-5-5 | json | valid | 0 | 2.2 s | 2.2 s | 3.5 s | 5 / 5 | `s0s-115bbe06c446` |
| server_metrics (dashboard) | claude-sonnet-5-5 | express | valid | 0 | 2.1 s | 2.1 s | 3.8 s | 7 / 7 | `s0s-0b1f3b16cd03` |
| server_metrics (dashboard) | claude-sonnet-5-5 | json | valid | 0 | 2.1 s | 2.1 s | 4.6 s | 8 / 8 | `s0s-3c1f75a7044e` |
| weekly_steps (chart) | claude-sonnet-5-5 | express | valid | 0 | 5.3 s | 5.3 s | 5.4 s | 1 / 1 | `s0s-f66c1c3028b8` |
| weekly_steps (chart) | claude-sonnet-5-5 | json | valid | 0 | 3.6 s | 3.6 s | 5.6 s | 2 / 2 | `s0s-7bf13816ae8b` |
| bug_report (form) | gpt-6.2-sol | express | valid | 0 | 3.8 s | 3.8 s | 7.0 s | 6 / 6 | `s0s-2a58c11e0530` |
| bug_report (form) | gpt-6.2-sol | json | invalid_payload | 1 | 4.6 s | 14.2 s | 20.1 s | 4 / 8 | `s0s-9d50bb4984fd` |
| deploy_pipeline (diagram) | gpt-6.2-sol | express | valid | 0 | 3.4 s | 3.4 s | 9.0 s | 2 / 2 | `s0s-e385b5b28d9f` |
| deploy_pipeline (diagram) | gpt-6.2-sol | json | valid | 0 | 3.7 s | 3.7 s | 9.0 s | 2 / 2 | `s0s-b35a7a10aeec` |
| home_services (status) | gpt-6.2-sol | express | valid | 0 | 4.9 s | 4.9 s | 7.5 s | 7 / 7 | `s0s-758fd3219ff1` |
| home_services (status) | gpt-6.2-sol | json | valid | 0 | 4.4 s | 4.4 s | 8.8 s | 8 / 8 | `s0s-483b368659e7` |
| launch_timeline (timeline) | gpt-6.2-sol | express | valid | 0 | 4.2 s | 4.2 s | 8.2 s | 3 / 3 | `s0s-77603dc6b432` |
| launch_timeline (timeline) | gpt-6.2-sol | json | valid | 0 | 4.2 s | 4.2 s | 8.9 s | 4 / 4 | `s0s-3ca073c1efcd` |
| nas_compare (comparison) | gpt-6.2-sol | express | valid | 0 | 10.1 s | 10.1 s | 10.2 s | 1 / 1 | `s0s-598fa4cd81bd` |
| nas_compare (comparison) | gpt-6.2-sol | json | valid | 0 | 6.6 s | 6.6 s | 13.5 s | 2 / 2 | `s0s-e1ec30e05208` |
| pg_upgrade (decision) | gpt-6.2-sol | express | valid | 0 | 4.0 s | 4.0 s | 7.5 s | 2 / 2 | `s0s-5203605b2cdc` |
| pg_upgrade (decision) | gpt-6.2-sol | json | valid | 0 | 4.6 s | 4.6 s | 10.1 s | 2 / 2 | `s0s-6cac5ee776cd` |
| release_checklist (checklist) | gpt-6.2-sol | express | valid | 0 | 4.4 s | 4.4 s | 7.3 s | 3 / 3 | `s0s-15dc28ef310a` |
| release_checklist (checklist) | gpt-6.2-sol | json | valid | 0 | 8.0 s | 8.0 s | 13.9 s | 10 / 10 | `s0s-087fd79e71aa` |
| savings_calc (calculator) | gpt-6.2-sol | express | valid | 0 | 3.4 s | 3.4 s | 5.1 s | 4 / 4 | `s0s-d2a32d6ac2c3` |
| savings_calc (calculator) | gpt-6.2-sol | json | valid | 0 | 4.0 s | 4.0 s | 7.6 s | 5 / 5 | `s0s-cf1189f37e0c` |
| server_metrics (dashboard) | gpt-6.2-sol | express | valid | 0 | 4.3 s | 4.3 s | 8.0 s | 5 / 5 | `s0s-b912c9ef9905` |
| server_metrics (dashboard) | gpt-6.2-sol | json | valid | 0 | 4.8 s | 4.8 s | 9.9 s | 6 / 6 | `s0s-b75da5a5936a` |
| weekly_steps (chart) | gpt-6.2-sol | express | valid | 0 | 5.9 s | 5.9 s | 10.8 s | 2 / 2 | `s0s-9eeb656f0203` |
| weekly_steps (chart) | gpt-6.2-sol | json | valid | 0 | 6.8 s | 6.8 s | 11.9 s | 2 / 2 | `s0s-e47a13b47e2c` |

## Run receipts

| Run file | Route | Model | Client version | First start (UTC) | Last finish (UTC) |
|---|---|---|---|---|---|
| `runs/streaming/claude-claude-opus-5-5-20261207T203517Z.jsonl` | claude-subscription-directsdk-experimental | claude-opus-5-5 | claude 2.1.319 (Claude Code); plugin 0.3.4 (vendored) | 2026-12-07T20:35:17.991Z | 2026-12-07T20:38:06.259Z |
| `runs/streaming/claude-claude-sonnet-5-5-20261207T203811Z.jsonl` | claude-subscription-directsdk-experimental | claude-sonnet-5-5 | claude 2.1.319 (Claude Code); plugin 0.3.4 (vendored) | 2026-12-07T20:38:11.602Z | 2026-12-07T20:40:05.717Z |
| `runs/streaming/codex-gpt-6.2-sol-20261207T204010Z.jsonl` | openai-codex | gpt-6.2-sol | HermesAgent/0.23.0 (openai 2.54.0) | 2026-12-07T20:40:10.369Z | 2026-12-07T20:43:24.694Z |
| `runs/streaming/smoke/*.jsonl` (route check; not counted) | both routes, `savings_calc` and `home_services` cards | claude-sonnet-5-5, gpt-6.2-sol | as above | 2026-12-07T20:33:04.100Z | 2026-12-07T20:34:17.734Z |

Each line in a run file records the run id (`s0s-...`), card, form, route, model, client version, start and
finish times, and every attempt: latency, tokens, refusal code and message, upstream request id (Claude
`req_...`, Codex `resp_...`), and the streaming measures above. Prompts and payloads are not stored. The first
smoke line (`s0s-6785f1370f82`) predates the character-count fields.

Re-run, in a clean environment (`env -i HOME USER LOGNAME PATH LANG TMPDIR`; an inherited
`ANTHROPIC_BASE_URL` makes the DirectSDK plugin refuse):
`scripts/run-in-hermes-env python3 -m evals.surface_payload_form.run live --route claude|codex --model <id> --streaming`,
then `... run report --streaming evals/surface_payload_form/runs/streaming/*.jsonl`.

## Limits

- The probe did not record which components each part carried. "First streamed part" is often only the root
  frame. Time to the first part that carries content (anything but Card, Column, Row or List) needs one more
  field and a re-run. Guess: the Express advantage would grow on that measure for cards built from many small
  statements, and shrink for one-statement cards.
- The parts are measured in process. Delivery to the app and the app's draw (at most one apply per frame) are
  not included. They add the same transport delay to both forms.
- The prompt is the short identity plus the surface sections and `ui_render`, not the full Hermes system prompt
  and tool list, as in `RESULTS.md`. Absolute times are lower than a live session's.
