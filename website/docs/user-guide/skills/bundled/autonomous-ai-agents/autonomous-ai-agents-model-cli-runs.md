---
title: "Model Cli Runs — Run a named model headless through its own CLI"
sidebar_label: "Model Cli Runs"
description: "Run a named model headless through its own CLI"
---

{/* This page is auto-generated from the skill's SKILL.md by website/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. */}

# Model Cli Runs

Run a named model headless through its own CLI.

## Skill metadata

| | |
|---|---|
| Source | Bundled (installed by default) |
| Path | `skills/autonomous-ai-agents/model-cli-runs` |
| Version | `1.2.0` |
| Author | Ryder Cobean (ryderdavid), Hermes Agent |
| License | MIT |
| Platforms | linux, macos |
| Tags | `Claude-Code`, `Codex`, `Antigravity`, `Gemini`, `Headless`, `Model-Comparison` |
| Related skills | [`claude-code`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-claude-code.md), [`codex`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-codex.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Model CLI Runs Skill

Have a specific model do a one-shot file task, for example "have each provider's model write its own
model card". Claude and Codex models run through their own CLI with the helper, which checks every
model is reachable first, runs it with a tested headless command and reports which model actually
answered. Google models run as Hermes's own Antigravity worker (`delegate_task` with
`worker_runtime="antigravity"`), which reports the same. It is not for coding sessions in a repository:
use `claude-code` or `codex` for those.

## When to Use

- The user names models from other providers and wants each one to produce something itself.
- Before `delegate_task` fans out one worker per model.
- Comparing what different models write for the same prompt.

## Prerequisites

- `claude` and `codex` installed and signed in with the user's subscription.
- For Google models: Antigravity CLI (`agy`) signed in, with the Antigravity worker runtime enabled
  (`delegation.external_workers.antigravity`); `delegate_task` then offers `worker_runtime`.
- No API keys: the helper strips `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`,
  `GOOGLE_API_KEY` and `GOOGLE_APPLICATION_CREDENTIALS`, and the Antigravity worker strips Google keys,
  so a run never moves to metered billing.
- Never run `agy` or `gemini` from `terminal`: Antigravity is reached only through its ACP worker, and
  the Gemini CLI on a personal login needs a Google Cloud project, which can bill.

## How to Run

Claude and Codex: run the helper with `terminal`. Paths are relative to this skill's directory.

```
python3 scripts/model_cli.py probe claude:claude-opus-5-5 codex:gpt-6.2-sol
python3 scripts/model_cli.py run --cli claude --model claude-opus-5-5 \
    --prompt-file /abs/prompt.txt --out /abs/out/claude-opus-5-5.html --web \
    --expect-name "Claude Opus 5.5" --skip-probe
```

Google: one `delegate_task` task per model, with `worker_runtime: "antigravity"`, `worker_model` set to
the model (`gemini-4-carbon`) and `reasoning_effort` to the thinking level (`medium`). The goal carries
the prompt and the absolute output path; the worker saves with its own file tool. An unknown model or
level is refused before the worker starts, with the advertised values.

The helper prints one JSON object and exits 1 when anything failed. `run` finishes within its `--timeout`
(default 480 s) plus a minute, so a foreground `terminal` call with `timeout: 600` holds it.
`--expect-name` is for self-description tasks only: it tells the model its display name (no effort
tier) and warns when the file never names it. `--skip-probe` skips the repeat probe after step 2.

## Quick Reference

| CLI | Model IDs | Where the list comes from | Served model reported |
|---|---|---|---|
| `claude` | `claude-opus-5-5`, `claude-sonnet-5-5` | a one-line test call | yes: `modelUsage` (a Haiku chore model is `aux`) |
| `codex` | the account's slugs, e.g. `gpt-6.2-sol` | `~/.codex/models_cache.json` | yes: the server's `response.model`, from Codex's frame trace (`codex-auto-review` is `aux`) |
| Antigravity worker | `gemini-4-neon`, `gemini-4-carbon`, `gemini-4-hydrogen` + a thinking level | the ACP session's advertised options | yes: each turn's replies in agy's conversation store, on the thread as `model_runs` (`cli: "agy acp"`) |
| `agy`, `gemini` in the helper | none | always unreachable, with a pointer to the worker | n/a |

## Procedure

1. Map each model the user named to a route and an exact ID: Claude and Codex to the helper, Google
   to the Antigravity worker with a model and a thinking level. Pick `medium` unless the user said
   otherwise, and say which you picked.
2. Probe the Claude and Codex models in one `terminal` call before dispatching anything.
3. Tell the user which models cannot run and why (the probe's `reason`), and ask before
   substituting. Never run a different model under the requested one's name, and never save its
   output under the requested model's file name.
4. Give each reachable model its own worker with `delegate_task`, all in one call. Default to threads:
   the user watches the thread list, and a shell job started with `terminal(background=true)` never
   appears there and has no live transcript. A Claude or Codex worker calls `run` with the user's
   prompt in a file and an absolute `--out` path (any extension: `.md` suits a consultation answer).
   Add `--web` only when the task needs research. Copy the command into the brief exactly, with
   nothing after the last flag. A Google task is the Antigravity worker itself (step 1).
5. Read each result: the helper's report (`ok`, `warnings`, `served`, `mismatch`, `names_model`) or an
   Antigravity worker's `model_runs` (`served`, `mismatch`, `warnings`). Pass every warning on.
6. Check the file itself (open it, render it, count pages) before calling it done. Layout checks
   (page count, 480px render, no external resources) do not catch content regressions: also check
   that specs are filled in and sources have links.
7. To fix something, re-run with the feedback AND the previous attempt's facts appended to a copy of
   the prompt, and say "keep every sourced fact and link; change only what the feedback names". `run`
   moves the earlier file to `<out>.prev`; for an Antigravity worker, copy the file aside before the
   follow-up. Compare the two and keep the better one, not the latest. Up to three attempts; stop
   early once the file passes every check.

## Pitfalls

- `agy --print` from `terminal` is not a route: it bypasses the worker's sandbox, permission routing,
  thread and served-model record. The helper refuses `agy` and `gemini` targets.
- `claude --allowedTools` takes several values and swallows a prompt placed after it; the helper
  sends the prompt on stdin.
- A ChatGPT-login Codex offers only the account's own models (no `gpt-5.5` on newer plans). The
  probe shows the list.
- A model asked to describe itself may describe whichever model its web search finds.
  `names_model: false` flags it; tell the user rather than renaming the file.
- `process_manage` needs the real `session_id` from the `terminal` result that started a background
  run. Do not call it in the same batch.
- `terminal` rejects a command containing `&` backgrounding. For parallel runs use one thread per
  model.
- `run` holds `<out>.lock` and runs the CLI in its own process group: stopping the helper (its
  `process_manage` kill, a timeout) stops the CLI too, and a second run on the same `--out` is
  refused while the first is alive. `pkill -f <prompt path>` cannot find the CLIs (they get the
  prompt on stdin or as text), so never rely on it.
- A retry that only describes the layout fix makes the model rewrite from memory: a `claude -p`
  re-run may do no web research and drop sourced facts (step 7 prevents it).
- Fixed page heights with `overflow:hidden` clip content on phones; ask for them only inside
  `@media print`.

## Verification

`probe` exits 0 only when every target is reachable. A good `run` report has `ok: true`, no
`warnings`, `names_model: true` when `--expect-name` was given and, for `claude`, the requested ID
`mismatch: false`. `served` lists the models the CLI's own record says answered and `served_source`
where it came from (`model_usage` or `api_response`). An Antigravity worker's thread carries the same
fields per turn in `model_runs`, with `served_label` (`Gemini 4 Carbon (Medium)`), `source:
conversation_db` and `warnings` for a mid-session model switch or capacity errors in agy's log.
When the record is missing, `served` and `mismatch` are null:
report "served model not reported", never the requested ID as served. `mismatch: true` means another
model answered; pass that warning on. The report's `kind: "model_cli.run"` lets the gateway show each
run on the worker's thread, so print the report as it is. The full command and output of each run are
in the `.run.log` file next to `--out` (Codex's frame trace is left out: it holds the prompt).
