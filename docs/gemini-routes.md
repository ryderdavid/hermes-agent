# Gemini chat routes

openspec `gemini-chat-routes` (hermes-material). Gemini can be a chat's model
two ways. Both are cloud models: the local-model guardrail never withholds
tools from them (`agent/inference_locality.py`).

| | Route A: Antigravity | Route B: the Gemini API |
|---|---|---|
| Provider | `antigravity` (aliases `antigravity-acp`, `agy`) | `gemini` (aliases `google`, `google-gemini`, `google-ai-studio`) |
| Paid by | the owner's Antigravity subscription | per call, from the owner's Google developer credit |
| Label | Subscription, Experimental | Metered |
| Who runs the turn | `agy acp`, its own loop and tools | Hermes' own loop and tools |
| Off until | `agy` is installed and signed in | the owner turns it on and links a key |

A bare model id offered by both routes (the Gemini 4 models) is ambiguous:
name the provider. Neither route moves a chat to another model on its own,
except route B's budget fallback when the owner chose it.

## Route A: Antigravity on the subscription

Code: `agent/antigravity_route.py` (provider, models, settings),
`agent/antigravity_chat.py` (the chat's worker, re-seed),
`agent/antigravity_worker.py` (the chat holder),
`agent/antigravity_runtime.py` (the turn), `agent/antigravity_permissions.py`
(approvals), `agent/antigravity_failures.py` (failure messages).

- **One ACP session per chat**, kept open between turns. It closes after
  `providers.antigravity.idle_timeout_seconds` (default 1800) without a turn,
  at once when the chat closes, is deleted, switches to another provider, or
  the gateway stops. At most `providers.antigravity.max_chat_sessions`
  (default 3) are live; the longest idle one is closed first, never a busy
  one. A chat whose session is gone is re-seeded: the next prompt starts with
  its recent messages (at most 32,000 characters) and the chat says so.
  `session/resume` is used only for an `agy` version that a live smoke has
  verified: 1.5.25 (2026-12-07; it restores the conversation after
  `session/close` and a new process, and replays nothing).
- **Hermes' tools over MCP.** The chat's `agy` session is offered an MCP
  server named `hermes` (`docs/ui-surfaces.md` section 7c): the card tools
  when a viewer draws surfaces, and the chat's `skills_list`, `skill_view`,
  `memory`, `session_search` and `delegate_task` when its toolsets carry
  them. Each call runs as a call of the chat's current turn, so a guard that
  asks for approval asks on the chat's card. `delegate_task` always runs in
  the background; the thread's report comes back as a hidden turn to the
  same ACP session. Hermes' terminal, file, web, browser, code,
  computer-use, messaging and cron tools are not offered: `agy` uses its own.
  `agy` 1.5.25 shows them to its model as `mcp_hermes_<tool>` (e.g.
  `mcp_hermes_skills_list`) and, in its `default` mode, asks permission
  before every MCP call. Hermes answers allow, without a card, when the call
  names this chat's own `hermes` server and a tool it offers the chat (owner
  decision 2026-12-07); the tool's own Hermes approval (`approvals.mode`,
  a guard inside the handler) still asks on the chat's card. Its tool rows
  show the Hermes tool name (`skills_list`); `agy`'s own tools show by the
  `name` `agy` gives, else `antigravity.<kind>`.
- **Subscription only.** No credential is passed and Hermes never calls ACP
  `authenticate`; `GEMINI_API_KEY`, `GOOGLE_API_KEY`, Google Cloud and
  `GOOGLE_GENAI_*` variables are stripped from `agy`'s environment. A chat
  refuses to start if `agy` reports an API-key sign-in (how `agy` would say
  so is a guess until a key sign-in is recorded). Route A never spends
  metered money.
- **No Hermes extras.** No fallback model, no Hermes compression (`agy`
  manages its own context), no cost, text attachments only. Auxiliary tasks
  (titles, summaries) never run on route A.
- **What `agy` reports is used.** Its `usage_update` (context in use of a
  1,048,576 window) is the chat's context ring; the token `usage` on each
  prompt result goes into the chat's token counts. Its generated title
  (`session_info_update`) names a chat that has no title or only Hermes'
  placeholder; the owner's title, or one the auxiliary title model already
  wrote, is never replaced.

### What `agy` does without asking

Hermes runs `agy` in its `default` mode ("ask before edits and commands")
and refuses a session that reports another mode. Every
`session/request_permission` becomes the chat's own approval card (once or
deny, nothing persisted); with nobody to answer, the chat's own approval
setting decides. The one exception is a call to the chat's own `hermes`
server, answered allow (above). `agy` 1.5.25 names no MCP server in its
request, only the tool as `mcp_<server>_<tool>`, so Hermes allows only that
exact name for a tool it offers this chat, with `kind: other`. A server of
the owner's own `agy` settings that is also named `hermes`, or one named
`hermes_x` with a tool `y` where `x_y` is a Hermes tool, cannot be told
apart: that is the remaining risk. But what `agy` does **without** asking is decided by `agy`
and the owner's `agy` settings, not by Hermes: reads inside the workspace,
web search and fetch, and anything else `agy` treats as safe. Its shell and
file tools are confined by `--sandbox` (on) and the chat's workspace. This
is why route A is marked Experimental.

## Route B: the Gemini API, metered

Code: `agent/gemini_route.py` (gate, key, budget), `agent/gemini_ledger.py`
(per-call ledger), `agent/gemini_metered_client.py`,
`hermes_cli/gemini_routes.py` and `tui_gateway/methods_gemini.py`
(`gemini.routes.*`, mirrored at `/api/gemini/...`).

- **Off by default.** `providers.gemini.enabled` is false until the owner
  turns it on. A key in the environment does not enable it. `auto` never
  selects it. Where it may be used is the owner's choice,
  `providers.gemini.allow.{chat,delegation,background}` (defaults true,
  false, false); a refusal names the switch.
- **The key** comes from 1Password Connect: config holds only the reference
  `providers.gemini.key_ref` (`op://...`). The key is read on first use and
  held in this process's memory only, per profile; never in `config.yaml`,
  `.env`, a cache file or a log (it is added to the redactor). Runtime
  records carry a placeholder; the metered client puts the key in at send
  time. `model.save_key` refuses a `gemini` key while a reference is set.
  The Connect host and token are read from the profile's secret scope
  (`OP_CONNECT_HOST`, `OP_CONNECT_TOKEN`).
- **Budget.** `providers.gemini.budget.monthly_usd` (default 40, the
  owner's stated credit, not checked). Every call is recorded with its
  tokens and Hermes' estimated cost from the dated Google rate card; the
  month's total is checked before every call. At 80% the chat gets a notice.
  At the limit the route stops (no request is sent) or, if the owner chose
  `at_limit: fallback`, moves the chat to the fallback model (default
  Antigravity `gemini-4-neon`). The budget is an estimate: Google's bill may
  differ, and the last call of a month can pass the line because the check
  runs before a call.
- **Gemini orchestrates (GR16).** A new chat on route B starts in
  coordinator mode (`tui_gateway/methods_threads.py::_route_b_default`): a
  chat with no history whose model is a Gemini API model, by its agent, its
  draft pick or the profile's main model. The default is stored at the first
  turn, so a later model switch or a resume keeps it; the owner's
  `session.mode.set` wins, and off is stored as `false`. A chat that moves
  to route B after its first turn keeps its mode. Threads it starts run on
  the delegation route (`delegation.provider`/`model`, a worker route, or
  the profile's main model while `allow.delegation` is off) and add no
  ledger row; a thread that does run on route B is charged as `thread`.
