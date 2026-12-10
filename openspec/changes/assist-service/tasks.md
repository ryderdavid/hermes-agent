## 1. Logic package

- [x] 1.1 `hermes_cli/assist/settings.py`: read `assist:`, validate changes, build the settings result
- [x] 1.2 `hermes_cli/assist/models.py`: candidates, subscription-first default picks, pinned tasks
- [x] 1.3 `hermes_cli/assist/llm.py`: one call with a hard deadline; JSON reply parsing
- [x] 1.4 `hermes_cli/assist/triage.py`: rule table, judge prompt, verdict handling, fallback
- [x] 1.5 `hermes_cli/assist/branching.py`: branch context note, merge-back text
- [x] 1.6 `hermes_cli/assist/wiki.py`, `capture.py`: confined search/read, capture, inbox save
- [x] 1.7 `hermes_cli/assist/mindmap.py`: notes list/get/put/delete, expand, from_chat

## 2. Gateway

- [x] 2.1 Contracts `tui_gateway/contracts/assist.py`; `route` on `prompt.submit`; `answered_by` on
      `message.complete`; regenerate the TypeScript and OpenRPC contract
- [x] 2.2 Handlers `tui_gateway/methods_assist.py`, registered as long handlers
- [x] 2.3 Routed turn: `tui_gateway/assist_turn.py`, the quick route in `agent/voice_turn_route.py`,
      `answered_by` stored and shown again (WS history, API server)
- [x] 2.4 Auxiliary tasks `assist_judge`, `assist_write` in the config defaults and the model picker

## 3. Model-facing

- [x] 3.1 `wiki_search` / `wiki_read` tools, toolset `wiki`, metrics schema enums, guidance block
- [x] 3.2 Eagerness in the "How far to go" guidance; level 2 is the default
- [x] 3.3 Five review rules in the surface guidance (missing data, actions, proactivity, summaries, budget)

## 4. Tests

- [x] 4.1 Rule table, judge parsing, fallback, deadline (`tests/hermes_cli/test_assist_triage.py`)
- [x] 4.2 Settings and model choice (`tests/hermes_cli/test_assist_settings_models.py`)
- [x] 4.3 Branch/merge text, capture, wiki confinement, mind maps (`tests/hermes_cli/test_assist_*.py`)
- [x] 4.4 RPC methods end to end on temp stores (`tests/tui_gateway/test_assist_methods.py`)
- [x] 4.5 Routed turn: override, restore, error path (`tests/agent/test_assist_quick_route.py`,
      `tests/tui_gateway/test_assist_turn.py`)
- [x] 4.6 Contract shapes against the protocol document (`tests/tui_gateway/contracts/test_assist.py`)
- [x] 4.7 Guidance levels and wiki tools (`tests/ui_surfaces/test_enrich_eagerness.py`,
      `tests/tools/test_wiki_tool.py`)

## 5. Not in this change

- [ ] 5.1 Deploy to the live install and check against real providers (judge latency, a quick turn on
      the Claude subscription route, a capture save into the real wiki inbox)
- [ ] 5.2 The "Google AI Ultra plan" section of the protocol document
- [ ] 5.3 The dashboard REST transcript shows `answered_by` only inside `display_metadata`
