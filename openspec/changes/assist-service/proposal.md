## Why

The Android client's intelligence round (hermes-compose, OpenSpec `intelligence-round`) needs the gateway
to do five things it cannot do today: say whether a prompt needs the main model at all, run one turn on
a faster model without changing the chat, start a new chat that knows what the old one was about without
copying it, keep what a chat taught in the owner's wiki, and store and grow mind maps. The client is
coded against one contract, `docs/assist-protocol.md` in hermes-compose. This change is the gateway half
of that contract, all but its "Google AI Ultra plan" section.

## What Changes

- New JSON-RPC methods on the desktop gateway socket (`tui_gateway`): `assist.settings.get/set`,
  `assist.triage`, `assist.branch`, `assist.merge_back`, `assist.capture`, `assist.capture.save`,
  `assist.wiki.search`, `assist.notes.list/get/put/delete`, `assist.mindmap.expand`,
  `assist.mindmap.from_chat`. All are long handlers.
- `prompt.submit` accepts `route: "quick" | "delegate"`. `message.complete` carries `answered_by` for a
  routed turn, and the turn's stored assistant rows keep it (`display_metadata.answered_by`).
- Two auxiliary tasks, `assist_judge` and `assist_write`. Left on "auto" they do not follow the main
  model: the service picks a subscription model the owner already pays for.
- Config section `assist:` (routing models, enrich eagerness, capture mode, wiki path, mind map folder).
- Read-only model tools `wiki_search` and `wiki_read` (toolset `wiki`), offered only when a wiki folder
  is configured, with one guidance block.
- The "How far to go" prompt guidance takes an eagerness level 0..4 (2 is the default).
- Five rules added to the surface guidance from a review against the field guides (missing data, card
  actions, proactivity, chart summaries, card budget). These change the default guidance text.

## Capabilities

### New Capabilities

- `assist-service`: prompt triage, routed turns, branch with context, wiki capture and search, mind map
  notes, and the settings that steer them.

### Modified Capabilities

- None by name. `prompt.submit` and `message.complete` gain one optional field each; the surface
  guidance gains an eagerness parameter and five rules.

## Impact

- New: `hermes_cli/assist/` (logic), `tui_gateway/methods_assist.py`, `tui_gateway/assist_turn.py`,
  `tui_gateway/contracts/assist.py`, `tools/wiki_tool.py`.
- Changed: `agent/voice_turn_route.py` (the one-turn route also serves the quick route),
  `tui_gateway/prompt_turn.py`, `methods_prompt.py`, `session_history.py`, `agent_factory.py`,
  `gateway/platforms/api_server.py`, `ui_surfaces/guidance.py`, `agent/system_prompt.py`,
  `hermes_cli/config_defaults.py`, `toolsets.py`, the shared-metrics schema enums, and the generated
  wire contract.
- Writes outside Hermes' own home: only inside the configured wiki folder, and only new capture notes
  in its inbox and mind map notes in its mind map folder (a deleted map moves to the vault's `.trash`).
- No new dependency. No stored-data migration.
