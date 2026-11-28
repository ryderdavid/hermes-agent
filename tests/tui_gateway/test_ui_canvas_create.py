"""``ui.canvas.create`` (docs/ui-surfaces.md C4a): the app creates an empty canvas, anchored to a transcript
row that history shows and the model is never sent, and the agent can find it."""

import json

import pytest

from tests.tui_gateway import test_ui_canvas as canvas_tests
from tui_gateway import server

gw, node = canvas_tests.gw, canvas_tests.node  # gw: the fixture of the canvas tests


def _create(gw, **over):
    return gw.call("ui.canvas.create", **{"title": "Trip plan", "request_id": "c-1", **over})


def test_the_app_creates_an_empty_canvas_and_every_client_is_told(gw):
    response = _create(gw)

    surface = response["result"]["surface"]
    stored = gw.store.find_by_name("chat", "canvas_1")
    assert (surface["surface_id"], surface["name"], surface["revision"]) == (stored.surface_id, "canvas_1", 1)
    assert (surface["renderer"], surface["renderer_version"], surface["status"]) == ("canvas", "1", "ready")
    assert (surface["title"], surface["fallback_text"]) == ("Trip plan", "Empty canvas.")
    assert surface["actions"] == ["ask_about", "start_thread"] and "catalog_id" not in surface
    assert surface["payload"] == {"document": {"schema": 1, "elements": []}, "facts": {}}
    assert surface["message_id"] == str(stored.message_id)  # anchored at once: the row is written with it
    assert gw.events("ui.surface.snapshot") == [{"surface": surface}]
    assert [s["surface_id"] for s in gw.call("ui.surface.list")["result"]["surfaces"]] == [stored.surface_id]
    assert gw.call("ui.surface.get", surface_id=stored.surface_id)["result"]["surface"] == surface


def test_its_transcript_row_is_shown_in_history_and_never_sent_to_the_model(gw):
    from gateway.platforms.api_server import APIServerAdapter
    gw.db.append_message("chat", "user", "Let's plan the trip")
    gw.db.append_message("chat", "assistant", "Gladly.")
    before = gw.db.get_session("chat")["message_count"]

    surface = _create(gw)["result"]["surface"]
    gw.db.append_message("chat", "user", "I made a canvas for it")

    shown = gw.db.get_messages("chat", include_compacted=True)  # what a display read returns
    assert [(m["role"], m["content"], m.get("display_kind")) for m in shown] == [
        ("user", "Let's plan the trip", None), ("assistant", "Gladly.", None),
        ("assistant", "Empty canvas.", "ui_surface"), ("user", "I made a canvas for it", None)]
    row = shown[2]
    assert str(row["id"]) == surface["message_id"]
    assert row["display_metadata"] == {
        "surface_id": surface["surface_id"], "name": "canvas_1", "renderer": "canvas", "revision": 1,
        "title": "Trip plan", "status": "ready", "fallback_text": "Empty canvas."}
    assert APIServerAdapter._message_response(row)["display_metadata"] == row["display_metadata"]
    # The model's transcript, live or resumed, does not hold the row; nor do the session's counters.
    replayed = gw.db.get_messages_as_conversation("chat", repair_alternation=True)
    assert [(m["role"], m["content"]) for m in replayed] == [
        ("user", "Let's plan the trip"), ("assistant", "Gladly."), ("user", "I made a canvas for it")]
    assert [m["content"] for m in gw.db.get_messages("chat")] == [
        "Let's plan the trip", "Gladly.", "I made a canvas for it"]
    assert gw.db.get_session("chat")["message_count"] == before + 1
    assert gw.sessions["ui-1"]["history"] == []  # nothing was put in the live agent's history either


def test_a_repeated_request_id_creates_nothing_more(gw):
    first = _create(gw)["result"]["surface"]
    again = _create(gw, title="Another title")["result"]["surface"]
    assert again == first and len(gw.events("ui.surface.snapshot")) == 1
    assert len(gw.store.list_for("chat")) == 1
    assert len([m for m in gw.db.get_messages("chat", include_compacted=True) if m.get("display_kind") == "ui_surface"]) == 1
    second = _create(gw, request_id="c-2")["result"]["surface"]
    assert (second["name"], second["surface_id"] != first["surface_id"]) == ("canvas_2", True)


def test_a_valid_unused_name_is_kept_and_any_other_is_replaced_by_a_generated_one(gw):
    assert _create(gw, name="trip")["result"]["surface"]["name"] == "trip"
    assert _create(gw, name="trip", request_id="c-2")["result"]["surface"]["name"] == "canvas_1"  # in use
    assert _create(gw, name="Trip Plan!", request_id="c-3")["result"]["surface"]["name"] == "canvas_2"  # not a name
    assert _create(gw, name="canvas_3", request_id="c-4")["result"]["surface"]["name"] == "canvas_3"
    assert _create(gw, request_id="c-5")["result"]["surface"]["name"] == "canvas_4"
    assert _create(gw, session_id="ui-2", request_id="c-6")["result"]["surface"]["name"] == "canvas_1"  # per chat


@pytest.mark.parametrize("over", [{"title": ""}, {"title": "t" * 201}, {"title": None}, {"request_id": ""},
                                  {"request_id": "r" * 129}, {"name": 7}, {"colour": "red"}])
def test_malformed_params_answer_4000_and_create_nothing(gw, over):
    assert _create(gw, **over)["error"]["code"] == 4000
    assert gw.store.list_for("chat") == [] and gw.emitted == []


def test_the_surface_limit_applies(gw):
    for n in range(200):
        gw.store.save("chat", f"s_{n:012x}", name=f"card_{n}", renderer="a2ui", renderer_version="1.0", catalog_id="c",
                      title="t", fallback_text="f", actions=(), payload={"messages": []})
    refused = _create(gw)
    assert refused["error"]["code"] == 4013
    assert refused["error"]["data"] == {"reason": "limit_exceeded", "limit": "surfaces per conversation", "max": 200}
    assert gw.emitted == [] and len(gw.store.list_for("chat")) == 200
    assert not [m for m in gw.db.get_messages("chat", include_compacted=True) if m.get("display_kind")]


def test_another_session_cannot_see_or_edit_it(gw):
    surface_id = _create(gw)["result"]["surface"]["surface_id"]
    assert gw.call("ui.surface.get", session_id="ui-2", surface_id=surface_id)["error"]["data"] == {
        "reason": "unknown_surface"}
    assert gw.call("ui.surface.list", session_id="ui-2")["result"]["surfaces"] == []


def test_the_owner_draws_on_it_and_the_row_follows(gw):
    surface = _create(gw)["result"]["surface"]
    gw.emitted.clear()

    applied = gw.apply([{"op": "create", "element": node("lisbon", label="Lisbon")}], 1, surface_id=surface["surface_id"])

    assert applied["result"] == {"revision": 2}
    (patch,) = gw.events("ui.surface.patch")
    assert patch["fallback_text"] == 'Canvas "Trip plan": 1 node. Labels: Lisbon.'
    row = next(m for m in gw.db.get_messages("chat", include_compacted=True) if m.get("display_kind") == "ui_surface")
    assert (row["display_metadata"]["revision"], row["display_metadata"]["fallback_text"]) == (2, patch["fallback_text"])
    assert (row["role"], row["content"]) == ("assistant", "Empty canvas.")  # the row itself is never rewritten


def test_the_agent_finds_the_canvas_the_user_made_and_edits_it(gw):
    gw.advertise()
    _create(gw)
    gw.apply([{"op": "create", "element": node("lisbon", label="Lisbon")}], 1,
             surface_id=gw.store.find_by_name("chat", "canvas_1").surface_id)

    guessed = gw.edit("[]", surface="trip_plan", title="", fallback_text="", tool_call_id=None)
    assert guessed["reason"] == "invalid_title"
    assert "No canvas is named trip_plan" in guessed["error"]
    assert "Canvases in this chat: canvas_1 ('Trip plan', revision 2)." in guessed["error"]

    read = gw.edit("[]", surface="canvas_1", base_revision=2, tool_call_id=None)
    assert read["canvases"] == [{"name": "canvas_1", "title": "Trip plan", "revision": 2}]
    assert [e["id"] for e in read["document"]["elements"]] == ["lisbon"] and read["revision"] == 2

    edited = gw.edit([{"op": "create", "element": node("porto", label="Porto")}], surface="canvas_1", base_revision=2,
                     tool_call_id="call_9")
    assert edited["revision"] == 3 and "error" not in edited
    stored = gw.store.find_by_name("chat", "canvas_1")
    assert [e["id"] for e in stored.payload["document"]["elements"]] == ["lisbon", "porto"]
    # The canvas stays anchored to the row it was created with; the agent's tool row is an ordinary one.
    rows = gw.db.get_messages("chat", include_compacted=True)
    assert [m["id"] for m in rows if m.get("display_kind") == "ui_surface"] == [stored.message_id]
    assert json.loads(next(m for m in rows if m["role"] == "tool")["content"])["revision"] == 3


def test_a_chat_with_no_canvas_says_so(gw):
    refused = gw.edit("[]", surface="plan", title="", fallback_text="", tool_call_id=None)
    assert refused["reason"] == "invalid_title" and refused["error"].endswith("This chat has no canvas yet.")


def test_the_method_is_declared_and_logged_without_content(gw, caplog):
    import logging

    from tui_gateway.contracts.registry import METHODS
    assert "ui.canvas.create" in METHODS and "ui.canvas.create" in server._methods
    with caplog.at_level(logging.INFO, logger="ui_surfaces"):
        _create(gw, title="TITLE-MARKER-3391")
    assert "ui_surface canvas_applied session_id=ui-1" in caplog.text and "reason=created" in caplog.text
    assert "TITLE-MARKER-3391" not in caplog.text


def test_the_fixture_is_what_the_gateway_answers(gw):
    from tests.ui_surfaces.conftest import load
    from tui_gateway.contracts.registry import METHODS
    fixture = load("canvas/create.json")
    params = {key: value for key, value in fixture["request"]["params"].items() if key != "session_id"}
    METHODS["ui.canvas.create"].params.model_validate(fixture["request"]["params"])

    def comparable(envelope):
        return {key: value for key, value in envelope.items()
                if key not in ("surface_id", "message_id", "created_at", "updated_at")}

    got = gw.call("ui.canvas.create", **params)["result"]["surface"]
    assert comparable(got) == comparable(fixture["response"]["result"]["surface"])
    assert set(got) == set(fixture["response"]["result"]["surface"])
    row = next(m for m in gw.db.get_messages("chat", include_compacted=True) if m.get("display_kind"))
    expected = fixture["history_row"]
    assert (row["role"], row["content"], row["display_kind"]) == (
        expected["role"], expected["content"], expected["display_kind"])
    assert {**row["display_metadata"], "surface_id": "-"} == {**expected["display_metadata"], "surface_id": "-"}
    assert gw.call("ui.canvas.create", **params)["result"]["surface"] == got and len(gw.events("ui.surface.snapshot")) == 1
    named = fixture["with_name"]["request"]["params"]
    assert gw.call("ui.canvas.create", title=named["title"], name=named["name"],
                   request_id=named["request_id"])["result"]["surface"]["name"] == fixture["with_name"]["expect"]["name"]
    bad = gw.call("ui.canvas.create", title="", request_id="x")["error"]
    assert bad == fixture["refused_malformed"]["response"]["error"]
