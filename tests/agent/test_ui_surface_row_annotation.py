"""Annotating a stored tool-result row for display does not change what a model receives.

A UI surface is anchored to the ``ui_render`` tool-result row by ``display_kind: "ui_surface"`` and a
``display_metadata`` object (docs/ui-surfaces.md §6), written after the row was persisted. These tests
rebuild the next turn's request from such a session, on both reload paths, and compare it with the
request the same session produced before the annotation.
"""

from types import SimpleNamespace

import pytest

from agent.turn_context import build_api_messages
from tests.agent import test_in_place_preflight_rewind as _rewind

session = _rewind.session  # shared fixture: a real AIAgent on a real SessionDB, provider mocked

CALL_ID = "call_surface_1"
RESULT = '{"surface_id": "s_9f2c41a07b3e", "revision": 1, "viewer_can_draw": true}'
ANNOTATION = {"surface_id": "s_9f2c41a07b3e", "name": "option_compare", "renderer": "a2ui", "revision": 1,
              "title": "Option comparison", "status": "ready", "fallback_text": "Three options; B is cheapest."}


def _seed(db) -> int:
    db.create_session("sid", source="desktop")
    db.append_message("sid", "user", "Compare the three options")
    db.append_message("sid", "assistant", "", tool_calls=[
        {"id": CALL_ID, "type": "function", "function": {"name": "ui_render", "arguments": "{}"}}])
    db.append_message("sid", "tool", RESULT, tool_name="ui_render", tool_call_id=CALL_ID)
    db.append_message("sid", "assistant", "B is the cheapest of the three.")
    db.append_message("sid", "user", "Why is B cheaper?")
    return db.tool_result_row_ids("sid", CALL_ID)[0]


def _reloads(db) -> dict:
    from gateway.run import _build_gateway_agent_history
    return {
        "transcript": _build_gateway_agent_history(db.get_messages_as_conversation("sid", repair_alternation=True))[0],
        "plain": db.get_messages_as_conversation("sid"),
        "resume": db.get_resume_conversations("sid")[0],
    }


def _request(agent, history: list) -> list:
    agent._current_turn_timestamp = 1_800_000_000.0  # the turn clock a real turn start stamps
    return build_api_messages(
        agent, history, current_turn_user_idx=len(history) - 1, ext_prefetch_cache="", plugin_user_context="",
        moa_config=None, active_system_prompt="")[0]


@pytest.mark.parametrize("path", ["transcript", "plain", "resume"])
def test_an_annotated_tool_row_sends_the_same_request_as_a_plain_one(session, path):
    db, agent = session
    row_id = _seed(db)
    before = _request(agent, _reloads(db)[path])

    assert db.set_message_display("sid", row_id, display_kind="ui_surface", display_metadata=ANNOTATION)

    reloaded = _reloads(db)[path]
    tool_row = next(m for m in reloaded if m.get("role") == "tool")
    assert tool_row["display_kind"] == "ui_surface" and tool_row["display_metadata"] == ANNOTATION
    after = _request(agent, reloaded)
    assert after == before
    sent_tool = next(m for m in after if m.get("role") == "tool")
    assert (sent_tool["content"], sent_tool["tool_call_id"]) == (RESULT, CALL_ID)
    assert not {"display_kind", "display_metadata"} & {key for message in after for key in message}


def test_the_next_real_turn_keeps_the_tool_call_and_its_result_paired(session):
    """The provider request of a turn run after the annotation: the call, then its unchanged result."""
    from gateway.run import _build_gateway_agent_history
    db, agent = session
    row_id = _seed(db)
    db.set_message_display("sid", row_id, display_kind="ui_surface", display_metadata=ANNOTATION)
    history = _build_gateway_agent_history(db.get_messages_as_conversation("sid", repair_alternation=True))[0]
    question = history.pop()["content"]
    reply = SimpleNamespace(content="Fewer moving parts.", tool_calls=None)
    response = SimpleNamespace(choices=[SimpleNamespace(message=reply, finish_reason="stop")], model="test/model",
                               usage=SimpleNamespace(prompt_tokens=100, completion_tokens=5, total_tokens=105))
    agent.client.chat.completions.create.side_effect = [response]

    agent.run_conversation(user_message=question, conversation_history=history, task_id="sid",
                           persist_user_message=question)

    sent = agent.client.chat.completions.create.call_args.kwargs["messages"]
    roles = [m["role"] for m in sent if m["role"] != "system"]
    assert roles == ["user", "assistant", "tool", "assistant", "user"]
    call, result = sent[-4], sent[-3]
    assert call["tool_calls"][0]["id"] == CALL_ID
    assert (result["tool_call_id"], result["content"]) == (CALL_ID, RESULT)
    # The system prompt is left out of the search: it quotes the repository's recent commit subjects.
    conversation = str([m for m in sent if m["role"] != "system"])
    assert "ui_surface" not in conversation and "Option comparison" not in conversation
    # The annotation is still on the stored row after the turn wrote its own rows.
    stored = next(m for m in db.get_messages("sid") if m["id"] == row_id)
    assert stored["display_kind"] == "ui_surface" and stored["content"] == RESULT
