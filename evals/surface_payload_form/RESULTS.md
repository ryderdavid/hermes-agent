# S0a results: Direct JSON against A2UI Express

openspec `surface-guardrails-and-baseline`, task 0.2, bead `hermes-agent-dc5.1`. Run 2026-12-07 between
10:30 and 10:40 UTC. Ten fixture cards (`cards.py`), one run per card per form per model, up to three repair
turns. 60 runs, no route errors, no reruns.

## For design.md "Step 0 results"

| Provider / model | Form | Pass@1 validation | Repair turns (mean) | Time to first control (median) | Decision |
|---|---|---|---|---|---|
| 1. Claude Opus 5.5 / Sonnet 5.5 | Direct JSON | 16/20 (80%) | 0.25 | 6.9 s | default (stays) |
| 1. Claude Opus 5.5 / Sonnet 5.5 | Express | 14/20 (70%) | 0.40 | 6.1 s | no clear win: Express Pass@1 is lower |
| 2. Codex gpt-6.2-sol | Direct JSON | 7/10 (70%) | 0.30 | 12.8 s | |
| 2. Codex gpt-6.2-sol | Express | 9/10 (90%) | 0.10 | 10.0 s | clear win by GB-D5 as written (Pass@1 no lower, fewer repairs, TTFC 22% faster); provisional, see below |
| 3. Antigravity gemini-4-neon (after `surface-mcp-bridge`) | Direct JSON | | | | default (bead dc5.23) |
| 3. Antigravity gemini-4-neon (after `surface-mcp-bridge`) | Express | | | | |

**GB-D5 verdict.** Claude stays on Direct JSON. Codex meets the clear-win rule as written, so the rule flips
it to Express. Treat the Codex flip as provisional, because the margin is small:

- It rests on two cards out of ten. Codex's Direct JSON failures were `pg_upgrade` (DecisionCard
  `recommendation` written as prose instead of a choice id) and `deploy_pipeline` (Diagram `direction`
  `top-down`). Claude made the same two mistakes in both forms. They come from gaps in the component
  guide, not from the payload form. The third, `server_metrics` (Sparkline `latest`), failed in both forms.
- The TTFC gap (12.8 s against 10.0 s) is 22%, just past the proposed 20% line. With n = 10, one slow
  run moves the median by about that much.
- Guess: a re-run with streaming on (bead dc5.21, as GB-D5 already plans) or a second pass of the ten
  cards could reverse it. If Ryder wants a stricter bar before flipping, the minimum is a second run of the
  same 20 Codex runs.

Per model, Claude Opus alone would also flip: same Pass@1 (8/10), same repairs, median TTFC 6.2 s
against 9.4 s (34% faster). Sonnet alone would not, because its Express Pass@1 was lower (6/10 against
8/10). The pooled Claude provider row decides, and it stays on Direct JSON. Whether GB-D5 is applied per
provider or per model is Ryder's call. design.md says per provider.

## How it was run, and why not on staging

The harness calls each model with the gateway's own `ui_render` tool schema and the surface guidance
section (`ui_surfaces.guidance.prompt_section(["ui_render"])`). It checks every `ui_render` call with the
gateway's own code: `ui_surfaces.service._checked_arguments`, then `ui_surfaces.a2ui.compile_surface` against
the Hermes v1 catalog. A refusal goes back to the model as the exact tool result `ui_render` returns. This
runs in the worktree at `local/epic-runner` e9020c3087 plus the harness commit.

`~/Code/hermes-epic-staging` was not used. Its README says it is "not Hermes", only a small health and
version service for practising the runner, so it cannot serve a surface turn. Calling the gateway's
validation directly is the faithful option: the same compile and validate path, with nothing else in the way.

- **Forms.** Express is the shipped `A2UI_GUIDE`, unchanged. Direct JSON is the same guide with only the
  syntax part swapped: the same worked example written as A2UI v1.0 JSON (a test checks that both examples
  compile to the same card). Each arm also gets the one guidance line task 3.3 will add ("Write every a2ui
  argument as ..."). Every run wrote the form it was asked for (60/60).
- **Routes**, through subscription sign-ins only:
  - Claude uses the `claude-subscription-directsdk-experimental` plugin's own `Client` (plugin 0.3.4,
    loaded read-only from the installed plugin). It drives the signed-in `claude` CLI 2.1.319 with the
    reasoning effort set to medium, as in the live config.
  - Codex uses `openai-codex` on `chatgpt.com/backend-api/codex`. Hermes' `ResponsesApiTransport` built
    the request and `agent.codex_headers` supplied the identity headers (`HermesAgent/0.23.0`, openai SDK
    2.54.0), with reasoning set to medium. The ChatGPT access token was read in memory from the Hermes
    auth store and was never refreshed or written back.
  - The process ran with a clean environment (`env -i`, like a supervised gateway) and with `HERMES_HOME`
    on a scratch home.
- **Measures.**
  - Pass@1 means the first reply holds a `ui_render` call that the gateway accepts.
  - Repair turns count the further model turns until a call is accepted. A run that is never valid counts
    as 3 in the mean; none of these runs failed that way.
  - Time to first control (TTFC) runs from the first request to the first accepted surface, repairs
    included. Both routes hand Hermes the tool call whole (tool arguments are not streamed into the renderer
    until `surface-streaming`), so a control can only be drawn after a valid call compiles.

### Deviations from the spec text

- GB-D7 says N = 20 per provider and form, on six prompts. Task 0.2, the bead notes and the owner decision
  of 2026-12-06 say 8 to 10 cards, one run each. The harness followed task 0.2.
- The prompt is a short identity, the surface sections and one tool (`ui_render`). It is not the full Hermes
  system prompt and tool list, so absolute latencies are lower than a live session's. Both arms got the
  same prompt.
- TTFC is measured with streaming off. This is by design: re-measuring with streaming on is dc5.21.

## Why calls were refused (first tries and repairs)

| Refusal | Runs | Cause |
|---|---|---|
| DecisionCard `recommendation` must be a choice id | Opus json + express, Sonnet json (repair) + express, Codex json | The guide lists `recommendation?` without saying it is an id |
| Diagram `direction` not in `down`, `right` | Opus json (`LR`), Sonnet express (`horizontal`), Codex json (`top-down`) | Allowed values are not in the guide |
| Text `variant` `h3` | Sonnet express (twice) | The guide lists `variant?` without values (`caption`, `body`) |
| Function call depth > 5 | Opus express, Sonnet express (repair) | The nesting limit is not in the guide |
| Sparkline `latest` 3.3 | Codex json + express | The type of `latest` is not in the guide |
| Malformed JSON (missing comma) | Sonnet json (2) | Form-specific |
| Malformed Express (stray comma) | Sonnet express (1) | Form-specific |

Most refusals are gaps in the component guide that both forms hit. Only three were syntax errors specific to
one form: two in Direct JSON and one in Express.

## Per model (GB-D5 applied per model, for reference)

| Provider / model | Form | Pass@1 validation | Repair turns (mean) | Time to first control (median) | Decision |
|---|---|---|---|---|---|
| 1. Claude claude-opus-5-5 | Direct JSON | 8/10 (80%) | 0.20 | 9.4 s |  |
| 1. Claude claude-opus-5-5 | Express | 8/10 (80%) | 0.20 | 6.2 s | switch to Express: Pass@1 no lower, median TTFC at least 20% faster |
| 1. Claude claude-sonnet-5-5 | Direct JSON | 8/10 (80%) | 0.30 | 5.5 s | default (stays) |
| 1. Claude claude-sonnet-5-5 | Express | 6/10 (60%) | 0.60 | 5.8 s | no clear win: Express Pass@1 is lower |
| 2. Codex gpt-6.2-sol | Direct JSON | 7/10 (70%) | 0.30 | 12.8 s |  |
| 2. Codex gpt-6.2-sol | Express | 9/10 (90%) | 0.10 | 10.0 s | switch to Express: Pass@1 no lower, fewer repair turns and median TTFC at least 20% faster |


## Secondary measures

| Provider | Model | Form | Runs | Route errors | Pass@1 | Mean repairs | Median TTFC | Median first-reply latency | Median first-reply output tokens | Median a2ui chars | Wrote the form asked |
|---|---|---|---|---|---|---|---|---|---|---|---|
| claude-subscription-directsdk-experimental | claude-opus-5-5 | Direct JSON | 10 | 0 | 8/10 | 0.2 | 9.385 s | 7.702 s | 850.5 | 1205.5 | 10/10 |
| claude-subscription-directsdk-experimental | claude-opus-5-5 | Express | 10 | 0 | 8/10 | 0.2 | 6.235 s | 6.214 s | 595.5 | 670.5 | 10/10 |
| claude-subscription-directsdk-experimental | claude-sonnet-5-5 | Direct JSON | 10 | 0 | 8/10 | 0.3 | 5.495 s | 4.881 s | 637 | 938.5 | 10/10 |
| claude-subscription-directsdk-experimental | claude-sonnet-5-5 | Express | 10 | 0 | 6/10 | 0.6 | 5.791 s | 4.445 s | 500 | 708 | 10/10 |
| openai-codex | gpt-6.2-sol | Direct JSON | 10 | 0 | 7/10 | 0.3 | 12.835 s | 10.671 s | 354 | 866 | 10/10 |
| openai-codex | gpt-6.2-sol | Express | 10 | 0 | 9/10 | 0.1 | 10.038 s | 8.682 s | 295.5 | 560 | 10/10 |

Median a2ui size is in characters of the `a2ui` argument. Express payloads were 25 to 45% smaller and
took fewer output tokens on every model.

## Every run

| Card (kind) | Model | Form | First try | Repairs | TTFC | Run id |
|---|---|---|---|---|---|---|
| bug_report (form) | claude-opus-5-5 | express | valid | 0 | 5.2 s | `s0a-3aa572c1e42e` |
| bug_report (form) | claude-opus-5-5 | json | valid | 0 | 7.9 s | `s0a-8475edcb68bc` |
| deploy_pipeline (diagram) | claude-opus-5-5 | express | valid | 0 | 5.9 s | `s0a-029307e56f1d` |
| deploy_pipeline (diagram) | claude-opus-5-5 | json | invalid_payload | 1 | 15.0 s | `s0a-4a81eef37cb9` |
| home_services (status) | claude-opus-5-5 | express | valid | 0 | 5.5 s | `s0a-88031eeb11b6` |
| home_services (status) | claude-opus-5-5 | json | valid | 0 | 7.4 s | `s0a-19f898d78294` |
| launch_timeline (timeline) | claude-opus-5-5 | express | valid | 0 | 6.6 s | `s0a-80627d86ea21` |
| launch_timeline (timeline) | claude-opus-5-5 | json | valid | 0 | 7.9 s | `s0a-07f6db130f30` |
| nas_compare (comparison) | claude-opus-5-5 | express | valid | 0 | 8.1 s | `s0a-9ce4b6333a94` |
| nas_compare (comparison) | claude-opus-5-5 | json | valid | 0 | 13.3 s | `s0a-99ecdb1cdcfa` |
| pg_upgrade (decision) | claude-opus-5-5 | express | invalid_payload | 1 | 12.7 s | `s0a-392c2e516ce4` |
| pg_upgrade (decision) | claude-opus-5-5 | json | invalid_payload | 1 | 14.0 s | `s0a-bd1bcabf75a3` |
| release_checklist (checklist) | claude-opus-5-5 | express | invalid_payload | 1 | 14.3 s | `s0a-66eb27c766d9` |
| release_checklist (checklist) | claude-opus-5-5 | json | valid | 0 | 13.0 s | `s0a-bbea523a50f5` |
| savings_calc (calculator) | claude-opus-5-5 | express | valid | 0 | 4.0 s | `s0a-956d20159c18` |
| savings_calc (calculator) | claude-opus-5-5 | json | valid | 0 | 5.6 s | `s0a-59111b817b02` |
| server_metrics (dashboard) | claude-opus-5-5 | express | valid | 0 | 5.7 s | `s0a-e5bf4d5ba2e6` |
| server_metrics (dashboard) | claude-opus-5-5 | json | valid | 0 | 6.4 s | `s0a-3f81e5f4d5e9` |
| weekly_steps (chart) | claude-opus-5-5 | express | valid | 0 | 8.4 s | `s0a-3802ef681414` |
| weekly_steps (chart) | claude-opus-5-5 | json | valid | 0 | 10.8 s | `s0a-9d5a62eb47f6` |
| bug_report (form) | claude-sonnet-5-5 | express | valid | 0 | 5.1 s | `s0a-914c6910ba7f` |
| bug_report (form) | claude-sonnet-5-5 | json | valid | 0 | 5.1 s | `s0a-23d9a0eb2522` |
| deploy_pipeline (diagram) | claude-sonnet-5-5 | express | valid | 0 | 4.4 s | `s0a-3cce10119021` |
| deploy_pipeline (diagram) | claude-sonnet-5-5 | json | malformed_json | 1 | 11.4 s | `s0a-2eed5c93ade9` |
| home_services (status) | claude-sonnet-5-5 | express | invalid_express | 1 | 6.9 s | `s0a-9e722a2cab9a` |
| home_services (status) | claude-sonnet-5-5 | json | valid | 0 | 4.4 s | `s0a-eac2bcca7fbf` |
| launch_timeline (timeline) | claude-sonnet-5-5 | express | invalid_express | 1 | 12.1 s | `s0a-da58db7a4fec` |
| launch_timeline (timeline) | claude-sonnet-5-5 | json | valid | 0 | 4.7 s | `s0a-ae9ea07fa34e` |
| nas_compare (comparison) | claude-sonnet-5-5 | express | valid | 0 | 5.3 s | `s0a-83dee0738cd3` |
| nas_compare (comparison) | claude-sonnet-5-5 | json | valid | 0 | 6.3 s | `s0a-b5120c055009` |
| pg_upgrade (decision) | claude-sonnet-5-5 | express | invalid_payload | 1 | 8.5 s | `s0a-ad68bf0c217c` |
| pg_upgrade (decision) | claude-sonnet-5-5 | json | malformed_json | 2 | 16.6 s | `s0a-cc5272ae27c7` |
| release_checklist (checklist) | claude-sonnet-5-5 | express | malformed_express | 3 | 17.2 s | `s0a-8fa8acec46b0` |
| release_checklist (checklist) | claude-sonnet-5-5 | json | valid | 0 | 5.9 s | `s0a-f9b32aedfc1c` |
| savings_calc (calculator) | claude-sonnet-5-5 | express | valid | 0 | 4.1 s | `s0a-82b2b4a2edd9` |
| savings_calc (calculator) | claude-sonnet-5-5 | json | valid | 0 | 4.2 s | `s0a-836fe86cae2e` |
| server_metrics (dashboard) | claude-sonnet-5-5 | express | valid | 0 | 4.5 s | `s0a-c8f5ab5e3206` |
| server_metrics (dashboard) | claude-sonnet-5-5 | json | valid | 0 | 4.3 s | `s0a-177334b5fc82` |
| weekly_steps (chart) | claude-sonnet-5-5 | express | valid | 0 | 6.3 s | `s0a-a90d130d49fd` |
| weekly_steps (chart) | claude-sonnet-5-5 | json | valid | 0 | 6.4 s | `s0a-26679c8f7e70` |
| bug_report (form) | gpt-6.2-sol | express | valid | 0 | 7.8 s | `s0a-f49de74c40d4` |
| bug_report (form) | gpt-6.2-sol | json | valid | 0 | 9.5 s | `s0a-434756782756` |
| deploy_pipeline (diagram) | gpt-6.2-sol | express | valid | 0 | 8.1 s | `s0a-71e77eaad6b3` |
| deploy_pipeline (diagram) | gpt-6.2-sol | json | invalid_payload | 1 | 21.6 s | `s0a-40bc2ba49898` |
| home_services (status) | gpt-6.2-sol | express | valid | 0 | 11.5 s | `s0a-77c8542798f9` |
| home_services (status) | gpt-6.2-sol | json | valid | 0 | 9.0 s | `s0a-575b35015037` |
| launch_timeline (timeline) | gpt-6.2-sol | express | valid | 0 | 9.0 s | `s0a-bad60c107656` |
| launch_timeline (timeline) | gpt-6.2-sol | json | valid | 0 | 18.1 s | `s0a-ddd38085cb19` |
| nas_compare (comparison) | gpt-6.2-sol | express | valid | 0 | 12.1 s | `s0a-31cbfb12b885` |
| nas_compare (comparison) | gpt-6.2-sol | json | valid | 0 | 13.0 s | `s0a-0cebbaff49de` |
| pg_upgrade (decision) | gpt-6.2-sol | express | valid | 0 | 11.1 s | `s0a-a7c3901aeefe` |
| pg_upgrade (decision) | gpt-6.2-sol | json | invalid_payload | 1 | 16.2 s | `s0a-20dfc6f49118` |
| release_checklist (checklist) | gpt-6.2-sol | express | valid | 0 | 12.0 s | `s0a-16b221c5f9ba` |
| release_checklist (checklist) | gpt-6.2-sol | json | valid | 0 | 12.6 s | `s0a-591ca4ebc739` |
| savings_calc (calculator) | gpt-6.2-sol | express | valid | 0 | 4.4 s | `s0a-86393bb45363` |
| savings_calc (calculator) | gpt-6.2-sol | json | valid | 0 | 7.0 s | `s0a-26a734d42f9e` |
| server_metrics (dashboard) | gpt-6.2-sol | express | invalid_payload | 1 | 15.9 s | `s0a-03ac61a7992e` |
| server_metrics (dashboard) | gpt-6.2-sol | json | invalid_payload | 1 | 16.2 s | `s0a-97d36d0caabf` |
| weekly_steps (chart) | gpt-6.2-sol | express | valid | 0 | 8.4 s | `s0a-c5f34e78c91c` |
| weekly_steps (chart) | gpt-6.2-sol | json | valid | 0 | 11.9 s | `s0a-f6b780d4c425` |

## Run receipts

| Run file | Route | Model | Client version | First start (UTC) | Last finish (UTC) |
|---|---|---|---|---|---|
| `runs/claude-opus-5-5.jsonl` | claude-subscription-directsdk-experimental | claude-opus-5-5 | claude 2.1.319 (Claude Code); plugin 0.3.4 | 2026-12-07T10:30:10.254Z | 2026-12-07T10:33:07.970Z |
| `runs/claude-sonnet-5-5.jsonl` | claude-subscription-directsdk-experimental | claude-sonnet-5-5 | claude 2.1.319 (Claude Code); plugin 0.3.4 | 2026-12-07T10:33:13.557Z | 2026-12-07T10:35:37.511Z |
| `runs/codex-gpt-6.2-sol.jsonl` | openai-codex | gpt-6.2-sol | HermesAgent/0.23.0 (openai 2.54.0) | 2026-12-07T10:35:44.457Z | 2026-12-07T10:39:39.858Z |
| `runs/smoke/*.jsonl` (route check; not counted) | both routes, `savings_calc` card | claude-sonnet-5-5, gpt-6.2-sol | as above | 2026-12-07T10:29:07.674Z | 2026-12-07T10:29:45.179Z |

Each line in a run file records the run id, card, form, route, model, client version, start and finish
times, and every attempt: latency, input and output tokens, refusal code and message, and the upstream
request id (Claude `req_...`, Codex `resp_...`). Prompts and payloads are not stored, because the fixtures
are in `cards.py`.

Re-run: `scripts/run-in-hermes-env python3 -m evals.surface_payload_form.run live --route claude|codex --model <id>`,
then `... run report evals/surface_payload_form/runs/*.jsonl`. Run it in a clean environment (`env -i HOME USER
LOGNAME PATH LANG TMPDIR`). An inherited `ANTHROPIC_BASE_URL` makes the DirectSDK plugin refuse the call.
