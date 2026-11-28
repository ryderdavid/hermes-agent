"""One whole turn with ``canvas_edit`` in it: a real AIAgent, the real tool executor and the real tool,
on a real SessionDB behind a live gateway session; only the model and the socket are replaced. The owner
edits between the agent's two calls, so the conflict path runs the way it does in a chat."""

import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hermes_state import SessionDB
from tui_gateway import server
from ui_surfaces.store import SurfaceStore

SURFACES = {"schema": 1, "renderers": {"canvas": {"versions": ["1"]}}}


def node(element_id, label):
    return {"id": element_id, "kind": "node", "label": label, "x": 0, "y": 0, "w": 160, "h": 60}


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


def _call(call_id, **args):
    return SimpleNamespace(id=call_id, type="function",
                           function=SimpleNamespace(name="canvas_edit", arguments=json.dumps(args)))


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


def _events(phone, kind) -> list:
    return [f["params"]["payload"] for f in phone.frames if f.get("method") == "event" and f["params"]["type"] == kind]


def test_a_turn_that_creates_a_canvas_then_meets_the_owners_edit(turn):
    assert "canvas_edit" in turn.agent.valid_tool_names  # offered because the phone draws canvases
    assert "ui_render" in turn.agent.valid_tool_names
    create = _call("call_c1", surface="plan", title="Release plan", fallback_text="Plan, then build.", ops=json.dumps([
        {"op": "create", "element": node("plan", "Plan")}, {"op": "create", "element": node("build", "Build")},
        {"op": "connect", "id": "e1", "source": "plan", "target": "build"}]))

    turn.run("Draw the release plan", _reply("Here is the plan.", [create]), _reply("Drawn."))

    surface = SurfaceStore(turn.db).find_by_name("chat", "plan")
    assert (surface.revision, surface.renderer, surface.anchor_tool_call_id) == (1, "canvas", "call_c1")
    (snapshot,) = _events(turn.phone, "ui.surface.snapshot")
    assert snapshot["surface"]["payload"]["document"] == surface.payload["document"]
    rows = turn.db.get_messages("chat")
    assert [(m["role"], m.get("display_kind")) for m in rows] == [
        ("user", None), ("assistant", None), ("tool", "ui_surface"), ("assistant", None)]
    assert rows[2]["display_metadata"]["renderer"] == "canvas" and surface.message_id == rows[2]["id"]

    # The owner renames a node on the phone while the agent is away.
    applied = server.dispatch({"id": 2, "method": "ui.canvas.apply", "params": {
        "session_id": "ui-1", "surface_id": surface.surface_id, "base_revision": 1, "request_id": "r-1",
        "ops": [{"op": "update", "id": "build", "patch": {"label": "Build and test"}}]}}, transport=turn.phone)
    assert applied["result"] == {"revision": 2}

    stale = _call("call_c2", surface="plan", base_revision=1, ops=json.dumps([
        {"op": "update", "id": "build", "patch": {"label": "Compile"}}, {"op": "create", "element": node("ship", "Ship")}]))
    retry = _call("call_c3", surface="plan", base_revision=2, ops=json.dumps([{"op": "create", "element": node("ship", "Ship")},
                                                                             {"op": "connect", "id": "e2", "source": "build", "target": "ship"}]))
    turn.run("Add a ship step", _reply("", [stale]), _reply("", [retry]), _reply("Added Ship; I kept your label."))

    requests = [call.kwargs["messages"] for call in turn.agent.client.chat.completions.create.call_args_list]
    told = json.loads(next(m for m in requests[-2] if m["role"] == "tool" and m["tool_call_id"] == "call_c2")["content"])
    assert told["reason"] == "stale_revision" and told["revision"] == 2 and told["changed"] == ["build"]
    assert told["changed_elements"][0]["label"] == "Build and test" and "base_revision 2" in told["error"]
    final = SurfaceStore(turn.db).find_by_name("chat", "plan")
    labels = {e["id"]: e["label"] for e in final.payload["document"]["elements"]}
    assert final.revision == 3 and labels == {"plan": "Plan", "build": "Build and test", "e1": "", "ship": "Ship", "e2": ""}
    assert [(p["base_revision"], p["revision"]) for p in _events(turn.phone, "ui.surface.patch")] == [(1, 2), (2, 3)]
    kinds = {m["tool_call_id"]: m.get("display_kind") for m in turn.db.get_messages("chat") if m["role"] == "tool"}
    assert kinds == {"call_c1": "ui_surface", "call_c2": None, "call_c3": None}  # one row is the canvas: the first
    first_row = next(m for m in turn.db.get_messages("chat") if m.get("tool_call_id") == "call_c1" and m["role"] == "tool")
    assert first_row["display_metadata"]["revision"] == 3
    assert not any({"display_kind", "display_metadata"} & set(m) for m in requests[-1])
