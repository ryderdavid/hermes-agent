"""Default GET /api/sessions/{id}/messages serves semantic activity: display-only review cards and
vetted tool purpose fields, without compacted model turns or raw tool-row metadata."""

from __future__ import annotations

import asyncio

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from agent.review_lesson import REVIEW_DISPLAY_KIND
from agent.tool_activity import METADATA_KEY
from gateway.config import PlatformConfig
from gateway.platforms.api_server import APIServerAdapter
from hermes_state import SessionDB


@pytest.fixture
def session_db(tmp_path):
    db = SessionDB(tmp_path / "state.db")
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def adapter(session_db):
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    adapter._session_db = session_db
    return adapter


async def _aget(adapter, path):
    app = web.Application()
    app.router.add_get("/api/sessions/{session_id}/messages", adapter._handle_session_messages)
    async with TestClient(TestServer(app)) as client:
        response = await client.get(path)
        assert response.status == 200
        return await response.json()


def _get(adapter, path):
    # Sync wrapper: the real aiohttp route under a real server, no async test plugin needed.
    return asyncio.run(_aget(adapter, path))


def _seed(db: SessionDB, sid: str) -> dict:
    db.create_session(sid, "api_server")
    db.append_message(sid, "user", "fix the build")
    db.append_message(sid, "assistant", "", tool_calls=[{"id": "c1", "type": "function", "function": {
        "name": "terminal", "arguments": "{\"command\": \"make\"}"}}])
    tool_id = db.append_message(sid, "tool", "ok", tool_name="terminal", tool_call_id="c1")
    assert db.merge_message_display_metadata(sid, tool_id, {
        METADATA_KEY: {"purpose": "Building the project", "action_category": "command"},
        "internal_secret": "must-not-leak"})
    db.append_message(sid, "assistant", "Done.")
    record = {"text": "💾 Self-improvement review: Skill updated", "headline": "Learned the build step",
              "explanation": "Saved how to build.", "review_id": "rev-1", "actions": ["Skill updated"]}
    db.append_display_row(sid, role="assistant", content=record["text"],
                          display_kind=REVIEW_DISPLAY_KIND, display_metadata=record)
    db.append_message(sid, "user", "thanks")
    return record


def test_default_route_serves_review_card_and_tool_purpose(adapter, session_db, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    record = _seed(session_db, "sem-1")
    body = _get(adapter, "/api/sessions/sem-1/messages")
    data = body["data"]
    contents = [m.get("content") for m in data]
    # Chronological, review card in place between the answer and the follow-up.
    assert contents.index("Done.") < contents.index(record["text"]) < contents.index("thanks")
    review = next(m for m in data if m.get("display_kind") == REVIEW_DISPLAY_KIND)
    assert review["role"] == "assistant" and review["display_metadata"] == record
    tool = next(m for m in data if m["role"] == "tool")
    assert tool["purpose"] == "Building the project" and tool["action_category"] == "command"
    assert "display_metadata" not in tool and "must-not-leak" not in str(body)


def test_default_route_still_excludes_compacted_model_turns(adapter, session_db, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    record = _seed(session_db, "sem-2")
    session_db.archive_and_compact(
        "sem-2", [{"role": "user", "content": "summary"}, {"role": "user", "content": "thanks"}],
        watermark=session_db.get_active_message_watermark("sem-2"), tail_count=1)
    contents = [m.get("content") for m in (_get(adapter, "/api/sessions/sem-2/messages"))["data"]]
    assert "fix the build" not in contents and "Done." not in contents
    assert record["text"] in contents and contents.count(record["text"]) == 1


def test_oldest_pagination_counts_review_row(adapter, session_db, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    record = _seed(session_db, "sem-3")
    first = (_get(adapter, "/api/sessions/sem-3/messages?order=oldest&limit=4"))["data"]
    rest = (_get(adapter, "/api/sessions/sem-3/messages?order=oldest&limit=4&offset=4"))["data"]
    ids = [m["id"] for m in first + rest]
    assert ids == sorted(ids) and len(ids) == len(set(ids)) == 6
    assert rest[0]["content"] == record["text"]


def test_model_read_never_loads_review_row(session_db):
    record = _seed(session_db, "sem-4")
    assert record["text"] not in [m.get("content") for m in session_db.get_messages_as_conversation("sem-4")]
    assert record["text"] not in [m.get("content") for m in session_db.get_messages("sem-4")]


def test_default_route_serves_a_worker_published_surface_row(adapter, session_db, tmp_path, monkeypatch):
    """A worker-published card (``anchor_worker_surface``) or a user-created canvas is a display-only
    ``ui_surface`` row: the default page must restore it on reopen (hermes-agent-y36 / hmy-sryp), once."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    session_db.create_session("vis-1", "api_server")
    session_db.append_message("vis-1", "user", "make a card")
    session_db.append_message("vis-1", "assistant", "One worker was dispatched.")
    meta = {"surface_id": "s_1", "name": "worker_preview_test", "revision": 1, "worker_id": "sa-0-x"}
    session_db.append_display_row("vis-1", role="assistant", content="hello from the worker",
                                  display_kind="ui_surface", display_metadata=meta)
    session_db.append_message("vis-1", "assistant", "Published.")
    data = _get(adapter, "/api/sessions/vis-1/messages")["data"]
    surfaces = [m for m in data if m.get("display_kind") == "ui_surface"]
    assert len(surfaces) == 1 and surfaces[0]["display_metadata"] == meta
    contents = [m.get("content") for m in data]
    assert contents.index("One worker was dispatched.") < contents.index("hello from the worker") < contents.index("Published.")
