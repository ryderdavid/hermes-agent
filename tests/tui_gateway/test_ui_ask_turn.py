"""One whole turn with ``ui_ask`` in it: a real AIAgent, the real tool executor and the real tool, on a
real SessionDB behind a live gateway session; only the model and the socket are replaced.

The turn runs on its own thread and parks in the tool; the test plays the app: it reads the form from
the events, answers it with ``ui.surface.action`` (or stops the turn), and the turn goes on.
"""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hermes_state import SessionDB
from tests.tui_gateway.test_ui_ask import ANSWER, FORM, SURFACES, _Transport, _until
from tui_gateway import server
from ui_surfaces import asks
from ui_surfaces.store import SurfaceStore


def _reply(content, tool_calls=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="tool_calls" if tool_calls else "stop")],
        model="test/model", usage=SimpleNamespace(prompt_tokens=200, completion_tokens=20, total_tokens=220))


def _ask_call(**over):
    return SimpleNamespace(id="call_ask_1", type="function",
                           function=SimpleNamespace(name="ui_ask", arguments=json.dumps({**FORM, **over})))


@pytest.fixture
def turn(tmp_path, monkeypatch):
    from run_agent import AIAgent

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("chat", source="desktop")
    monkeypatch.setattr(server, "_get_db", lambda: db)
    phone = _Transport()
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
    box: dict = {}

    def run(prompt: str, *replies):
        agent.client.chat.completions.create.side_effect = list(replies)
        tokens = server._set_session_context("chat", ui_session_id="ui-1")
        try:
            history = db.get_messages_as_conversation("chat", repair_alternation=True)
            box["result"] = agent.run_conversation(user_message=prompt, conversation_history=history,
                                                   task_id="chat", persist_user_message=prompt)
        finally:
            server._clear_session_context(tokens)

    def start(prompt: str, *replies) -> threading.Thread:
        thread = threading.Thread(target=run, args=(prompt, *replies), daemon=True)
        thread.start()
        return thread

    def events(kind: str) -> list:
        return [f["params"]["payload"] for f in phone.frames
                if f.get("method") == "event" and f["params"]["type"] == f"ui.surface.{kind}"]

    def call(method, **params):
        return server.dispatch({"id": 9, "method": method, "params": {"session_id": "ui-1", **params}}, transport=phone)

    yield SimpleNamespace(db=db, agent=agent, phone=phone, start=start, events=events, call=call, box=box,
                          store=SurfaceStore(db))
    if (left := asks.find("chat")) is not None:
        agent.interrupt()
        _until(lambda: left.outcome is not None)
    db.close()


def test_a_turn_that_asks_waits_for_the_answer_and_goes_on_with_it(turn):
    assert {"ui_render", "ui_ask"} <= set(turn.agent.valid_tool_names)
    thread = turn.start("Sign me up", _reply("I need two things from you.", [_ask_call()]),
                        _reply("Welcome, Ada: you are on the Pro plan."))

    # The app hears of the form while the tool call is parked, and finds it again from a cold start.
    form = _until(lambda: next((p["surface"] for p in turn.events("snapshot")), None))
    assert (form["status"], form["actions"], form["name"]) == ("waiting", ["submit"], "signup")
    assert turn.call("ui.surface.list")["result"]["open_asks"] == [form["surface_id"]]
    assert thread.is_alive() and turn.agent.client.chat.completions.create.call_count == 1

    answered = turn.call("ui.surface.action", surface_id=form["surface_id"], revision=form["revision"],
                         action="submit", request_id="req-1", context=ANSWER)
    thread.join(20)

    assert not thread.is_alive() and answered["result"] == {"kind": "answer", "revision": 2}
    assert turn.box["result"]["final_response"] == "Welcome, Ada: you are on the Pro plan."
    # The model read the answer as the tool's result, on the same turn.
    second_request = turn.agent.client.chat.completions.create.call_args_list[1].kwargs["messages"]
    told = json.loads(next(m for m in second_request if m["role"] == "tool")["content"])
    assert told == {"answered": True, "action": "submit", "context": ANSWER, "surface_id": form["surface_id"],
                    "name": "signup"}
    # No hidden turn was submitted: the conversation is user, call, result, text.
    rows = turn.db.get_messages("chat")
    assert [(m["role"], m.get("display_kind")) for m in rows] == [
        ("user", None), ("assistant", None), ("tool", "ui_surface"), ("assistant", None)]
    # The row is the surface, as answered; the app was told by a status event, and a read shows the answer.
    surface = turn.store.get("chat", form["surface_id"])
    assert (surface.status, surface.revision, surface.message_id) == ("answered", 2, rows[2]["id"])
    assert rows[2]["tool_name"] == "ui_ask" and rows[2]["display_metadata"]["status"] == "answered"
    assert [(p["status"], p["revision"], p["answer"]["context"]) for p in turn.events("status")] == [
        ("answered", 2, ANSWER)]
    got = turn.call("ui.surface.get", surface_id=form["surface_id"])["result"]["surface"]
    assert got["payload"]["answer"]["context"] == ANSWER and got["message_id"] == str(rows[2]["id"])
    assert turn.call("ui.surface.list")["result"]["open_asks"] == []


def test_stopping_the_turn_releases_the_parked_call_and_closes_the_form(turn):
    thread = turn.start("Sign me up", _reply("", [_ask_call()]), _reply("Stopped."))
    form = _until(lambda: next((p["surface"] for p in turn.events("snapshot")), None))
    _until(lambda: asks.find("chat", form["surface_id"]) is not None)

    started = time.monotonic()
    turn.agent.interrupt()  # what session.interrupt and the Stop button do
    thread.join(20)

    assert not thread.is_alive() and time.monotonic() - started < 5
    surface = turn.store.get("chat", form["surface_id"])
    assert (surface.status, surface.revision) == ("error", 2)
    assert [(p["status"], p["reason"]) for p in turn.events("status")] == [("error", "interrupted")]
    assert asks.find("chat") is None
    refused = turn.call("ui.surface.action", surface_id=form["surface_id"], revision=2, action="submit",
                        request_id="req-late", context=ANSWER)
    assert refused["error"]["data"] == {"reason": "not_actionable", "status": "error"}


def test_a_form_nobody_answers_times_out_and_the_turn_carries_on(turn):
    thread = turn.start("Sign me up", _reply("", [_ask_call(timeout_seconds=1)]),
                        _reply("I will ask again later."))
    thread.join(20)

    assert not thread.is_alive() and turn.box["result"]["final_response"] == "I will ask again later."
    second_request = turn.agent.client.chat.completions.create.call_args_list[1].kwargs["messages"]
    told = json.loads(next(m for m in second_request if m["role"] == "tool")["content"])
    assert (told["answered"], told["reason"]) == (False, "timeout")
    surface = turn.store.find_by_name("chat", "signup")
    assert surface.status == "error" and [p["reason"] for p in turn.events("status")] == ["timeout"]
    rows = turn.db.get_messages("chat")
    assert rows[2]["display_kind"] == "ui_surface" and rows[2]["display_metadata"]["status"] == "error"
