"""The surface locks are per conversation, and none is held while a follow-up is submitted
(docs/ui-surfaces.md section 5): one chat cannot hold up another, and a submit that waits on the turn it
interrupts cannot deadlock the form that turn is parked on."""

import threading
from types import SimpleNamespace

import pytest

from tests.tui_gateway import test_ui_surfaces as surface_tests
from tests.waiting import wait_until
from tui_gateway import server
from ui_surfaces import a2ui, service
from ui_surfaces.locks import conversation_lock

gw = surface_tests.gw  # the fixture of the card tests


@pytest.fixture
def slow_submit(gw, monkeypatch):
    """``prompt.submit`` that blocks for session ``ui-1`` until released, and records every call."""
    entered, release, calls = threading.Event(), threading.Event(), []

    def submit(rid, params):
        calls.append(params["session_id"])
        if params["session_id"] == "ui-1":
            entered.set()
            assert release.wait(10)
        return {"jsonrpc": "2.0", "id": rid, "result": {"status": "streaming"}}
    monkeypatch.setitem(server._methods, "prompt.submit", submit)
    yield SimpleNamespace(entered=entered, release=release, calls=calls)
    release.set()


def _act(gw, card, session_id="ui-1", request_id="req-1"):
    return gw.call("ui.surface.action", session_id=session_id, surface_id=card["surface_id"], revision=1,
                   action="pick_option", request_id=request_id, context={"option": ["B"]})


def _in_thread(fn):
    box: dict = {}
    thread = threading.Thread(target=lambda: box.update(result=fn()), daemon=True)
    thread.start()
    return thread, box


def test_no_lock_is_held_while_a_follow_up_is_submitted_and_another_chat_is_not_held_up(gw, slow_submit):
    mine, theirs = gw.render(), gw.render(session_id="ui-2", tool_call_id="call_2")
    blocked, box = _in_thread(lambda: _act(gw, mine))
    assert slow_submit.entered.wait(5)  # ui-1's follow-up is inside prompt.submit now

    # Its own conversation's lock is free: a form's timeout or stop in this chat could take it.
    free: list = []

    def take_and_give_back():
        lock = server._surface_lock("chat")
        free.append(lock.acquire(blocking=False))
        if free[-1]:
            lock.release()
    probe = threading.Thread(target=take_and_give_back)
    probe.start()
    probe.join(5)
    assert free == [True]
    # Another chat's action goes straight through, and so does a read of this chat.
    assert _act(gw, theirs, session_id="ui-2", request_id="req-2")["result"]["kind"] == "follow_up"
    assert gw.call("ui.surface.get", surface_id=mine["surface_id"])["result"]["surface"]["revision"] == 1

    slow_submit.release.set()
    blocked.join(5)
    assert box["result"]["result"]["kind"] == "follow_up" and slow_submit.calls == ["ui-1", "ui-2"]


def test_a_retry_that_arrives_during_the_submit_waits_for_the_first_outcome(gw, slow_submit):
    card = gw.render()
    first, first_box = _in_thread(lambda: _act(gw, card))
    assert slow_submit.entered.wait(5)
    retry, retry_box = _in_thread(lambda: _act(gw, card))
    wait_until(lambda: ("chat", "req-1") in server._surface_inflight)
    assert retry.is_alive() and slow_submit.calls == ["ui-1"]  # it waits; it does not submit a second turn

    slow_submit.release.set()
    first.join(5)
    retry.join(5)

    assert retry_box["result"]["result"] == first_box["result"]["result"]  # the same turn id included
    assert slow_submit.calls == ["ui-1"] and server._surface_inflight == {}


def test_a_refused_submit_leaves_nothing_in_flight_and_the_id_can_be_retried(gw, monkeypatch):
    card = gw.render()
    answers = [{"error": {"code": 5035, "message": "backend is retiring"}}, {"result": {"status": "streaming"}}]
    monkeypatch.setitem(server._methods, "prompt.submit", lambda rid, params: {"jsonrpc": "2.0", "id": rid, **answers.pop(0)})
    assert _act(gw, card)["error"]["data"] == {"reason": "busy"}
    assert server._surface_inflight == {} and gw.store.find_action("chat", "req-1") is None
    assert _act(gw, card)["result"]["kind"] == "follow_up"


def test_render_and_canvas_locks_are_per_conversation():
    assert conversation_lock("render", "chat") is conversation_lock("render", "chat")
    held = conversation_lock("render", "chat")
    assert conversation_lock("render", "other") is not held and conversation_lock("canvas", "chat") is not held
    with held:
        got: list = []

        def take_and_give_back():
            lock = conversation_lock("render", "other")
            got.append(lock.acquire(timeout=2))
            if got[-1]:
                lock.release()
        other = threading.Thread(target=take_and_give_back)
        other.start()
        other.join(5)
        assert got == [True]  # another conversation renders while this one is busy compiling


def test_one_chats_slow_compile_does_not_block_another_chats_render(gw, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    real = a2ui.compile_surface

    def compile_surface(source, **kwargs):
        if "SLOW" in source:
            entered.set()
            assert release.wait(10)
        return real(source, **kwargs)
    monkeypatch.setattr(service.a2ui, "compile_surface", compile_surface)
    gw.advertise()
    slow, box = _in_thread(lambda: gw.render({**surface_tests.CARD, "name": "slow", "a2ui": 'root = Text("SLOW")'}))
    assert entered.wait(5)

    quick = gw.render({**surface_tests.CARD, "name": "quick", "a2ui": 'root = Text("quick")'}, session_id="ui-2",
                      tool_call_id="call_2")

    assert quick.get("revision") == 1 and slow.is_alive()
    release.set()
    slow.join(5)
    assert box["result"]["revision"] == 1
