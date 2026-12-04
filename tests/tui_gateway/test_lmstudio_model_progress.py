"""The TUI gateway turn relays LM Studio preparation progress and ends with its timings
(hermes-agent-0ee.7): ``model.progress`` frames during the turn, ``timings`` on message.complete."""

import contextlib
from types import SimpleNamespace

import tui_gateway.server as srv
from agent import lmstudio_progress as lp


def _cold_lmstudio_turn(agent):
    """What the agent's hooks do on a cold LM Studio call (agent/lmstudio_progress.py)."""
    turn = lp.current_turn(agent)
    turn.throttle.start(lp.PHASE_LOAD, "Tiny 3B")
    turn.throttle.update(lp.PHASE_LOAD, 0.5, "Tiny 3B", force=True)
    turn.throttle.end(lp.PHASE_LOAD, "Tiny 3B")
    turn.record_load(4.25)
    turn.calls += 1
    turn.throttle.start(lp.PHASE_READ, "Tiny 3B")
    turn.read_seconds = 1.5
    turn.throttle.end(lp.PHASE_READ, "Tiny 3B")
    turn.output_tokens, turn.generation_seconds = 48, 2.0


def _run_turn(monkeypatch, run_conversation):
    frames = []
    # Every frame goes through the contract check, as on the wire.
    monkeypatch.setattr(srv, "_emit", lambda event, sid, payload=None: frames.append(
        srv._event_frame(event, sid, payload)["params"]))
    monkeypatch.setattr(srv, "_load_interim_assistant_messages", lambda: False)
    monkeypatch.setattr(srv, "_start_usage_ticker", lambda _sid, _agent: (
        SimpleNamespace(set=lambda: None), SimpleNamespace(join=lambda: None)))
    monkeypatch.setattr(srv, "_get_usage", lambda _agent: {})
    monkeypatch.setattr(srv, "render_message", lambda _text, _cols: None)
    monkeypatch.setattr(srv, "_clear_inflight_turn", lambda _session: None)
    agent = SimpleNamespace(_session_title_hint="Chat")
    agent.run_conversation = lambda _message, **_kw: run_conversation(agent)
    session = {"pending_title": None, "session_key": "k", "history_lock": contextlib.nullcontext(), "agent": agent}
    st = srv._TurnRun(agent=agent, one_turn_restore=None, terminal_callback=None, receipt_committed=True)
    srv._invoke_agent("sid", session, st, "ping", "ping", None, [], None, None)
    payload, _, _ = srv._complete_turn_payload(session, st, None, 80)
    complete = srv._event_frame("message.complete", "sid", payload)["params"]["payload"]
    return [f["payload"] for f in frames if f["type"] == "model.progress"], complete


def test_cold_turn_streams_load_then_read_and_completes_with_timings(monkeypatch):
    def run(agent):
        _cold_lmstudio_turn(agent)
        return {"final_response": "Hello"}

    progress, complete = _run_turn(monkeypatch, run)
    assert [(p["phase"], p["progress"]) for p in progress] == [
        ("load", 0.0), ("load", 0.5), ("load", 1.0), ("read", 0.0), ("read", 1.0)]
    assert {p["session_id"] for p in progress} == {"sid"} and {p["model"] for p in progress} == {"Tiny 3B"}
    assert complete["timings"] == {"load_seconds": 4.25, "read_seconds": 1.5, "tokens_per_second": 24.0,
                                   "cold_start": True}


def test_a_turn_on_another_provider_has_no_progress_and_no_timings(monkeypatch):
    progress, complete = _run_turn(monkeypatch, lambda _agent: {"final_response": "Hello"})
    assert progress == []
    assert "timings" not in complete
