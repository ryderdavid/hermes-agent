"""``ui.surface.action`` names the turn its follow-up runs as (docs/ui-surfaces.md section 5): the result's
``turn_id`` is the id that turn's ``message.start`` / ``message.delta`` frames carry, and its ``message.start``
says where the turn came from, so a client matches the reply exactly instead of by time."""

import pytest

from tests.tui_gateway import test_ui_canvas as canvas_tests
from tests.tui_gateway import test_ui_surfaces as surface_tests
from tui_gateway import server
from tui_gateway.stream_segments import SESSION_KEY, TurnSegments

gw = canvas_tests.gw  # the fixture of the canvas tests: its transports keep the frames they are sent
_REAL_EMIT = server._emit  # taken at import, before the fixture replaces it with a recorder


@pytest.fixture
def live(gw, monkeypatch, tmp_path):
    """Real ``prompt.submit``, real turn prologue and the real emitter (which stamps a turn's frames),
    around an agent that streams one delta."""
    runs: list = []

    class _Agent:
        session_id = "chat"
        _cached_system_prompt = ""
        model = "test/model"
        steered: list = []

        def run_conversation(self, prompt, stream_callback=None, **kw):
            runs.append(str(prompt))
            if stream_callback is not None:
                stream_callback("On it.")
            return {"final_response": "On it.", "completed": True, "messages": [{"role": "assistant", "content": "On it."}]}

        def steer(self, text):
            self.steered.append(text)
            return True

    monkeypatch.setattr(server, "_emit", _REAL_EMIT)
    monkeypatch.setattr(server, "make_stream_renderer", lambda cols: None)
    monkeypatch.setattr(server, "render_message", lambda raw, cols: None)
    monkeypatch.setattr(server, "_sync_session_key_after_compress", lambda *a, **kw: None)
    monkeypatch.setattr(server.threading, "Thread", surface_tests._ImmediateThread)
    agent = _Agent()
    gw.sessions["ui-1"].update(agent=agent, image_counter=0, cols=80, slash_worker=None, show_reasoning=False,
                               tool_progress_mode="all", pending_title=None, cwd=str(tmp_path))
    gw.edit()  # a canvas named plan, with elements a and b

    def frames(kind):
        return [f["params"] for f in gw.phone.frames if f.get("method") == "event" and f["params"]["type"] == kind]

    def act(**over):
        surface = gw.store.find_by_name("chat", "plan")
        return gw.call("ui.surface.action", **{
            "surface_id": surface.surface_id, "revision": surface.revision, "action": "ask_about",
            "request_id": "req-1", "context": {"element_id": "a"}, **over})
    return type("Live", (), {"runs": runs, "frames": staticmethod(frames), "act": staticmethod(act), "agent": agent})


def test_the_result_names_the_turn_and_that_turns_frames_carry_the_same_id_and_its_origin(gw, live):
    surface_id = gw.store.find_by_name("chat", "plan").surface_id

    result = live.act()["result"]

    assert set(result) == {"kind", "revision", "turn_id", "queued"}
    assert (result["kind"], result["queued"]) == ("follow_up", False) and len(result["turn_id"]) == 32
    (start,) = live.frames("message.start")
    assert start["payload"] == {"turn_id": result["turn_id"], "origin": {
        "kind": "surface_action", "surface_id": surface_id, "request_id": "req-1", "action": "ask_about"}}
    (delta,) = live.frames("message.delta")
    assert delta["payload"]["turn_id"] == result["turn_id"] and delta["payload"]["text"] == "On it."
    assert len(live.frames("message.complete")) == 1
    for kind in ("message.start", "message.delta"):
        for frame in live.frames(kind):
            server._contracts.check_payload(kind, frame["payload"])


def test_a_retry_with_the_same_request_id_gets_the_same_turn_id_and_no_second_turn(gw, live):
    first = live.act()["result"]
    again = live.act()["result"]
    assert again == first and len(live.runs) == 1 and len(live.frames("message.start")) == 1


def test_a_typed_turn_has_another_id_and_no_origin(gw, live):
    action_turn = live.act()["result"]["turn_id"]
    gw.call("prompt.submit", text="and now something I typed")
    starts = [frame["payload"] for frame in live.frames("message.start")]
    assert len(starts) == 2 and starts[1]["turn_id"] != action_turn and "origin" not in starts[1]


def test_a_follow_up_queued_behind_a_running_turn_already_knows_its_turn_id(gw, live, monkeypatch):
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "queue")
    session = gw.sessions["ui-1"]
    session.update(running=True, inflight_turn={"user": "the running prompt"})

    result = live.act()["result"]

    assert result["queued"] is True and len(result["turn_id"]) == 32
    assert live.frames("message.start") == [] and live.runs == []  # nothing ran yet
    session.update(running=False, inflight_turn=None)
    assert server._drain_queued_prompt("rid", "ui-1", session) is True
    (start,) = live.frames("message.start")
    assert start["payload"]["turn_id"] == result["turn_id"]  # the id it was told, on the turn it waited for
    assert start["payload"]["origin"]["request_id"] == "req-1"
    assert live.frames("message.delta")[0]["payload"]["turn_id"] == result["turn_id"]
    assert live.act()["result"] == result  # and a retry still answers the same


def test_a_follow_up_steered_into_the_running_turn_is_answered_in_that_turn(gw, live, monkeypatch):
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "steer")
    session = gw.sessions["ui-1"]
    running = TurnSegments()
    session.update(running=True, inflight_turn={"user": "the running prompt"})
    session[SESSION_KEY] = running

    result = live.act()["result"]

    assert (result["turn_id"], result["queued"]) == (running.turn_id, False)
    assert len(live.agent.steered) == 1 and live.agent.steered[0].startswith("[surface action]")
    assert live.frames("message.start") == []  # no turn of its own: the running one answers


def test_a_card_action_names_its_turn_too(gw, live):
    from tests.ui_surfaces.conftest import load
    from tools.ui_render_tool import ui_render_tool
    tokens = server._set_session_context("chat", ui_session_id="ui-1")
    try:
        import json
        card = json.loads(ui_render_tool(load("render/valid_follow_up_card.json")["tool_args"]))
    finally:
        server._clear_session_context(tokens)
    result = gw.call("ui.surface.action", surface_id=card["surface_id"], revision=1, action="pick_option",
                     request_id="req-7", context={"option": ["B"]})["result"]
    start = live.frames("message.start")[-1]["payload"]
    assert start["turn_id"] == result["turn_id"] and start["origin"] == {
        "kind": "surface_action", "surface_id": card["surface_id"], "request_id": "req-7", "action": "pick_option"}


def test_the_turn_id_crosses_to_an_isolated_compute_worker():
    from tui_gateway.gateway_text import from_frame, gateway_text, to_frame
    origin = {"kind": "surface_action", "surface_id": "s_aaaaaaaaaaaa", "request_id": "r", "action": "go"}
    wire = to_frame(gateway_text("[surface action]", turn_id="t" * 32, origin=origin))
    back = from_frame("[surface action]", wire)
    assert (back, back.turn_id, back.origin) == ("[surface action]", "t" * 32, origin)
    assert to_frame("typed") is None and from_frame("typed", None) == "typed"
