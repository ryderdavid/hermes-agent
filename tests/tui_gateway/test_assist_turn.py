"""The routed turn on the gateway side (OpenSpec ``assist-service``): what ``prompt.submit`` ``route``
arms, who ``message.complete`` says answered, and that stored rows keep it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.context_compressor import _DB_PERSISTED_MARKER
from hermes_cli.assist import models
from hermes_state import SessionDB
from tui_gateway import assist_turn, server
from tui_gateway.contracts.events import MessageCompletePayload

SUB = models.SUBSCRIPTION_PROVIDERS[0]
QUICK = {"provider": SUB, "id": "claude-haiku-9[1m]", "label": "Haiku 9 · Claude subscription"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(models, "provider_rows", lambda: [
        {"slug": SUB, "name": "Sub", "models": ["claude-sonnet-9[1m]", "claude-haiku-9[1m]"]}])
    models.forget_cache()
    yield home
    models.forget_cache()


def _agent(tools=("delegate_task", "read_file")):
    return SimpleNamespace(valid_tool_names=set(tools), provider="main-provider", model="main-model",
                           _assist_turn_route="stale", _assist_route_result="stale")


def _note(message, note):
    return f"{note}\n\n{message}"


def test_route_param_is_quick_delegate_or_nothing():
    assert assist_turn.requested_route({"route": "quick"}) == "quick"
    assert assist_turn.requested_route({"route": "delegate"}) == "delegate"
    assert assist_turn.requested_route({"route": "main"}) is None
    assert assist_turn.requested_route({}) is None


def test_a_plain_turn_arms_nothing_and_clears_stale_state(home):
    agent, session = _agent(), {"assist_turn": {"route": "quick"}}
    assert assist_turn.stage(session, agent, "hello", _note) == "hello"
    assert agent._assist_turn_route is None and agent._assist_route_result is None
    assert session["assist_turn"] is None and assist_turn.finish(session, agent, {}) is None


def test_quick_arms_the_quick_model_for_one_turn(home):
    agent, session = _agent(), {"assist_route": "quick"}
    assert assist_turn.stage(session, agent, "thanks!", _note) == "thanks!"  # the model input is untouched
    assert agent._assist_turn_route == {"provider": SUB, "model": "claude-haiku-9[1m]", "reasoning_effort": "low"}
    assert "assist_route" not in session
    # The agent ran the turn on the quick model (agent/voice_turn_route.py records it).
    agent._assist_route_result = {"routed": True, "provider": SUB, "model": "claude-haiku-9[1m]"}
    who = assist_turn.finish(session, agent, {})
    assert who == {**QUICK, "route": "quick"}
    MessageCompletePayload.model_validate({"text": "ok", "status": "complete", "answered_by": who})
    assert session["assist_turn"] is None


def test_a_quick_turn_that_fell_back_to_the_main_model_is_not_labelled(home):
    agent, session = _agent(), {"assist_route": "quick"}
    assist_turn.stage(session, agent, "thanks!", _note)
    agent._assist_route_result = {"routed": False}
    assert assist_turn.finish(session, agent, {}) is None


def test_quick_without_a_quick_model_runs_as_usual(home, monkeypatch):
    monkeypatch.setattr(models, "provider_rows", list)
    models.forget_cache()
    agent, session = _agent(), {"assist_route": "quick"}
    assert assist_turn.stage(session, agent, "thanks!", _note) == "thanks!"
    assert agent._assist_turn_route is None and session["assist_turn"] is None


def test_delegate_adds_a_model_only_note_and_names_the_main_model(home):
    agent, session = _agent(), {"assist_route": "delegate"}
    staged = assist_turn.stage(session, agent, "find every TODO", _note)
    assert staged == f"{assist_turn.DELEGATE_NOTE}\n\nfind every TODO" and "delegate_task" in staged
    assert agent._assist_turn_route is None
    assert assist_turn.finish(session, agent, {}) == {
        "provider": "main-provider", "id": "main-model", "label": "Main Model · main-provider", "route": "delegate"}


def test_delegate_without_the_tool_changes_nothing(home):
    agent, session = _agent(tools=("read_file",)), {"assist_route": "delegate"}
    assert assist_turn.stage(session, agent, "find every TODO", _note) == "find every TODO"
    assert assist_turn.finish(session, agent, {}) is None


def test_answered_by_is_stored_on_the_turns_assistant_rows_and_shown_again(home, tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("s1", source="desktop", model="main-model")
    db.append_messages_batch("s1", [{"role": "user", "content": "before"}, {"role": "assistant", "content": "earlier"},
                                    {"role": "user", "content": "thanks!"}, {"role": "assistant", "content": "welcome"}])
    stored = db.get_resume_conversations("s1")[1]
    messages = [{**m, _DB_PERSISTED_MARKER: True} for m in stored]
    agent = SimpleNamespace(_session_db=db, session_id="s1", _persist_user_message_idx=2,
                            _assist_route_result={"routed": True, "provider": SUB, "model": "claude-haiku-9[1m]"})
    session = {"assist_turn": {"route": "quick", "model": QUICK}, "session_key": "s1"}
    who = assist_turn.finish(session, agent, {"messages": messages})
    assert who == {**QUICK, "route": "quick"}
    assert messages[3]["display_metadata"] == {"answered_by": who}
    assert "display_metadata" not in messages[1] or not (messages[1].get("display_metadata") or {}).get("answered_by")

    reloaded = server._history_to_messages(db.get_resume_conversations("s1")[1])
    assert [m.get("answered_by") for m in reloaded] == [None, None, None, who]

    from gateway.platforms.api_server import APIServerAdapter
    rows = [APIServerAdapter._message_response(m) for m in db.get_messages("s1")]
    assert [row.get("answered_by") for row in rows] == [None, None, None, who]
    db.close()
