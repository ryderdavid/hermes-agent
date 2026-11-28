"""Two smaller rules (docs/ui-surfaces.md sections 5 and 8): a request id reused across kinds of call never
answers one with the other's record, and an answered form's payload stays inside the payload limit."""

import json

from tests.tui_gateway import test_ui_ask as ask_tests
from tests.tui_gateway import test_ui_canvas as canvas_tests
from tui_gateway import server
from ui_surfaces import limits
from ui_surfaces.envelope import payload_bytes
from ui_surfaces.service import ANSWER_RESERVE_BYTES

gw = canvas_tests.gw  # the fixture of the canvas tests
asking = ask_tests.gw  # the fixture of the ui_ask tests


def test_an_action_that_reuses_a_canvas_batchs_request_id_gets_an_action_result(gw, monkeypatch):
    monkeypatch.setitem(server._methods, "prompt.submit", lambda rid, params: {
        "jsonrpc": "2.0", "id": rid, "result": {"status": "streaming"}})
    gw.edit()
    surface = gw.store.find_by_name("chat", "plan")
    assert gw.apply([{"op": "update", "id": "a", "patch": {"x": 5}}], 1, request_id="one-id")["result"] == {"revision": 2}
    made = gw.call("ui.canvas.create", title="Second", request_id="one-id")["result"]["surface"]

    acted = gw.call("ui.surface.action", surface_id=surface.surface_id, revision=2, action="ask_about",
                    request_id="one-id", context={"element_id": "a"})["result"]

    assert acted["kind"] == "follow_up" and set(acted) == {"kind", "revision", "turn_id", "queued"}
    # Each kind still answers its own retry with its own record.
    assert gw.apply([{"op": "update", "id": "a", "patch": {"x": 9}}], 1, request_id="one-id")["result"] == {"revision": 2}
    assert gw.call("ui.canvas.create", title="Second", request_id="one-id")["result"]["surface"]["surface_id"] == made["surface_id"]
    assert gw.call("ui.surface.action", surface_id=surface.surface_id, revision=2, action="ask_about",
                   request_id="one-id", context={"element_id": "a"})["result"] == acted


def test_a_form_leaves_room_for_its_answer_and_the_answered_payload_fits(asking):
    from tools.ui_ask_tool import ui_ask_tool
    filler = "x" * (limits.MAX_PAYLOAD_BYTES - ANSWER_RESERVE_BYTES + 1)
    too_big = asking.tool(ui_ask_tool, {**ask_tests.FORM, "name": "big", "data": json.dumps({"filler": filler})})
    assert too_big["reason"] == "too_large"  # it would fit as a card, but not once it holds an answer

    room = limits.MAX_PAYLOAD_BYTES - ANSWER_RESERVE_BYTES - 2048
    call = asking.ask(name="fits", data=json.dumps({"filler": "x" * room}))
    form = asking.waiting()
    most = {"note": "y" * (limits.MAX_ACTION_CONTEXT_BYTES - 16)}
    assert asking.answer(form, context=most)["result"]["kind"] == "answer"
    assert call.result()["answered"] is True
    stored = asking.store.get("chat", form.surface_id)
    assert stored.status == "answered" and payload_bytes(stored.payload) <= limits.MAX_PAYLOAD_BYTES
