"""``ui_ask`` over the shared JSON-RPC surface (docs/ui-surfaces.md §7a): a form that holds its tool call
until ``ui.surface.action`` answers it, the timeout passes, or the turn or session ends.

Real dispatch, a real SessionDB, the real validator, store and tool; only the socket is replaced. The
tool call runs on its own thread, as it does on an agent's, and the test plays the app.
"""

import json
import threading
import time
from types import SimpleNamespace

import pytest

from hermes_state import SessionDB
from tui_gateway import server
from ui_surfaces import a2ui, asks
from ui_surfaces.store import SurfaceStore

# The fixtures replayed here are catalog version 1 payloads, so this viewer draws version 1 (as the app did
# before catalog 1.1); test_ui_surfaces_catalog_versions.py covers version 1.1 viewers.
SURFACES = {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [a2ui.HERMES_V1_CATALOG_ID]}}}
FORM = {"name": "signup", "title": "Sign up", "fallback_text": "Your name and plan, then Continue.",
        "a2ui": '$/name = ""\n$/plan = ["pro"]\nname = TextField("Name", $/name)\n'
                'plan = ChoicePicker("Plan", "mutuallyExclusive", [{label: "Free", value: "free"}, '
                '{label: "Pro", value: "pro"}], $/plan)\n'
                'go = Button(Text("Continue"), "primary", Event("submit", {name: $/name, plan: $/plan}))\n'
                'root = Card(Column([name, plan, go]))'}
ANSWER = {"name": "Ada", "plan": ["pro"]}


class _Transport:
    def __init__(self) -> None:
        self.frames: list = []

    def write(self, frame) -> bool:
        self.frames.append(frame)
        return True


def _until(condition, seconds: float = 5.0):
    deadline = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.01)
    return value


@pytest.fixture
def gw(monkeypatch, tmp_path):
    """One live session ``ui-1`` on the stored conversation ``chat``, with a phone that draws surfaces."""
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("chat", source="desktop")
    monkeypatch.setattr(server, "_get_db", lambda: db)
    phone = _Transport()
    record = {"session_key": "chat", "history": [], "history_lock": threading.RLock(), "history_version": 0,
              "transport": phone, "agent": None, "running": False, "attached_images": []}
    sessions = {"ui-1": record}
    monkeypatch.setattr(server, "_sessions", sessions)
    emitted: list = []
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None: emitted.append((event, sid, payload)))
    submitted: list = []
    monkeypatch.setitem(server._methods, "prompt.submit", lambda rid, params: submitted.append(params) or {
        "jsonrpc": "2.0", "id": rid, "result": {"status": "streaming"}})
    threads: list = []

    def call(method, *, via=None, **params):
        return server.dispatch({"id": 1, "method": method, "params": {"session_id": "ui-1", **params}},
                               transport=via or phone)

    def advertise(transport=phone, surfaces=SURFACES):
        return server.dispatch({"id": 1, "method": "client.capabilities", "params": {"surfaces": surfaces}},
                               transport=transport)

    def tool(function, args, tool_call_id="call_ask_1"):
        """One tool call inside a turn of ``ui-1``, on the calling thread."""
        from tools.approval_context import reset_current_observability_context, set_current_observability_context
        tokens = server._set_session_context("chat", ui_session_id="ui-1")
        ids = set_current_observability_context(tool_call_id=tool_call_id)
        try:
            return json.loads(function(args))
        finally:
            reset_current_observability_context(ids)
            server._clear_session_context(tokens)

    def ask(args=FORM, **over):
        """Start ``ui_ask`` on a thread of its own; ``.result()`` joins it."""
        from tools.ui_ask_tool import ui_ask_tool
        box: dict = {}
        thread = threading.Thread(target=lambda: box.update(result=tool(ui_ask_tool, {**args, **over})), daemon=True)
        thread.start()
        threads.append(thread)

        def result(seconds: float = 5.0):
            thread.join(seconds)
            assert not thread.is_alive(), "ui_ask is still blocked"
            return box["result"]
        return SimpleNamespace(result=result, thread=thread, tid=lambda: thread.ident)

    def waiting():
        """The form once it is stored and waiting."""
        return _until(lambda: next((s for s in SurfaceStore(db).list_for("chat") if s.status == "waiting"
                                    and asks.find("chat", s.surface_id) is not None
                                    and asks.find("chat").surface_id), None))

    def events(kind):
        return [payload for event, _sid, payload in emitted if event == f"ui.surface.{kind}"]

    def answer(surface, request_id="req-1", context=ANSWER, action="submit", **over):
        return call("ui.surface.action", **{"surface_id": surface.surface_id, "revision": surface.revision,
                                           "action": action, "request_id": request_id, "context": context, **over})

    advertise()
    yield SimpleNamespace(db=db, sessions=sessions, record=record, phone=phone, emitted=emitted, call=call,
                          advertise=advertise, ask=ask, waiting=waiting, events=events, answer=answer, tool=tool,
                          submitted=submitted, store=SurfaceStore(db))
    from tools.interrupt import set_interrupt
    for thread in threads:  # never leave a parked call behind
        if thread.is_alive():
            set_interrupt(True, thread.ident)
            thread.join(5)
        set_interrupt(False, thread.ident)
    assert asks._open == {}
    db.close()


def test_the_capability_and_both_tools_are_served(gw):
    from model_tools import get_tool_definitions
    info = server._session_info(None, gw.record)
    assert {"ui.surfaces", "ui.a2ui", "ui.ask", "ui.canvas"} <= set(info["capabilities"])
    names = {t["function"]["name"] for t in get_tool_definitions(enabled_toolsets=["ui_surfaces"], quiet_mode=True)}
    assert names == {"ui_render", "ui_ask"}
    assert {t["function"]["name"] for t in get_tool_definitions(enabled_toolsets=["file"], quiet_mode=True)}.isdisjoint(
        {"ui_render", "ui_ask"})
    from agent.tool_dispatch_helpers import _NEVER_PARALLEL_TOOLS
    assert "ui_ask" in _NEVER_PARALLEL_TOOLS  # a form holds the turn alone, like clarify


def test_an_answer_ends_the_wait_and_the_surface_keeps_what_was_submitted(gw):
    pending = gw.ask()
    form = gw.waiting()

    # While it waits: a snapshot with status waiting went out, the list names it, the call is parked.
    (snapshot,) = gw.events("snapshot")
    assert (snapshot["surface"]["surface_id"], snapshot["surface"]["status"]) == (form.surface_id, "waiting")
    assert (form.revision, form.actions, form.anchor_tool_call_id) == (1, ("submit",), "call_ask_1")
    listed = gw.call("ui.surface.list")["result"]
    assert listed["open_asks"] == [form.surface_id] and listed["surfaces"][0]["status"] == "waiting"
    assert gw.call("ui.surface.get", surface_id=form.surface_id)["result"]["surface"]["status"] == "waiting"
    assert pending.thread.is_alive()

    answered = gw.answer(form)

    assert answered["result"] == {"kind": "answer", "revision": 2}
    assert pending.result() == {"answered": True, "action": "submit", "context": ANSWER,
                                "surface_id": form.surface_id, "name": "signup"}
    assert gw.submitted == []  # an answer is a tool result, never a hidden turn
    stored = gw.store.get("chat", form.surface_id)
    assert (stored.status, stored.revision) == ("answered", 2)
    assert stored.payload["messages"] == form.payload["messages"]  # the form itself is kept as it was drawn
    assert {k: stored.payload["answer"][k] for k in ("action", "context")} == {"action": "submit", "context": ANSWER}
    assert stored.payload["answer"]["answered_at"].endswith("Z")
    (status,) = gw.events("status")
    assert status == {"surface_id": form.surface_id, "revision": 2, "status": "answered",
                      "answer": stored.payload["answer"]}
    after = gw.call("ui.surface.list")["result"]
    assert after["open_asks"] == [] and after["surfaces"][0]["status"] == "answered"
    assert gw.call("ui.surface.get", surface_id=form.surface_id)["result"]["surface"]["payload"]["answer"][
        "context"] == ANSWER


def test_a_retry_of_the_answering_action_returns_the_first_result_and_changes_nothing(gw):
    pending = gw.ask()
    form = gw.waiting()
    first = gw.answer(form, "req-7")
    pending.result()

    again = gw.answer(form, "req-7", context={"name": "Someone else"})

    assert again["result"] == first["result"] == {"kind": "answer", "revision": 2}
    assert gw.store.get("chat", form.surface_id).payload["answer"]["context"] == ANSWER
    assert len(gw.events("status")) == 1 and gw.submitted == []


def test_an_action_after_the_answer_is_refused(gw):
    pending = gw.ask()
    form = gw.waiting()
    gw.answer(form, "req-1")
    pending.result()

    stale = gw.answer(form, "req-2")  # the revision the app still holds
    late = gw.answer(form, "req-3", revision=2)

    assert stale["error"]["data"] == {"reason": "stale_revision", "revision": 2}
    assert late["error"]["data"] == {"reason": "not_actionable", "status": "answered"}
    assert late["error"]["code"] == 4091 and gw.submitted == []


def test_no_answer_in_time_closes_the_form_as_an_error_with_reason_timeout(gw):
    started = time.monotonic()
    result = gw.ask(timeout_seconds=0.3).result()

    assert time.monotonic() - started < 3
    form = gw.store.find_by_name("chat", "signup")
    assert result["answered"] is False and result["reason"] == "timeout"
    assert "did not answer within 0.3 seconds" in result["message"] and "plain text" in result["message"]
    assert (result["surface_id"], form.status, form.revision) == (form.surface_id, "error", 2)
    assert gw.events("status") == [{"surface_id": form.surface_id, "revision": 2, "status": "error",
                                    "reason": "timeout"}]
    assert gw.call("ui.surface.list")["result"]["open_asks"] == []
    refused = gw.answer(form, revision=2)
    assert refused["error"]["data"] == {"reason": "not_actionable", "status": "error"}


def test_a_stopped_turn_ends_the_wait_promptly_with_reason_interrupted(gw):
    from tools.interrupt import set_interrupt
    pending = gw.ask()
    form = gw.waiting()

    started = time.monotonic()
    set_interrupt(True, pending.tid())  # what AIAgent.interrupt() does to the thread a tool runs on
    result = pending.result()

    assert time.monotonic() - started < 2  # within a poll or two, not at the 900 s timeout
    assert (result["answered"], result["reason"]) == (False, "interrupted")
    assert "stopped before the user answered" in result["message"]
    stored = gw.store.get("chat", form.surface_id)
    assert (stored.status, stored.revision) == ("error", 2)
    assert gw.events("status") == [{"surface_id": form.surface_id, "revision": 2, "status": "error",
                                    "reason": "interrupted"}]
    assert gw.answer(form, revision=2)["error"]["data"]["reason"] == "not_actionable"


def test_session_teardown_ends_the_wait_and_closes_the_form(gw):
    pending = gw.ask()
    form = gw.waiting()

    started = time.monotonic()
    server._pop_session_by_id("ui-1")  # the ownership claim every close path starts with
    result = pending.result()

    assert time.monotonic() - started < 2
    assert (result["answered"], result["reason"]) == (False, "interrupted")
    assert gw.store.get("chat", form.surface_id).status == "error"  # stored although the session is gone
    assert gw.events("status")[-1]["reason"] == "interrupted"


def test_a_client_that_reconnects_finds_the_form_and_can_answer_it(gw):
    pending = gw.ask()
    form = gw.waiting()

    tablet = _Transport()  # a new connection: it has seen none of the events
    gw.advertise(tablet)
    listed = gw.call("ui.surface.list", via=tablet)["result"]
    assert listed["open_asks"] == [form.surface_id]
    envelope = gw.call("ui.surface.get", via=tablet, surface_id=listed["open_asks"][0])["result"]["surface"]
    assert envelope["status"] == "waiting" and envelope["actions"] == ["submit"]
    assert "message_id" not in envelope  # the tool call has not returned, so its transcript row is not there yet

    answered = gw.call("ui.surface.action", via=tablet, surface_id=form.surface_id, revision=envelope["revision"],
                       action="submit", request_id="req-tablet", context=ANSWER)

    assert answered["result"]["kind"] == "answer" and pending.result()["answered"] is True


def test_a_second_ask_while_one_waits_is_refused_and_so_is_redrawing_the_waiting_form(gw):
    from tools.ui_ask_tool import ui_ask_tool
    from tools.ui_render_tool import ui_render_tool
    pending = gw.ask()
    form = gw.waiting()

    second = gw.tool(ui_ask_tool, {**FORM, "name": "another_form"}, "call_ask_2")
    redraw = gw.tool(ui_render_tool, FORM, "call_draw_1")

    assert second["reason"] == "ask_pending" and "Only one ui_ask can wait at a time" in second["error"]
    assert redraw["reason"] == "ask_pending"
    assert [s.name for s in gw.store.list_for("chat")] == ["signup"]  # nothing was stored for the refused calls
    assert gw.store.get("chat", form.surface_id).revision == 1 and pending.thread.is_alive()
    gw.answer(form)
    pending.result()

    # Once it is over the slot is free: the same name asks again, as the surface's next revision.
    again = gw.ask(timeout_seconds=0.2).result()
    assert again["reason"] == "timeout" and gw.store.get("chat", form.surface_id).revision == 4


def test_with_no_viewer_that_can_draw_it_does_not_block_and_stores_nothing(gw):
    gw.advertise(surfaces=None)  # the phone withdrew: nobody attached can draw

    started = time.monotonic()
    result = gw.ask().result()

    assert time.monotonic() - started < 2
    assert result == {"answered": False, "reason": "no_viewer", "message": result["message"]}
    assert "Ask the question in plain text instead" in result["message"]
    assert gw.store.list_for("chat") == [] and gw.events("snapshot") == [] and asks.find("chat") is None


def test_a_background_thread_cannot_ask(gw):
    from agent.delegation_context import delegated_child_context
    from tools.ui_ask_tool import ui_ask_tool
    from tools.ui_render_tool import ui_render_tool

    with delegated_child_context("chat"):  # what a delegate_task child runs under
        asked, drawn = gw.tool(ui_ask_tool, FORM), gw.tool(ui_render_tool, FORM)

    # A thread draws only to a card its parent granted (1efd7634d9); this one has no grant. It never asks.
    assert "a background thread has none" in asked["error"]
    assert "may only publish to its assigned card" in drawn["error"]
    assert gw.store.list_for("chat") == [] and asks.find("chat") is None


@pytest.mark.parametrize("over, reason", [
    ({"a2ui": 'root = Card(Text("Nothing to press"))'}, "no_actions"),
    ({"timeout_seconds": 0}, "invalid_timeout"),
    ({"timeout_seconds": "soon"}, "invalid_timeout"),
    ({"fallback_text": ""}, "missing_fallback"),
    ({"a2ui": 'root = Heatmap([1])'}, "unknown_component"),
])
def test_a_refused_ask_blocks_nothing_and_leaves_the_slot_free(gw, over, reason):
    from tools.ui_ask_tool import ui_ask_tool

    refused = gw.tool(ui_ask_tool, {**FORM, **over})

    assert refused["reason"] == reason and refused["error"]
    assert gw.store.list_for("chat") == [] and asks.find("chat") is None and gw.emitted == []


def test_a_waiting_surface_nobody_is_parked_on_is_closed_on_the_next_read_or_action(gw):
    """After a gateway restart the stored status still says ``waiting`` but no call is parked on it."""
    from ui_surfaces import service
    from ui_surfaces.capabilities import ViewerSupport
    left = service.render(gw.db, "chat", FORM, ViewerSupport(True, (a2ui.HERMES_CATALOG_ID,)), status="waiting").surface
    assert left.status == "waiting" and asks.find("chat") is None

    refused = gw.answer(left)

    assert refused["error"]["data"] == {"reason": "not_actionable", "status": "error"}
    assert gw.store.get("chat", left.surface_id).status == "error"
    assert gw.events("status") == [{"surface_id": left.surface_id, "revision": 2, "status": "error",
                                    "reason": "interrupted"}]
    assert gw.call("ui.surface.list")["result"]["open_asks"] == []

    again = service.render(gw.db, "chat", {**FORM, "name": "other"}, ViewerSupport(True, (a2ui.HERMES_CATALOG_ID,)),
                           status="waiting").surface
    listed = gw.call("ui.surface.list")["result"]  # a read closes it too
    assert listed["open_asks"] == [] and gw.store.get("chat", again.surface_id).status == "error"


def test_an_answer_that_meets_the_timeout_wins_and_every_party_agrees(gw):
    """The timeout and the answer settle under one lock. Here the answer holds it while the wait runs out:
    the parked call then finds the form answered, and returns the answer, not a timeout."""
    with server._surface_lock("chat"):
        pending = gw.ask(timeout_seconds=0.2)
        form = gw.waiting()
        deadline = time.monotonic() + 0.6  # well past the timeout: the call is now waiting for this lock
        _until(lambda: time.monotonic() > deadline)
        assert pending.thread.is_alive() and gw.store.get("chat", form.surface_id).status == "waiting"
        response = gw.answer(form)

    result = pending.result()
    stored = gw.store.get("chat", form.surface_id)
    assert (response["result"], result["answered"], result["context"]) == ({"kind": "answer", "revision": 2}, True, ANSWER)
    assert (stored.status, stored.revision) == ("answered", 2) and len(gw.events("status")) == 1


def test_the_ask_fixtures_say_what_the_gateway_does(gw):
    """``tests/fixtures/ui_surfaces/ask/`` is what a client is coded against: same shapes, same texts,
    with the fixture's own ids and times."""
    from tests.ui_surfaces.conftest import load
    from tools.ui_ask_tool import ui_ask_tool
    golden = load("ask/answered.json")
    pending = gw.ask(golden["tool_args"])
    form = gw.waiting()
    second = gw.tool(ui_ask_tool, {**FORM, "name": "another_form"}, "call_ask_2")
    assert second == load("ask/not_shown.json")["ask_pending"]["tool_result"]
    assert form.payload["messages"][0]["createSurface"]["components"] == golden["envelope"]["payload"]["messages"][
        0]["createSurface"]["components"]
    assert set(gw.call("ui.surface.list")["result"]) == set(golden["list_while_waiting"])

    response = gw.answer(form, context=golden["request"]["params"]["context"])
    result = pending.result()

    def same_but_for_ids(ours: dict, theirs: dict, *volatile) -> bool:
        return {k: v for k, v in ours.items() if k not in volatile} == {
            k: v for k, v in theirs.items() if k not in volatile}
    assert response["result"] == golden["response"]["result"]
    assert same_but_for_ids(result, golden["tool_result"], "surface_id")
    (status,) = gw.events("status")
    theirs = golden["events"][1]["params"]["payload"]
    assert same_but_for_ids(status, theirs, "surface_id", "answer")
    assert same_but_for_ids(status["answer"], theirs["answer"], "answered_at")
    got = gw.call("ui.surface.get", surface_id=form.surface_id)["result"]["surface"]
    assert set(got["payload"]) == set(golden["get_result"]["surface"]["payload"]) == {"messages", "answer"}

    for reason in ("timeout", "interrupted"):
        golden = load(f"ask/{reason}.json")
        pending = gw.ask(name=f"form_{reason}", timeout_seconds=0.2 if reason == "timeout" else 900)
        form = gw.waiting() if reason == "interrupted" else None
        if form is not None:
            from tools.interrupt import set_interrupt
            set_interrupt(True, pending.tid())
        result = pending.result()
        assert (result["answered"], result["reason"]) == (False, reason)
        assert set(result) == set(golden["tool_result"])
        if reason == "interrupted":
            assert result["message"] == golden["tool_result"]["message"]
        assert same_but_for_ids(gw.events("status")[-1], golden["events"][1]["params"]["payload"], "surface_id")
        closed = gw.store.find_by_name("chat", f"form_{reason}")
        late = gw.answer(closed, f"late-{reason}", revision=2)
        assert late["error"] == golden["late_action"]["response"]["error"]

    gw.advertise(surfaces=None)
    assert gw.ask().result() == load("ask/not_shown.json")["no_viewer"]["tool_result"]
