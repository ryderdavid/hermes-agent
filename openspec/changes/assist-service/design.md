## Context

The Android client talks to the legacy `tui_gateway` JSON-RPC surface (dashboard `/api/ws`), so the
methods live there, in the usual shape: Pydantic contracts in `tui_gateway/contracts/assist.py`, thin
handlers in `tui_gateway/methods_assist.py`, logic in a package with no gateway imports
(`hermes_cli/assist/`).

## Decisions

### D1. Model calls: auxiliary path, hard deadline, fallback instead of error

Every model call goes through `hermes_cli/assist/llm.py::ask`, which calls
`agent.auxiliary_client.call_llm` on a context-bound thread and waits at most the deadline (judge 2.5 s,
writer 20 s). A late reply, a provider error or a reply that does not parse gives the method's
documented fallback. The call uses its own client, never a session's agent, so no session's prompt
cache or history is touched. Prompt and reply text are logged at debug only.

### D2. Which model: subscription first, never a metered model unasked

`assist_judge` and `assist_write` are ordinary `auxiliary.*` blocks, but "auto" there would mean the
main model, which is the wrong default for a 2.5 s judge. So when a block is left on "auto" the service
picks: the first fast subscription model as the quick model, the judge follows the quick model, and the
writer is the quick provider's own auxiliary default (else its first balanced model). Subscription
providers are, in order: Claude subscription, ChatGPT/Codex sign-in, Google AI Ultra (listed once that
provider exists). With no subscription provider the service has no model: triage answers its fallback
and the writers answer theirs. The owner can name any model in `assist.route.*` or pin
`auxiliary.assist_judge` / `assist_write`.

Antigravity is not a candidate. It is a chat's own `agy` session: `call_llm` refuses it for every
auxiliary task and no turn route can bind it. This differs from the protocol document, which lists it
among subscription routes.

### D3. Triage: rules, then one judge call

`triage.rule_route` and `triage.rule_drift` are the free pass (their docstrings are the rule table).
What they leave open goes to one judge call that answers every open key. A verdict leaves the main
model only at confidence 0.7 or more, `quick` only when a quick model exists, `delegate` only in a code
session. A key not in `want` is absent from the result.

### D4. Routed turn: reuse the voice-turn route

`route: "quick"` arms `agent._assist_turn_route`; `agent/voice_turn_route.py` already swaps the model
for exactly one turn after the prompt, session row and compaction were settled for the main model, and
restores it on every turn exit, errors included. It is also what keeps the swap out of `session.info`
and the stored session row. A chat too large for the quick model, or a quick model that cannot be
bound, runs on the main model, and the turn then carries no `answered_by`.

`route: "delegate"` adds a model-only note (the same `_prepend_note` path as other per-turn notes)
asking the main model to use `delegate_task`, and only when the agent has that tool. `delegate_task`
has no per-call model: the sub-agent runs on whatever `delegation.*` configures. This differs from the
protocol document ("on the quick model").

`answered_by` is stored in the existing `messages.display_metadata` JSON, so there is no migration.

### D5. Branch with context: two model-only rows, no copy

`assist.branch` writes a child row through the same `_persist_branch` as `session.branch_whole`
(`parent_session_id`, `_branched_from`, the parent's system prompt) with two rows instead of the
transcript: a user row holding the context note and a short assistant acknowledgement, both
`display_kind: hidden` and `display_metadata.model_only`. They are sent to the model and never drawn,
listed as a preview or copied by a later branch. The acknowledgement keeps user/assistant alternation
when the client sends the first message. No runtime is built; the client opens the child with
`session.resume`. The parent's project scope row is copied.

### D6. Wiki: one folder, read-only except two places

`assist.capture.wiki_path` names the wiki. Unset (the default) means capture, search, mind maps and the
wiki tools are all unavailable. Search and read never leave the folder (no `..`, no absolute path, no
symlink out, no dot folders). Capture writes follow the wiki's own inbox convention: a new file
`<wiki>/_raw/<date>-<slug>.md` with the raw-note frontmatter (`capture_source: hermes-assist`, the source
chat's id and title), created with exclusive-create so nothing is overwritten. Text the repository's
secret redaction would change is refused at capture and again at save.

### D7. Mind maps

Notes live in `<wiki>/<assist.mindmap.folder>` (default `Mind Maps`). `hash` is the SHA-256 of the
content. A put without `base_hash` only creates; with it, it replaces only if the stored hash still
matches; otherwise error 4090 with the current `{content, hash}`. Only files carrying
`hermes-mindmap` in their frontmatter are listed, read, replaced or deleted. Delete moves the file to
`.trash` in the vault (the nearest folder at or above the wiki that holds `.obsidian`).

### D8. Enrich eagerness and the review rules

`ui_surfaces.guidance.escalation_guidance(names, eagerness)`: 2 is the default ladder; 0 replaces the
block with a text-only rule; the reserved 1 is the ladder without the "do not wait to be asked" line;
3 and 4 append one line each, and 4 allows three cards in a reply instead of two. The level is read
when the agent is built, like the rest of that section, so it reaches sessions created afterwards.

Five rules from a review against the field guides were added in the same pass: missing data and
unconfirmed actions, when a card may carry an action, the "do not wait to be asked" line (2 and above),
a chart summary that states the finding, and one purpose and at most two cards per reply. The first,
second and fourth hold at every level. So the default guidance is NOT byte-identical to the guidance
before this change: sessions built after deploy get a new system prompt section once.

## Risks

- The judge's 2.5 s deadline is tight for a subscription model reached through a local process. A slow
  judge costs nothing but the benefit: the turn runs on the main model.
- A capture note's `category: skills` follows the raw-note reference as written; the wiki's ingest
  step re-files it.
