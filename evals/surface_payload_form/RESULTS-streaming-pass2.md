# Step 0 with streaming on, second pass: Direct JSON against A2UI Express

Bead `hermes-agent-dc5.30`. Ryder asked for a second pass before `ui_surfaces.payload_forms` changes. This repeats
the 60 runs of `RESULTS-streaming.md` (bead dc5.21) with the same harness, streaming on: ten fixture cards, one
run per card per form per model, up to three repair turns, Claude Opus 5.5 and Sonnet 5.5, Codex gpt-6.2-sol. Run
2026-12-07 between 22:36 and 22:44 UTC, two hours after the first pass. 60 runs, no route errors, no reruns.

## Answer

**Both passes agree on the decision: under GB-D5 both providers move to Express, under both readings of the 20%
line, in pass 1, in pass 2 and on the pooled numbers.** Every time the reason is the same: Express's Pass@1 is
no lower and it needs fewer repair turns. The 20% line never decides it, because Express is never 20% faster at
the first control that stays. So adopting or dropping the line does not change the outcome.

The passes do not agree on speed. In pass 2, Claude's Express is 10% *slower* to the first control that stays
(3.8 s against 3.4 s). Pooled, Express is 10% faster on Claude and 8% faster on Codex. Express still finishes the
whole call sooner (the accepted surface is 17 to 26% earlier in pass 2, 19 to 28% pooled), because its payloads
are shorter.

The margin is thin. In pass 2 Claude's win is one repair turn in 20 runs (1 against 2). None of the Pass@1 gaps
is statistically significant (Fisher's exact test, two-sided: Claude pooled 37/40 against 35/40, p = 0.71; Codex
pooled 20/20 against 18/20, p = 0.49). What does repeat is *why* Direct JSON needs repairs: Sonnet wrote
malformed JSON (a missing comma) on `pg_upgrade` and `deploy_pipeline` in both passes, and Codex did once in pass 2.
That failure belongs to the form, and the guide fixes since pass 1 did not touch it.

## For design.md "Step 0 results" (streaming on, pass 2)

Same columns as `RESULTS-streaming.md`. Time to first control is the first control that stays: the first
streamed part of the accepted turn (or the accepted surface, if that turn streamed nothing).

| Provider / model | Form | Pass@1 validation | Repair turns (mean) | Time to first control (median, streaming on) | Time to first streamed part (median) | Accepted surface (median) | Decision, 20% line adopted | Decision, 20% line not adopted |
|---|---|---|---|---|---|---|---|---|
| 1. Claude Opus 5.5 / Sonnet 5.5 | Direct JSON | 18/20 (90%) | 0.10 | 3.4 s | 3.4 s | 7.3 s | | |
| 1. Claude Opus 5.5 / Sonnet 5.5 | Express | 19/20 (95%) | 0.05 | 3.8 s | 3.8 s | 5.4 s | switch to Express: Pass@1 no lower, fewer repair turns (TTFC 10% slower) | switch to Express: Pass@1 no lower, fewer repair turns |
| 2. Codex gpt-6.2-sol | Direct JSON | 9/10 (90%) | 0.10 | 4.2 s | 4.2 s | 9.9 s | | |
| 2. Codex gpt-6.2-sol | Express | 10/10 (100%) | 0.00 | 4.1 s | 4.1 s | 8.2 s | switch to Express: Pass@1 no lower, fewer repair turns (TTFC 3% faster) | switch to Express: Pass@1 no lower, fewer repair turns |
| 3. Antigravity gemini-4-neon (after `surface-mcp-bridge`) | Direct JSON | | | | | | default (bead dc5.23) | |
| 3. Antigravity gemini-4-neon (after `surface-mcp-bridge`) | Express | | | | | | | |

## Both passes and the pooled numbers

Pooled means the run files of both passes read together: 40 Claude runs per form (Opus and Sonnet, 20 each) and
20 Codex runs per form. Medians are over the pooled runs, not an average of the two medians. "Repairs" is the
total repair turns across the runs (a run that never became valid would count 3; none did).

| Provider | Form | Pass 1 Pass@1 | Pass 2 Pass@1 | Pooled Pass@1 | Repairs (pass 1 / pass 2 / pooled mean) | TTFC streaming, median (pass 1 / pass 2 / pooled) | Accepted surface, median (pooled) | Pooled decision, 20% line adopted | Pooled decision, 20% line not adopted |
|---|---|---|---|---|---|---|---|---|---|
| 1. Claude | Direct JSON | 17/20 | 18/20 | 35/40 (88%) | 5 / 2 / 0.17 | 4.6 / 3.4 / 4.2 s | 7.5 s | | |
| 1. Claude | Express | 18/20 | 19/20 | 37/40 (92%) | 2 / 1 / 0.07 | 3.8 / 3.8 / 3.8 s | 5.4 s | switch to Express: Pass@1 no lower, fewer repair turns (TTFC 10% faster, short of 20%) | switch to Express: Pass@1 no lower, fewer repair turns |
| 2. Codex | Direct JSON | 9/10 | 9/10 | 18/20 (90%) | 1 / 1 / 0.10 | 4.7 / 4.2 / 4.5 s | 10.0 s | | |
| 2. Codex | Express | 10/10 | 10/10 | 20/20 (100%) | 0 / 0 / 0.00 | 4.3 / 4.1 / 4.2 s | 8.1 s | switch to Express: Pass@1 no lower, fewer repair turns (TTFC 8% faster) | switch to Express: Pass@1 no lower, fewer repair turns |

| Reading | Claude | Codex |
|---|---|---|
| Pass 1, 20% line adopted / not adopted | Express / Express | Express / Express |
| Pass 2, 20% line adopted / not adopted | Express / Express | Express / Express |
| Pooled, 20% line adopted / not adopted | Express / Express | Express / Express |

What would have reversed it: in pass 2, one more Express repair on Claude would have made the repairs equal, and
Express would not have won under either reading. Pooled, three more refused Express first tries on Claude
(its Pass@1 would fall below Direct JSON's) or two on Codex (the repairs would tie) would reverse it.

**Per model, the passes disagree again.** Pass 1 moved Sonnet and kept Opus (Opus Express 8/10). In pass 2, Opus
is 10/10 in both forms with no repairs, so it stays on Direct JSON ("no clear win"), and Sonnet moves (Express
9/10 with 1 repair, Direct JSON 8/10 with 2). Pooled per model: Opus stays (Express 18/20 against 20/20), Sonnet
moves (19/20 against 15/20), Codex moves. As in pass 1, the provider rows decide, as design.md says. But note that
the Claude provider result rests on Sonnet; Opus alone would not switch.

## Confound: the guide changed between the passes

Pass 1 ran on `local/epic-runner` `3a985378f6` (plus the dc5.21 harness). Pass 2 ran on `a95a8bb307`. In between
the base gained:

- dc5.29: the `a2ui` guide (`tools/ui_render_tool.py` `A2UI_GUIDE`) lists every catalog value list (Diagram node
  `shape`, TextField `variant`, Button `variant`, Icon names, Row/Column `justify` and `align`, and more) and shows
  how a check is written (`checks=[{condition: required($/a), message: ...}]`). Both arms get this: the Direct
  JSON guide reuses the shipped component reference.
- dc5.9: the system prompt's "Honest numbers" and "Diagrams, sequences and walkthroughs" sections, in both
  arms.
- dc5.7 and dc5.8: catalog 1.1 frames and Sequence in the guide, and Diagram up to 200 nodes.

Every guide-gap refusal from pass 1 is gone in pass 2. Those were a TextField check written without
`condition` (Opus Express and Sonnet Direct JSON, `bug_report`), Diagram `shape: circle` (Opus Express,
`deploy_pipeline`) and TextField `variant: multiline` (Codex Direct JSON, `bug_report`). All four first tries pass
in pass 2. Guess: the guide fix, not chance, explains most of the Pass@1 gain from pass 1 to pass 2. With one run
per card, this run cannot separate the two. The fix helped both forms about equally (two of those refusals were
Express, two were Direct JSON).

So pass 2 is the better reading of the gateway as it is now, and pooling mixes two prompts. Read on pass 2 alone,
the decision is the same.

## Why calls were refused (pass 2, first tries)

| Refusal | Run | Form |
|---|---|---|
| Malformed JSON (`Expecting ',' delimiter`) | Sonnet `pg_upgrade` (also in pass 1), Sonnet `deploy_pipeline` (also in pass 1), Codex `release_checklist` | Direct JSON |
| A2UI Express: nothing assigned to `root` | Sonnet `nas_compare` | Express |

Each was fixed in one repair turn. No first try stopped streaming early. Pass 1's four early stops were all
SDK refusals of guide-gap payloads that no longer occur.

First tries that changed between the passes (model, card, form: pass 1 to pass 2): Opus `bug_report` Express,
Opus `deploy_pipeline` Express, Sonnet `bug_report` Direct JSON and Codex `bug_report` Direct JSON went from
refused to valid (the guide gaps above). Sonnet `nas_compare` Express (missing `root`) and Codex
`release_checklist` Direct JSON (malformed JSON) went from valid to refused.

## What streaming showed this time

- Every accepted turn streamed at least one part (60/60), as in pass 1.
- **Express still streams per statement.** 5 of 30 accepted Express turns arrived as one part at the end: Opus,
  Sonnet and Codex `pg_upgrade`, Sonnet `deploy_pipeline` and Sonnet `nas_compare`. For those the first control
  that stays matches the accepted surface (for example 8.1 s against 8.2 s). Pass 1 had 5 such turns too, on
  partly different cards. `pg_upgrade` (a DecisionCard) did this for every model in pass 2, so a single-statement
  DecisionCard is the main reason Express's first control is not earlier. No Direct JSON turn did this.
- Claude's Direct JSON first control that stays came sooner in pass 2 (3.4 s against 4.6 s). Most of that is
  fewer repairs: pass 1's Sonnet repairs pushed three runs past 7 s. Opus's medians hardly moved (4.7 to 4.8 s).
- The first argument fragment arrived at about the same time in both forms (medians: Opus 3.4 s Direct JSON and
  3.5 s Express, Sonnet 1.3 s and 1.3 s, Codex 2.0 s and 1.9 s).

## How it was run

- **Code.** Worktree `bead/dc5-30` at `a95a8bb307`, the harness unchanged from dc5.21
  (`evals/surface_payload_form/`, `--streaming`). The Direct JSON guide check in `prompts.guide` still holds
  against the new `A2UI_GUIDE`, and `tests/evals/test_surface_payload_form.py` passes (38 tests).
- **Routes**, through subscription sign-ins only, as in pass 1:
  - Claude: the `claude-subscription-directsdk-experimental` plugin 0.3.4, loaded from the copy vendored in this
    repo, driving the signed-in `claude` CLI 2.1.319 (`claude auth status`: logged in, `oauth_token`,
    `firstParty`), with reasoning effort medium.
  - Codex: `openai-codex` on `chatgpt.com/backend-api/codex`, built by Hermes' `ResponsesApiTransport`, headers
    `HermesAgent/0.23.0` and openai 2.54.0, reasoning medium. The access token was read in memory from the Hermes
    auth store, with about 22 hours left. It was not refreshed or written.
  - No API keys and no metered routes. Each process ran under `env -i` with HOME, USER, LOGNAME, PATH, LANG
    and TMPDIR only, and `HERMES_HOME` on a scratch home outside `~/.hermes`. The harness wrote its Hermes files
    there.
- The three models ran one after another, as in pass 1: Opus, then Sonnet, then Codex.

Re-run:
`env -i HOME=… USER=… LOGNAME=… PATH=… LANG=… TMPDIR=… HERMES_HOME=<scratch> scripts/run-in-hermes-env python3 -m evals.surface_payload_form.run live --route claude|codex --model <id> --streaming --out evals/surface_payload_form/runs/streaming/pass2/<route>-<model>-<stamp>.jsonl`.
Then `... run report --streaming evals/surface_payload_form/runs/streaming/pass2/*.jsonl` for this pass, or with
`runs/streaming/*.jsonl` added for the pooled tables.

## Run receipts

| Run file | Route | Model | Client version | First start (UTC) | Last finish (UTC) | Runs |
|---|---|---|---|---|---|---|
| `runs/streaming/pass2/claude-claude-opus-5-5-20261207T223558Z.jsonl` | claude-subscription-directsdk-experimental | claude-opus-5-5 | claude 2.1.319 (Claude Code); plugin 0.3.4 (vendored) | 2026-12-07T22:36:02.392Z | 2026-12-07T22:38:41.951Z | 20 |
| `runs/streaming/pass2/claude-claude-sonnet-5-5-20261207T223842Z.jsonl` | claude-subscription-directsdk-experimental | claude-sonnet-5-5 | claude 2.1.319 (Claude Code); plugin 0.3.4 (vendored) | 2026-12-07T22:38:44.482Z | 2026-12-07T22:40:28.749Z | 20 |
| `runs/streaming/pass2/codex-gpt-6.2-sol-20261207T224028Z.jsonl` | openai-codex | gpt-6.2-sol | HermesAgent/0.23.0 (openai 2.54.0) | 2026-12-07T22:40:33.616Z | 2026-12-07T22:43:51.886Z | 20 |

There was no smoke run this time. Each line records the run id (`s0s-...`), card, form, route, model, client
version, start and finish times, and every attempt: latency, tokens, refusal code and message, upstream request
id (Claude `req_...`, Codex `resp_...`), and the streaming measures. Prompts and payloads are not stored.

## Limits

- n = 10 per arm per model per pass. Per-model results swing on two or three cards, as both passes show.
- The guide changed between the passes (see Confound). The pooled numbers average over two prompts.
- The limits in `RESULTS-streaming.md` still apply. The parts are measured in process. The probe does not say
  which components a part carried. The prompt is the short identity plus the surface sections, not the full
  Hermes system prompt.

## Per model (pass 2, GB-D5 applied per model, for reference)


| Provider / model | Form | Pass@1 validation | Repair turns (mean) | Time to first control (median, streaming on) | Time to first streamed part (median) | Accepted surface (median) | Accepted turn streamed | Decision, 20% line adopted | Decision, 20% line not adopted |
|---|---|---|---|---|---|---|---|---|---|
| 1. Claude claude-opus-5-5 | Direct JSON | 10/10 (100%) | 0.00 | 4.8 s | 4.8 s | 8.1 s | 10/10 | default (stays) | default (stays) |
| 1. Claude claude-opus-5-5 | Express | 10/10 (100%) | 0.00 | 4.9 s | 4.9 s | 7.3 s | 10/10 | no clear win: Pass@1 no lower, but neither fewer repair turns nor a 20% faster median TTFC | no clear win: Pass@1 no lower, but no fewer repair turns (TTFC not counted without the 20% line) |
| 1. Claude claude-sonnet-5-5 | Direct JSON | 8/10 (80%) | 0.20 | 2.4 s | 2.3 s | 5.1 s | 10/10 |  |  |
| 1. Claude claude-sonnet-5-5 | Express | 9/10 (90%) | 0.10 | 2.4 s | 2.4 s | 3.8 s | 10/10 | switch to Express: Pass@1 no lower, fewer repair turns | switch to Express: Pass@1 no lower, fewer repair turns |
| 2. Codex gpt-6.2-sol | Direct JSON | 9/10 (90%) | 0.10 | 4.2 s | 4.2 s | 9.9 s | 10/10 |  |  |
| 2. Codex gpt-6.2-sol | Express | 10/10 (100%) | 0.00 | 4.1 s | 4.1 s | 8.2 s | 10/10 | switch to Express: Pass@1 no lower, fewer repair turns | switch to Express: Pass@1 no lower, fewer repair turns |


## Secondary measures (pass 2)

| Provider | Model | Form | Runs | Route errors | Pass@1 | Mean repairs | Median TTFC | Median first-reply latency | Median first-reply output tokens | Median a2ui chars | Wrote the form asked |
|---|---|---|---|---|---|---|---|---|---|---|---|
| claude-subscription-directsdk-experimental | claude-opus-5-5 | Direct JSON | 10 | 0 | 10/10 | 0 | 8.112 s | 8.099 s | 880 | 1306.5 | 10/10 |
| claude-subscription-directsdk-experimental | claude-opus-5-5 | Express | 10 | 0 | 10/10 | 0 | 7.309 s | 7.298 s | 656.5 | 781.5 | 10/10 |
| claude-subscription-directsdk-experimental | claude-sonnet-5-5 | Direct JSON | 10 | 0 | 8/10 | 0.2 | 5.091 s | 4.581 s | 740.5 | 1101.5 | 10/10 |
| claude-subscription-directsdk-experimental | claude-sonnet-5-5 | Express | 10 | 0 | 9/10 | 0.1 | 3.83 s | 3.796 s | 542.5 | 627 | 10/10 |
| openai-codex | gpt-6.2-sol | Direct JSON | 10 | 0 | 9/10 | 0.1 | 9.86 s | 9.854 s | 448.5 | 920 | 10/10 |
| openai-codex | gpt-6.2-sol | Express | 10 | 0 | 10/10 | 0 | 8.217 s | 8.207 s | 358.5 | 645.5 | 10/10 |

## Every run (pass 2)

| Card (kind) | Model | Form | First try | Repairs | First streamed part | First control that stays | Accepted surface | Parts (first turn / accepted turn) | Run id |
|---|---|---|---|---|---|---|---|---|---|
| bug_report (form) | claude-opus-5-5 | express | valid | 0 | 3.7 s | 3.7 s | 6.0 s | 6 / 6 | `s0s-0df095cd57be` |
| bug_report (form) | claude-opus-5-5 | json | valid | 0 | 3.4 s | 3.4 s | 7.4 s | 8 / 8 | `s0s-637225a70261` |
| deploy_pipeline (diagram) | claude-opus-5-5 | express | valid | 0 | 2.7 s | 2.7 s | 5.5 s | 2 / 2 | `s0s-a2a38aa50742` |
| deploy_pipeline (diagram) | claude-opus-5-5 | json | valid | 0 | 3.5 s | 3.5 s | 7.3 s | 2 / 2 | `s0s-fe93747e5c08` |
| home_services (status) | claude-opus-5-5 | express | valid | 0 | 3.8 s | 3.8 s | 5.6 s | 8 / 8 | `s0s-0f81b3b4ac7d` |
| home_services (status) | claude-opus-5-5 | json | valid | 0 | 4.4 s | 4.4 s | 8.1 s | 14 / 14 | `s0s-2a9906e52757` |
| launch_timeline (timeline) | claude-opus-5-5 | express | valid | 0 | 6.9 s | 6.9 s | 8.9 s | 12 / 12 | `s0s-0e1e5370d91b` |
| launch_timeline (timeline) | claude-opus-5-5 | json | valid | 0 | 6.7 s | 6.7 s | 9.7 s | 10 / 10 | `s0s-ac95c0e9abe5` |
| nas_compare (comparison) | claude-opus-5-5 | express | valid | 0 | 7.7 s | 7.7 s | 11.6 s | 6 / 6 | `s0s-e606d3df0521` |
| nas_compare (comparison) | claude-opus-5-5 | json | valid | 0 | 8.8 s | 8.8 s | 10.8 s | 3 / 3 | `s0s-d3cc66040d7a` |
| pg_upgrade (decision) | claude-opus-5-5 | express | valid | 0 | 8.1 s | 8.1 s | 8.2 s | 1 / 1 | `s0s-efc375148daa` |
| pg_upgrade (decision) | claude-opus-5-5 | json | valid | 0 | 4.7 s | 4.7 s | 7.2 s | 2 / 2 | `s0s-cfb9eee2a0c0` |
| release_checklist (checklist) | claude-opus-5-5 | express | valid | 0 | 5.8 s | 5.8 s | 8.6 s | 11 / 11 | `s0s-cf70a6420b54` |
| release_checklist (checklist) | claude-opus-5-5 | json | valid | 0 | 6.1 s | 6.1 s | 12.4 s | 17 / 17 | `s0s-5b75eb68db8e` |
| savings_calc (calculator) | claude-opus-5-5 | express | valid | 0 | 2.7 s | 2.7 s | 3.9 s | 5 / 5 | `s0s-1d69dd8bb293` |
| savings_calc (calculator) | claude-opus-5-5 | json | valid | 0 | 2.9 s | 2.9 s | 5.0 s | 6 / 6 | `s0s-5526f301551a` |
| server_metrics (dashboard) | claude-opus-5-5 | express | valid | 0 | 4.1 s | 4.1 s | 6.4 s | 7 / 7 | `s0s-51344b181a92` |
| server_metrics (dashboard) | claude-opus-5-5 | json | valid | 0 | 4.8 s | 4.8 s | 8.1 s | 8 / 8 | `s0s-1226ae01a758` |
| weekly_steps (chart) | claude-opus-5-5 | express | valid | 0 | 5.7 s | 5.7 s | 9.3 s | 5 / 5 | `s0s-6ec0240cbde8` |
| weekly_steps (chart) | claude-opus-5-5 | json | valid | 0 | 5.1 s | 5.1 s | 9.3 s | 6 / 6 | `s0s-80a636736acc` |
| bug_report (form) | claude-sonnet-5-5 | express | valid | 0 | 2.1 s | 2.1 s | 3.8 s | 6 / 6 | `s0s-57979661a630` |
| bug_report (form) | claude-sonnet-5-5 | json | valid | 0 | 2.2 s | 2.2 s | 4.8 s | 8 / 8 | `s0s-732fde509684` |
| deploy_pipeline (diagram) | claude-sonnet-5-5 | express | valid | 0 | 4.4 s | 4.4 s | 4.5 s | 1 / 1 | `s0s-30dcd58cbcd4` |
| deploy_pipeline (diagram) | claude-sonnet-5-5 | json | malformed_json | 1 | 2.0 s | 8.4 s | 10.9 s | 1 / 2 | `s0s-f8b2f4f291f5` |
| home_services (status) | claude-sonnet-5-5 | express | valid | 0 | 2.2 s | 2.2 s | 3.2 s | 9 / 9 | `s0s-6c5616b799dc` |
| home_services (status) | claude-sonnet-5-5 | json | valid | 0 | 2.1 s | 2.1 s | 3.8 s | 8 / 8 | `s0s-058e1bf6ac0e` |
| launch_timeline (timeline) | claude-sonnet-5-5 | express | valid | 0 | 2.2 s | 2.2 s | 3.7 s | 6 / 6 | `s0s-de37d9ffb778` |
| launch_timeline (timeline) | claude-sonnet-5-5 | json | valid | 0 | 2.3 s | 2.3 s | 4.4 s | 9 / 9 | `s0s-a1544d75b2dd` |
| nas_compare (comparison) | claude-sonnet-5-5 | express | malformed_express | 1 | 10.7 s | 10.7 s | 10.8 s | 0 / 1 | `s0s-c2c987ce34d6` |
| nas_compare (comparison) | claude-sonnet-5-5 | json | valid | 0 | 2.8 s | 2.8 s | 5.3 s | 3 / 3 | `s0s-eb571205f670` |
| pg_upgrade (decision) | claude-sonnet-5-5 | express | valid | 0 | 4.4 s | 4.4 s | 4.5 s | 1 / 1 | `s0s-3cdb0a2f89c6` |
| pg_upgrade (decision) | claude-sonnet-5-5 | json | malformed_json | 1 | 8.6 s | 8.6 s | 8.7 s | 0 / 1 | `s0s-c08ef0184963` |
| release_checklist (checklist) | claude-sonnet-5-5 | express | valid | 0 | 2.5 s | 2.5 s | 3.8 s | 9 / 9 | `s0s-594cc1aee45d` |
| release_checklist (checklist) | claude-sonnet-5-5 | json | valid | 0 | 2.5 s | 2.5 s | 5.4 s | 10 / 10 | `s0s-af65f01da9c2` |
| savings_calc (calculator) | claude-sonnet-5-5 | express | valid | 0 | 2.2 s | 2.2 s | 2.8 s | 4 / 4 | `s0s-9b41d7286152` |
| savings_calc (calculator) | claude-sonnet-5-5 | json | valid | 0 | 2.4 s | 2.4 s | 3.6 s | 5 / 5 | `s0s-9e9ba30d7e3b` |
| server_metrics (dashboard) | claude-sonnet-5-5 | express | valid | 0 | 2.3 s | 2.3 s | 3.9 s | 6 / 6 | `s0s-6a0b78e79bdd` |
| server_metrics (dashboard) | claude-sonnet-5-5 | json | valid | 0 | 2.1 s | 2.1 s | 4.4 s | 7 / 7 | `s0s-b48f1f5e6f8b` |
| weekly_steps (chart) | claude-sonnet-5-5 | express | valid | 0 | 3.4 s | 3.4 s | 5.3 s | 2 / 2 | `s0s-23b0f78abc4c` |
| weekly_steps (chart) | claude-sonnet-5-5 | json | valid | 0 | 3.4 s | 3.4 s | 6.5 s | 6 / 6 | `s0s-c782d035fe03` |
| bug_report (form) | gpt-6.2-sol | express | valid | 0 | 4.2 s | 4.2 s | 8.4 s | 6 / 6 | `s0s-58d4937f8bd5` |
| bug_report (form) | gpt-6.2-sol | json | valid | 0 | 4.1 s | 4.1 s | 10.9 s | 8 / 8 | `s0s-82692ef0b28f` |
| deploy_pipeline (diagram) | gpt-6.2-sol | express | valid | 0 | 3.4 s | 3.4 s | 9.3 s | 2 / 2 | `s0s-f4c6714c8218` |
| deploy_pipeline (diagram) | gpt-6.2-sol | json | valid | 0 | 3.7 s | 3.7 s | 9.4 s | 2 / 2 | `s0s-8610ad3ccae1` |
| home_services (status) | gpt-6.2-sol | express | valid | 0 | 3.9 s | 3.9 s | 6.4 s | 7 / 7 | `s0s-c54963247c11` |
| home_services (status) | gpt-6.2-sol | json | valid | 0 | 4.2 s | 4.2 s | 8.6 s | 8 / 8 | `s0s-70002905cc07` |
| launch_timeline (timeline) | gpt-6.2-sol | express | valid | 0 | 3.9 s | 3.9 s | 8.1 s | 3 / 3 | `s0s-8c48bd8693c9` |
| launch_timeline (timeline) | gpt-6.2-sol | json | valid | 0 | 4.1 s | 4.1 s | 8.9 s | 4 / 4 | `s0s-b3529f1a2bc1` |
| nas_compare (comparison) | gpt-6.2-sol | express | valid | 0 | 5.0 s | 5.0 s | 10.8 s | 5 / 5 | `s0s-2bb8ef8ba826` |
| nas_compare (comparison) | gpt-6.2-sol | json | valid | 0 | 6.0 s | 6.0 s | 12.8 s | 2 / 2 | `s0s-8fa724d27e1f` |
| pg_upgrade (decision) | gpt-6.2-sol | express | valid | 0 | 7.7 s | 7.7 s | 7.8 s | 1 / 1 | `s0s-b9baab9eda79` |
| pg_upgrade (decision) | gpt-6.2-sol | json | valid | 0 | 4.3 s | 4.3 s | 8.5 s | 2 / 2 | `s0s-73216fa44407` |
| release_checklist (checklist) | gpt-6.2-sol | express | valid | 0 | 4.1 s | 4.1 s | 7.4 s | 9 / 9 | `s0s-e11babe402a3` |
| release_checklist (checklist) | gpt-6.2-sol | json | malformed_json | 1 | 9.4 s | 19.2 s | 27.1 s | 10 / 10 | `s0s-3278f29b2ba9` |
| savings_calc (calculator) | gpt-6.2-sol | express | valid | 0 | 3.5 s | 3.5 s | 4.8 s | 5 / 5 | `s0s-7961a9c6a910` |
| savings_calc (calculator) | gpt-6.2-sol | json | valid | 0 | 3.7 s | 3.7 s | 7.4 s | 5 / 5 | `s0s-09a8a605b47b` |
| server_metrics (dashboard) | gpt-6.2-sol | express | valid | 0 | 4.4 s | 4.4 s | 8.3 s | 5 / 5 | `s0s-90607728c491` |
| server_metrics (dashboard) | gpt-6.2-sol | json | valid | 0 | 5.0 s | 5.0 s | 10.3 s | 7 / 7 | `s0s-2407b70389be` |
| weekly_steps (chart) | gpt-6.2-sol | express | valid | 0 | 6.6 s | 6.6 s | 11.4 s | 2 / 2 | `s0s-aee4d4b4ebf1` |
| weekly_steps (chart) | gpt-6.2-sol | json | valid | 0 | 6.5 s | 6.5 s | 11.5 s | 2 / 2 | `s0s-cab354a2c4b8` |
