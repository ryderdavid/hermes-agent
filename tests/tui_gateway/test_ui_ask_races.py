"""A way a form could end wrong (docs/ui-surfaces.md 7a): a reader that saw it ``waiting`` closing it after
the answer landed."""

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
