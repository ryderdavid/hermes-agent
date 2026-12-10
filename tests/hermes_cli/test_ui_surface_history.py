"""``GET /api/sessions/{id}/messages`` returns a surface's transcript row with ``display_kind:
"ui_surface"`` and the metadata of docs/ui-surfaces.md §6, unchanged; a client that does not know the
kind still gets an ordinary tool row."""

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.ui_surfaces.conftest import honest, load

CARD = honest(load("render/valid_follow_up_card.json")["tool_args"])


@pytest.fixture
def served(tmp_path, monkeypatch):
    """A stored chat with one rendered, annotated surface; yields ``(client, surface, row id, tool result)``."""
    from hermes_state import SessionDB
    from ui_surfaces import a2ui, service
    from ui_surfaces.capabilities import ViewerSupport

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("hermes_state.DEFAULT_DB_PATH", home / "state.db")
    db = SessionDB(home / "state.db")
    try:
        db.create_session(session_id="chat", source="desktop")
        db.append_message("chat", "user", "Compare the three options")
        db.append_message("chat", "assistant", "Here they are side by side.", tool_calls=[
            {"id": "call_1", "type": "function", "function": {"name": "ui_render", "arguments": "{}"}}])
        rendered = service.render(db, "chat", CARD, ViewerSupport(True, (a2ui.HERMES_V1_CATALOG_ID,)), tool_call_id="call_1")
        result = json.dumps({"surface_id": rendered.surface.surface_id, "revision": 1, "viewer_can_draw": True})
        db.append_message("chat", "tool", result, tool_name="ui_render", tool_call_id="call_1")
        db.append_message("chat", "assistant", "B is the cheapest.")
        (surface,) = service.annotate_pending(db, "chat")
        (row_id,) = db.tool_result_row_ids("chat", "call_1")
    finally:
        db.close()

    from hermes_cli.web_routers.sessions import manage_router
    app = FastAPI()
    app.include_router(manage_router)
    with TestClient(app) as client:
        yield client, surface, row_id, result


def test_rest_history_returns_the_surface_row_with_its_kind_and_metadata(served):
    client, surface, row_id, result = served

    page = client.get("/api/sessions/chat/messages?limit=10&order=oldest").json()

    row = next(m for m in page["messages"] if m.get("display_kind") == "ui_surface")
    assert row["display_metadata"] == {
        "surface_id": surface.surface_id, "name": "option_compare", "renderer": "a2ui", "revision": 1,
        "title": "Option comparison", "status": "ready", "fallback_text": CARD["fallback_text"]}
    assert list(row["display_metadata"]) == list(load("history/ui_surface_row.json")["row"]["display_metadata"])
    assert surface.message_id == row_id == row["id"]
    # Still an ordinary tool row for a client that does not know the kind: role, content and pairing intact.
    assert (row["role"], row["content"], row["tool_call_id"], row["tool_name"]) == ("tool", result, "call_1", "ui_render")
    # In order with the surrounding text: text, the call, the surface row, text.
    assert [m["role"] for m in page["messages"]] == ["user", "assistant", "tool", "assistant"]
    assert [m.get("display_kind") for m in page["messages"]].count("ui_surface") == 1


def test_the_metadata_follows_the_surface_when_it_changes(served, tmp_path):
    client, surface, row_id, _result = served
    from hermes_state import SessionDB
    from ui_surfaces import service
    from ui_surfaces.capabilities import ViewerSupport
    from ui_surfaces.store import SurfaceStore
    db = SessionDB(tmp_path / ".hermes" / "state.db")
    try:
        service.render(db, "chat", {**CARD, "title": "Options, revised", "fallback_text": "B still wins."},
                       ViewerSupport(False), tool_call_id="call_2")
        service.annotate_row(db, "chat", SurfaceStore(db).remove("chat", surface.surface_id))
    finally:
        db.close()

    page = client.get("/api/sessions/chat/messages?limit=10&order=oldest").json()

    row = next(m for m in page["messages"] if m["id"] == row_id)
    assert row["display_kind"] == "ui_surface"
    assert (row["display_metadata"]["revision"], row["display_metadata"]["title"], row["display_metadata"]["status"],
            row["display_metadata"]["fallback_text"]) == (3, "Options, revised", "removed", "B still wins.")
