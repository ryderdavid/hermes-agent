"""One whole turn with ``ui_render`` in it: a real AIAgent, the real tool executor and the real tool,
on a real SessionDB behind a live gateway session; only the model and the socket are replaced.

This is where the pieces a unit test takes on trust meet: the tool-call id reaches the tool, the
tool-result row is stored before the completion event fires, the row is annotated, the snapshot goes
to the session's client, the model reads the plain tool result, and the next request is unchanged.
"""

import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hermes_state import SessionDB
from tests.ui_surfaces.conftest import load
from tui_gateway import server
from ui_surfaces import a2ui
from ui_surfaces.store import SurfaceStore

CARD = load("render/valid_follow_up_card.json")["tool_args"]
# The fixtures replayed here are catalog version 1 payloads, so this viewer draws version 1 (as the app did
# before catalog 1.1); test_ui_surfaces_catalog_versions.py covers version 1.1 viewers.
SURFACES = {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [a2ui.HERMES_V1_CATALOG_ID]}}}


class _Phone:
    def __init__(self) -> None:
        self.frames: list = []

    def write(self, frame) -> bool:
        self.frames.append(frame)
        return True


def _reply(content, tool_calls=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="tool_calls" if tool_calls else "stop")],
        model="test/model", usage=SimpleNamespace(prompt_tokens=200, completion_tokens=20, total_tokens=220))


@pytest.fixture
def turn(tmp_path, monkeypatch):
    from run_agent import AIAgent

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("chat", source="desktop")
    monkeypatch.setattr(server, "_get_db", lambda: db)
    phone = _Phone()
    record = {"session_key": "chat", "history": [], "history_lock": threading.RLock(), "transport": phone,
              "agent": None, "running": False}
    monkeypatch.setattr(server, "_sessions", {"ui-1": record})
    server.dispatch({"id": 1, "method": "client.capabilities", "params": {"surfaces": SURFACES}}, transport=phone)
    enabled, disabled = server._surface_session_toolsets("ui-1", ["file"], None)
    with patch("agent.process_bootstrap.OpenAI"):
        agent = AIAgent(
            api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", model="test/model",
            quiet_mode=True, session_db=db, session_id="chat", skip_context_files=True, skip_memory=True,
            platform="desktop", enabled_toolsets=enabled, disabled_toolsets=disabled,
            tool_progress_callback=lambda event, name=None, preview=None, args=None, **kw: server._on_tool_progress(
                "ui-1", event, name, preview, args, **kw))
    agent.client, agent.tool_delay, agent.save_trajectories = MagicMock(), 0, False
    record["agent"] = agent

    def run(prompt: str, *replies):
        agent.client.chat.completions.create.side_effect = list(replies)
        tokens = server._set_session_context("chat", ui_session_id="ui-1")
        try:
            history = db.get_messages_as_conversation("chat", repair_alternation=True)
            return agent.run_conversation(user_message=prompt, conversation_history=history, task_id="chat",
                                          persist_user_message=prompt)
        finally:
            server._clear_session_context(tokens)

    yield SimpleNamespace(db=db, agent=agent, phone=phone, run=run)
    db.close()


def _requests(agent) -> list:
    return [call.kwargs["messages"] for call in agent.client.chat.completions.create.call_args_list]


def test_a_turn_that_draws_a_surface(turn):
    assert "ui_render" in turn.agent.valid_tool_names  # offered because the phone advertised surfaces
    call = SimpleNamespace(id="call_draw_1", type="function",
                           function=SimpleNamespace(name="ui_render", arguments=json.dumps(CARD)))

    result = turn.run("Compare the three hosting options",
                      _reply("Here are the three options side by side.", [call]),
                      _reply("B is the cheapest; A needs no ops work."))

    assert result["final_response"] == "B is the cheapest; A needs no ops work."
    surface = SurfaceStore(turn.db).find_by_name("chat", "option_compare")
    assert surface is not None and surface.revision == 1 and surface.anchor_tool_call_id == "call_draw_1"

    # The client got the snapshot while the tool ran, on its own session, before the turn's last text.
    snapshots = [f["params"] for f in turn.phone.frames
                 if f.get("method") == "event" and f["params"]["type"] == "ui.surface.snapshot"]
    assert [(p["session_id"], p["payload"]["surface"]["surface_id"]) for p in snapshots] == [
        ("ui-1", surface.surface_id)]
    assert snapshots[0]["payload"]["surface"]["actions"] == ["pick_option", "start_thread"]

    # The stored transcript: text, the call, the surface row, text. Only the tool-result row is the surface.
    rows = turn.db.get_messages("chat")
    assert [(m["role"], m.get("display_kind")) for m in rows] == [
        ("user", None), ("assistant", None), ("tool", "ui_surface"), ("assistant", None)]
    row = rows[2]
    assert surface.message_id == row["id"] and row["tool_call_id"] == "call_draw_1"
    assert row["display_metadata"]["surface_id"] == surface.surface_id
    assert row["display_metadata"]["fallback_text"] == CARD["fallback_text"]

    # The model read the plain tool result on the same turn, with no display field anywhere.
    second_request = _requests(turn.agent)[1]
    tool_message = next(m for m in second_request if m["role"] == "tool")
    told = json.loads(tool_message["content"])
    assert (told["surface_id"], told["revision"], told["viewer_can_draw"]) == (surface.surface_id, 1, True)
    assert not any({"display_kind", "display_metadata"} & set(m) for m in second_request)


def test_the_next_turn_replays_the_surface_row_as_the_tool_result_it_was(turn):
    call = SimpleNamespace(id="call_draw_1", type="function",
                           function=SimpleNamespace(name="ui_render", arguments=json.dumps(CARD)))
    turn.run("Compare the three hosting options", _reply("Side by side:", [call]), _reply("B is the cheapest."))
    in_turn_tool_message = next(m for m in _requests(turn.agent)[1] if m["role"] == "tool")

    turn.run("Why is B cheaper?", _reply("Fewer managed services."))

    replayed = _requests(turn.agent)[-1]
    assert [m["role"] for m in replayed if m["role"] != "system"] == ["user", "assistant", "tool", "assistant", "user"]
    tool_message = next(m for m in replayed if m["role"] == "tool")
    assert tool_message["content"] == in_turn_tool_message["content"]
    assert tool_message["tool_call_id"] == "call_draw_1"
    assert next(m for m in replayed if m.get("tool_calls"))["tool_calls"][0]["id"] == "call_draw_1"
    # The system prompt is left out of the text search: it quotes the repository's recent commit subjects.
    conversation = [m for m in replayed if m["role"] != "system"]
    assert "ui_surface" not in json.dumps(conversation) and not any("display_metadata" in m for m in replayed)


def test_a_refused_call_is_corrected_within_the_turn(turn):
    bad = SimpleNamespace(id="call_bad", type="function", function=SimpleNamespace(
        name="ui_render", arguments=json.dumps({**CARD, "a2ui": 'root = Heatmap([1, 2])'})))
    good = SimpleNamespace(id="call_good", type="function",
                           function=SimpleNamespace(name="ui_render", arguments=json.dumps(CARD)))

    turn.run("Compare the options", _reply("", [bad]), _reply("", [good]), _reply("Done."))

    first_result = json.loads(next(m for m in _requests(turn.agent)[1] if m["role"] == "tool")["content"])
    assert first_result["reason"] == "unknown_component" and "Heatmap" in first_result["error"]
    surface = SurfaceStore(turn.db).find_by_name("chat", "option_compare")
    assert surface.revision == 1 and surface.anchor_tool_call_id == "call_good"
    kinds = {m["tool_call_id"]: m.get("display_kind") for m in turn.db.get_messages("chat") if m["role"] == "tool"}
    assert kinds == {"call_bad": None, "call_good": "ui_surface"}
