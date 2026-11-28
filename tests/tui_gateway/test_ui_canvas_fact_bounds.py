"""Reading what cards point at is bounded (docs/ui-surfaces.md C7): no read on an edit, failures remembered,
at most 50 refs and 10 ``bd`` processes a pass, and a timer that survives an error."""

import json
import threading
from types import SimpleNamespace

import pytest

from tests.tui_gateway import test_ui_canvas as canvas_tests
from tests.waiting import wait_until
from tui_gateway import server
from ui_surfaces import canvas_facts

gw, card, node = canvas_tests.gw, canvas_tests.card, canvas_tests.node


@pytest.fixture
def bd(monkeypatch):
    """``bd`` replaced by a counter that knows no issue."""
    calls: list = []

    def run(argv, **kwargs):
        calls.append(argv[2])
        return SimpleNamespace(returncode=1, stdout="")
    monkeypatch.setattr(canvas_facts.read_bead, "__kwdefaults__", {"run": run, "command": lambda: "/opt/bin/bd", "budget": None})
    return calls


def _beads(count: int) -> list:
    return [{"op": "create", "element": card(f"b{n}", "bead", f"hermes-{n}")} for n in range(count)]


def test_an_edit_a_move_and_a_hint_read_no_facts(gw, bd, monkeypatch):
    read: list = []
    real = server._canvas_facts
    monkeypatch.setattr(server, "_canvas_facts", lambda *a, **kw: read.append(1) or real(*a, **kw))
    gw.edit(_beads(3))  # creating the canvas reads them once, for its snapshot
    created, processes = len(read), len(bd)
    surface_id = gw.store.find_by_name("chat", "plan").surface_id

    gw.apply([{"op": "update", "id": "b0", "patch": {"x": 40}}], 1)
    gw.apply([{"op": "select", "ids": ["b0"]}, {"op": "set_viewport", "x": 0, "y": 0, "zoom": 1}], 2)
    gw.edit([{"op": "create", "element": node("n")}], base_revision=2, tool_call_id="call_2")

    assert (created, len(read), len(bd)) == (1, 1, processes)
    assert gw.call("ui.surface.get", surface_id=surface_id)["result"]["surface"]["payload"]["facts"].keys() == {"b0", "b1", "b2"}
    assert len(read) == 2  # a read does read them


def test_a_card_that_cannot_be_read_is_not_tried_again_inside_the_failure_window(gw, bd):
    gw.edit(_beads(3))
    surface_id = gw.store.find_by_name("chat", "plan").surface_id
    assert len(bd) == 3
    for _ in range(5):
        facts = gw.call("ui.surface.get", surface_id=surface_id)["result"]["surface"]["payload"]["facts"]
    assert len(bd) == 3 and all(fact == {"stale": True, "status": "unknown"} for fact in facts.values())
    server._canvas_book()._failed.clear()  # the window has passed
    gw.call("ui.surface.get", surface_id=surface_id)
    assert len(bd) == 6


def test_one_pass_starts_at_most_ten_bd_processes_and_reads_at_most_fifty_refs(gw, bd):
    gw.edit(_beads(60))
    surface_id = gw.store.find_by_name("chat", "plan").surface_id
    assert len(bd) == canvas_facts.MAX_BEAD_PROCESSES_PER_PASS == 10  # 60 unreadable cards, ten processes

    facts = gw.call("ui.surface.get", surface_id=surface_id)["result"]["surface"]["payload"]["facts"]

    assert len(bd) == 20  # the next pass moves on to ten more, not the same ten
    assert len(facts) == 60
    limited = [key for key, fact in facts.items() if fact.get("reason") == "card_limit"]
    assert limited == [f"b{n}" for n in range(50, 60)] and canvas_facts.MAX_REFS_PER_PASS == 50
    assert all(facts[key] == {"stale": True, "status": "unknown", "reason": "card_limit"} for key in limited)


def test_a_reader_error_is_logged_without_its_message(caplog):
    import logging
    document = {"elements": [{"id": "f", "kind": "card", "label": "", "ref": {"kind": "artifact", "id": "x"}}]}

    def broken(ref):
        raise OSError("/Users/someone/secret/path/report.md")
    with caplog.at_level(logging.DEBUG, logger="ui_surfaces"):
        facts = canvas_facts.resolve(document, {"artifact": broken}, canvas_facts.FactBook(), "chat")
    assert facts == {"f": {"stale": True, "status": "unknown"}}
    assert "canvas fact reader failed kind=artifact error=OSError" in caplog.text
    assert "secret" not in caplog.text and all(record.exc_info is None for record in caplog.records)


def test_the_timer_survives_an_error_and_a_dead_timer_is_replaced(gw, monkeypatch):
    monkeypatch.setattr(server, "CANVAS_REFRESH_SECONDS", 3600)
    gw.edit([{"op": "create", "element": card("f", "artifact", "report.md")}])
    surface_id = gw.store.find_by_name("chat", "plan").surface_id
    passes: list = []

    def refresh(*args, **kwargs):
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("one bad pass")
        return 0
    monkeypatch.setattr(server, "_canvas_refresh", refresh)
    gw.call("ui.canvas.watch", surface_id=surface_id)
    first = server._canvas_state["ticker"]
    server._canvas_wake.set()
    wait_until(lambda: len(passes) >= 1)
    server._canvas_wake.set()
    wait_until(lambda: len(passes) >= 2)
    assert first.is_alive() and server._canvas_state["ticker"] is first  # the error did not end it

    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    server._canvas_state["ticker"] = dead  # a timer thread that died without giving its slot back
    server._canvas_ensure_ticker()
    assert server._canvas_state["ticker"] is not dead and server._canvas_state["ticker"].is_alive()


def test_a_pass_starts_with_a_different_canvas_each_time(gw, monkeypatch):
    monkeypatch.setattr(server, "CANVAS_REFRESH_SECONDS", 3600)
    order: list = []
    monkeypatch.setattr(server, "_canvas_push_facts", lambda sid, surface_id, only=(), budget=None: order.append(sid))
    monkeypatch.setattr(server, "_canvas_watched", lambda sid=None: [("ui-1", "s_a"), ("ui-2", "s_b"), ("ui-3", "s_c")])
    for _ in range(3):
        server._canvas_refresh()
    firsts = order[0::3]
    assert sorted(firsts) == ["ui-1", "ui-2", "ui-3"] and len(set(json.dumps(order[n:n + 3]) for n in (0, 3, 6))) == 3
