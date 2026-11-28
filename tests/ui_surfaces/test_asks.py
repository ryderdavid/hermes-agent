"""The registry of waiting forms and the wait itself (``ui_surfaces/asks.py``): one per conversation,
first settlement wins, and the wait ends on an answer, a timeout or a stop, promptly."""

import threading
import time

import pytest

from ui_surfaces import asks


@pytest.fixture(autouse=True)
def no_leftover_asks():
    yield
    assert asks._open == {}


def test_one_ask_per_conversation_and_the_first_settlement_wins():
    ask = asks.begin("chat", "ui-1")
    with pytest.raises(asks.AskPending):
        asks.begin("chat", "ui-1")
    other = asks.begin("other", "ui-2")  # another conversation is not held up

    assert asks.find("chat") is ask and asks.find("chat", "s_aaaaaaaaaaaa") is ask  # not stored yet: may be it
    ask.surface_id = "s_aaaaaaaaaaaa"
    assert asks.find("chat", "s_aaaaaaaaaaaa") is ask and asks.find("chat", "s_bbbbbbbbbbbb") is None

    assert asks.settle(ask, "answered", {"action": "submit", "context": {"n": 1}}) is True
    assert asks.settle(ask, "timeout") is False  # too late: the answer stands
    assert (ask.outcome, ask.answer) == ("answered", {"action": "submit", "context": {"n": 1}})
    assert asks.find("chat") is None and ask.event.is_set()
    asks.settle(asks.begin("chat", "ui-1"), "interrupted")  # the slot is free again
    asks.settle(other, "interrupted")


@pytest.mark.parametrize("raw, seconds", [
    (None, 900.0), ("", 900.0), (30, 30.0), ("45", 45.0), (0.2, 0.2), (99999, 3600.0), (3600, 3600.0),
    (0, None), (-5, None), ("soon", None), (True, None), ([], None)])
def test_timeout_argument(raw, seconds):
    assert asks.timeout_seconds(raw) == seconds


def test_the_wait_ends_on_an_answer_a_timeout_or_a_stop():
    answered = asks.begin("chat", "ui-1")
    threading.Timer(0.05, lambda: asks.settle(answered, "answered", {"action": "a", "context": {}})).start()
    started = time.monotonic()
    assert asks.wait(answered, 30, stopped=lambda: False) == "answered"
    assert time.monotonic() - started < 2  # woken by the answer, not by the poll

    timed = asks.begin("chat", "ui-1")
    ticks = []
    assert asks.wait(timed, 0.6, stopped=lambda: False, tick=lambda: ticks.append(1)) == "timeout"
    assert ticks  # the turn's activity tracker is fed while it waits
    asks.settle(timed, "timeout")

    stopped = asks.begin("chat", "ui-1")
    flag = threading.Event()
    threading.Timer(0.05, flag.set).start()
    started = time.monotonic()
    assert asks.wait(stopped, 30, stopped=flag.is_set) == "interrupted"
    assert time.monotonic() - started < 0.05 + 2 * asks.POLL_SECONDS + 0.5  # seen within one poll
    asks.settle(stopped, "interrupted")
    assert asks.POLL_SECONDS <= 0.5


def test_the_contract_serves_the_ask_and_reserves_nothing():
    from pathlib import Path
    doc = (Path(__file__).resolve().parents[2] / "docs" / "ui-surfaces.md").read_text(encoding="utf-8")
    assert "(later)" not in doc and "## 7a. The `ui_ask` tool" in doc
    assert "| `ui.ask` | the `ui_ask` tool (section 7a)" in doc
    for reason in ("timeout", "interrupted", "no_viewer", "ask_pending", "no_actions", "invalid_timeout"):
        assert f"`{reason}`" in doc or f'"{reason}"' in doc, reason
    assert f"default {asks.DEFAULT_TIMEOUT_SECONDS}, at most {asks.MAX_TIMEOUT_SECONDS}" in doc
    assert f"at most every {asks.POLL_SECONDS} seconds" in " ".join(doc.split())
