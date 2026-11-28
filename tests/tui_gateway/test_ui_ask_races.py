"""Two ways a form could end wrong (docs/ui-surfaces.md 7a): a reader that saw it ``waiting`` closing it
after the answer landed, and a failure between storing the form and waiting on it leaving the
conversation's one ask slot taken for good."""

import pytest

from tests.tui_gateway import test_ui_ask as ask_tests
from tui_gateway import server
from ui_surfaces import asks

gw = ask_tests.gw  # the fixture of the ui_ask tests


def test_a_reader_that_saw_the_form_waiting_cannot_flip_an_answer_to_error(gw):
    call = gw.ask()
    stale = gw.waiting()  # what ui.surface.list read, a moment before the answer

    assert gw.answer(stale)["result"]["kind"] == "answer"
    assert call.result()["answered"] is True
    assert asks.find("chat") is None  # the answer took the ask away: the form now looks like an orphan

    closed = server._surface_close_orphan_ask("ui-1", gw.record, stale)

    stored = gw.store.get("chat", stale.surface_id)
    assert (closed.status, stored.status) == ("answered", "answered")
    assert stored.payload["answer"]["action"] == "submit"
    assert [e["status"] for e in gw.events("status")] == ["answered"]  # no second status event either


def test_the_store_changes_a_status_only_from_the_one_the_caller_read(gw):
    call = gw.ask()
    form = gw.waiting()
    gw.answer(form)
    call.result()
    unchanged = gw.store.set_status("chat", form.surface_id, "error", expected="waiting")
    assert unchanged.status == "answered" and unchanged.revision == gw.store.get("chat", form.surface_id).revision


def test_a_form_nobody_waits_on_is_still_closed(gw):
    """The orphan rule itself stands: a waiting surface with no parked call is closed on a read."""
    call = gw.ask()
    form = gw.waiting()
    asks.settle(asks.find("chat"), "interrupted")  # the call is gone without closing its form
    call.thread.join(5)
    stored = gw.store.get("chat", form.surface_id)
    closed = server._surface_close_orphan_ask("ui-1", gw.record, stored) if stored.status == "waiting" else stored
    assert closed.status == "error" and gw.store.get("chat", form.surface_id).status == "error"


@pytest.mark.parametrize("broken", ["_publish_surface_snapshot", "human_input_request"])
def test_a_failure_before_the_wait_frees_the_slot_and_closes_the_form(gw, monkeypatch, broken):
    import tools.human_input_hooks as hooks
    owner, name = (server, broken) if broken == "_publish_surface_snapshot" else (hooks, broken)
    real, calls = getattr(owner, name), []

    def once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the socket went away")
        return real(*args, **kwargs)
    monkeypatch.setattr(owner, name, once)

    from tools.ui_ask_tool import ui_ask_tool
    try:
        gw.tool(ui_ask_tool, ask_tests.FORM)
    except RuntimeError:
        pass

    assert asks.find("chat") is None and asks._open == {}  # the one slot is free again
    (form,) = gw.store.list_for("chat")
    assert form.status == "error"  # and the stored form does not stay waiting
    again = gw.ask(name="second_form")  # a new form can wait: nothing is left pending
    assert gw.waiting().name == "second_form"
    from tools.interrupt import set_interrupt
    set_interrupt(True, again.tid())
    assert again.result()["answered"] is False
