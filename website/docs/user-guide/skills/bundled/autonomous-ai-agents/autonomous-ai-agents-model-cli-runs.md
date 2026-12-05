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
| Version | `1.1.0` |
| Author | Ryder Cobean (ryderdavid), Hermes Agent |
| License | MIT |
| Platforms | linux, macos |
| Tags | `Claude-Code`, `Codex`, `Antigravity`, `Gemini`, `Headless`, `Model-Comparison` |
| Related skills | [`claude-code`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-claude-code.md), [`codex`](../../bundled/autonomous-ai-agents/autonomous-ai-agents-codex.md), [`antigravity-cli`](../../optional/autonomous-ai-agents/autonomous-ai-agents-antigravity-cli.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Model CLI Runs Skill

Have a specific model do a one-shot file task through its own CLI (`claude`, `codex`, `agy`), for
example "have each provider's model write its own model card". The helper checks every model is
reachable before any worker starts, runs each with a tested headless command, and checks the result
names the model that was asked for. It is not for coding sessions in a repository: use `claude-code`
or `codex` for those.

## When to Use

- The user names models from other providers and wants each one to produce something itself.
- Before `delegate_task` fans out one worker per model.
- Comparing what different models write for the same prompt.

## Prerequisites

- Each CLI installed and signed in with the user's subscription: `claude`, `codex`, `agy`.
- No API keys: the helper strips `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`,
  `GOOGLE_API_KEY` and `GOOGLE_APPLICATION_CREDENTIALS` so a run never moves to metered billing.
- The Gemini CLI is never used: on a personal login it needs a Google Cloud project, which can bill.
  Google models run through `agy`.

## How to Run

Run the helper with `terminal`. Paths are relative to this skill's directory.

```
python3 scripts/model_cli.py probe claude:claude-opus-5-5 codex:gpt-5.6-sol agy:gemini-4-hydrogen-medium
python3 scripts/model_cli.py run --cli agy --model gemini-4-hydrogen-medium \
    --prompt-file /abs/prompt.txt --out /abs/out/gemini-4-hydrogen.html --web \
    --expect-name "Gemini 4 Hydrogen" --skip-probe
```

Both print one JSON object and exit 1 when anything failed. `run` finishes within its `--timeout`
(default 480 s) plus a minute, so a foreground `terminal` call with `timeout: 600` holds it.
`--expect-name` is for self-description tasks only: it tells the model its display name (no effort
tier) and warns when the file never names it. `--skip-probe` skips the repeat probe after step 2.

## Quick Reference

| CLI | Model IDs | Where the list comes from | Served model reported |
|---|---|---|---|
| `claude` | `claude-opus-5-5`, `claude-sonnet-5-5` | a one-line test call | yes: `modelUsage` (a Haiku chore model is `aux`) |
| `codex` | the account's slugs, e.g. `gpt-6.2-sol` | `~/.codex/models_cache.json` | yes: the server's `response.model`, from Codex's frame trace (`codex-auto-review` is `aux`) |
| `agy` | IDs with an effort suffix, e.g. `gemini-4-carbon-high` | `agy models` | yes: each reply's generation record in agy's conversation store |
| `gemini` | none | always unreachable (needs a billable Cloud project) | n/a |

## Procedure

1. Map each model the user named to a CLI and an exact ID. `agy` IDs carry an effort suffix
   (`-low`, `-medium`, `-high`, `-xhigh`); a bare family name probes as unreachable with the IDs to
   choose from. Pick `-medium` unless the user said otherwise, and say which you picked.
2. Probe all of them in one `terminal` call before dispatching anything.
3. Tell the user which models cannot run and why (the probe's `reason`), and ask before
   substituting. Never run a different model under the requested one's name, and never save its
   output under the requested model's file name.
4. Give each reachable model its own worker with `delegate_task`. Default to threads: the user
   watches the thread list, and a shell job started with `terminal(background=true)` never appears
   there and has no live transcript. Run directly only for a single quick call. Each worker calls
   `run` with the user's prompt in a file and an absolute `--out` path (any extension: `.md` suits a
   consultation answer). Add `--web` only when the task needs research. Copy the command into the
   brief exactly, with nothing after the last flag.
5. Read each report: `ok`, `warnings`, `served`, `mismatch`, `names_model`. Pass every warning on to the user.
6. Check the file itself (open it, render it, count pages) before calling it done. Layout checks
   (page count, 480px render, no external resources) do not catch content regressions: also check
   that specs are filled in and sources have links.
7. To fix something, re-run `run` with the feedback AND the previous attempt's facts appended to a
   copy of the prompt, and say "keep every sourced fact and link; change only what the feedback
   names". `run` moves the earlier file to `<out>.prev`, so compare the two and keep the better one,
   not the latest. Up to three attempts; stop early once the file passes every check.

## Pitfalls

- `agy` in print mode denies shell commands. A model that tries one ends its turn with nothing
  saved. The helper's prompt tells the model to save with its file tool; keep that note if you
  write your own command.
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
`mismatch: false`. `served` lists the models the CLI's own record says answered, `served_label` the
display name where the CLI keeps one (agy), and `served_source` where it came from (`model_usage`,
`api_response` or `conversation_db`). When the record is missing, `served` and `mismatch` are null:
report "served model not reported", never the requested ID as served. `mismatch: true` means another
model answered; pass that warning on. The report's `kind: "model_cli.run"` lets the gateway show each
run on the worker's thread, so print the report as it is. The full command and output of each run are
in the `.run.log` file next to `--out` (Codex's frame trace is left out: it holds the prompt).
