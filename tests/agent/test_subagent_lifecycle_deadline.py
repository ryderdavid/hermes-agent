"""Attached-worker deadline: at expiry no new step starts, partial work is preserved, and the state stays
"stopping" (CANCEL_REQUESTED) until the child's run actually returns; only then is it EXPIRED."""

import threading
from types import SimpleNamespace

import pytest

from agent import subagent_lifecycle
from agent.subagent_lifecycle import (
    SubagentLaunchRequest, SubagentLifecycleError, SubagentLifecycleService, SubagentState,
)
from tests.waiting import wait_until


class _Child:
    def __init__(self, ident):
        self._subagent_id, self._delegate_role, self._delegate_depth = ident, "leaf", 1
        self.provider, self.model, self.session_id = "test", "test-model", f"{ident}-session"
        self.interrupted = threading.Event()
        self.interrupt_reasons = []

    def interrupt(self, reason=None):
        self.interrupt_reasons.append(reason)
        self.interrupted.set()


@pytest.fixture
def harness(monkeypatch):
    parent = SimpleNamespace(session_id="parent-dl", enabled_toolsets=["file"])
    counter = iter(range(1000))
    children = []
    release = threading.Event()  # gates the child's acknowledgement of the stop (its safe boundary)
    steps = []

    def build(**_k):
        children.append(_Child(f"sa-dl{next(counter)}"))
        return children[-1]

    def run(_index, _goal, child, _parent):
        # Each loop iteration is one step; a step only starts while no stop has been requested.
        for n in range(500):
            if child.interrupted.is_set():
                release.wait(5)
                return {"status": "interrupted", "summary": f"partial: {len(steps)} steps",
                        "api_calls": len(steps), "duration_seconds": 0.1}
            steps.append(n)
            if n == 2 and not harness_state["slow"]:
                return {"status": "completed", "summary": "done", "api_calls": 3, "duration_seconds": 0.01}
            threading.Event().wait(0.01)
        return {"status": "completed", "summary": "ran out", "api_calls": 500, "duration_seconds": 5}

    harness_state = {"slow": True}
    monkeypatch.setattr("tools.delegate_tool._build_child_agent", build)
    monkeypatch.setattr("tools.delegate_tool._run_single_child", run)
    return SimpleNamespace(service=SubagentLifecycleService(lambda: parent), children=children,
                           release=release, steps=steps, state=harness_state)


@pytest.fixture
def deadline_alarm(monkeypatch):
    """Fire the service's registered callback after the test observes the worker state."""
    timers = []

    def capture_timer(_interval, callback, args):
        timers.append(lambda: callback(*args))
        return SimpleNamespace(start=lambda: None, cancel=lambda: None, daemon=True)

    monkeypatch.setattr(subagent_lifecycle, "threading", SimpleNamespace(Timer=capture_timer))
    return lambda: timers[0]()


def test_deadline_expiry_stops_new_steps_and_reports_stopping_until_confirmed(harness, deadline_alarm):
    svc = harness.service
    handle = svc.launch(SubagentLaunchRequest(goal="x", deadline_seconds=0.15))
    wait_until(lambda: harness.steps, what="the attached worker to start")
    deadline_alarm()
    # Deadline fires; the child has not acknowledged yet, so termination is NOT claimed.
    assert harness.children[0].interrupted.wait(2)
    status = svc.status(handle)
    assert status.state is SubagentState.CANCEL_REQUESTED
    assert status.diagnostic and status.diagnostic.startswith("DEADLINE_EXPIRED")
    pending = svc.wait(handle, timeout_seconds=0.1)
    assert pending.completed is False and pending.timed_out is True
    assert svc.result(handle).ready is False
    steps_at_expiry = len(harness.steps)
    harness.release.set()  # child reaches its safe boundary and returns
    terminal = svc.wait(handle, timeout_seconds=10)
    assert terminal.state is SubagentState.EXPIRED and terminal.completed
    assert len(harness.steps) == steps_at_expiry  # no new step after expiry
    result = svc.result(handle)
    assert result.ready and result.terminal_state is SubagentState.EXPIRED
    assert result.error_classification == "DEADLINE_EXPIRED"
    assert result.summary == f"partial: {steps_at_expiry} steps"  # partial work preserved
    dl = result.deadline
    assert dl["expired"] is True and dl["deadline_seconds"] == 0.15
    assert dl["expired_at"] <= dl["stopped_at"] == result.completed_at
    assert svc.status(handle).diagnostic is None
    # Reused existing cooperative cancellation, not a kill.
    assert harness.children[0].interrupt_reasons and "deadline" in harness.children[0].interrupt_reasons[0]


def test_worker_finishing_before_deadline_is_unaffected(harness, deadline_alarm):
    harness.state["slow"] = False
    svc = harness.service
    handle = svc.launch(SubagentLaunchRequest(goal="x", deadline_seconds=5))
    assert svc.wait(handle, timeout_seconds=10).state is SubagentState.SUCCEEDED
    result = svc.result(handle)
    assert result.summary == "done" and result.error_classification is None
    assert result.deadline["expired"] is False and result.deadline["stopped_at"] is None
    assert not harness.children[0].interrupted.is_set()


def test_no_deadline_launch_has_no_deadline_payload(harness):
    harness.state["slow"] = False
    handle = harness.service.launch(SubagentLaunchRequest(goal="x"))
    assert harness.service.wait(handle, timeout_seconds=2).state is SubagentState.SUCCEEDED
    assert harness.service.result(handle).deadline is None


@pytest.mark.parametrize("bad", [0, -1, True, "10", 86_401])
def test_invalid_deadline_rejected(harness, bad):
    with pytest.raises(SubagentLifecycleError, match="deadline_seconds"):
        harness.service.launch(SubagentLaunchRequest(goal="x", deadline_seconds=bad))


# ── Threads projection (attached worker roster + subagent.complete) ─────────────────────────────


@pytest.fixture
def roster(monkeypatch, harness):
    """Register each child's live roster row the way ``_run_single_child`` does, so ``subagent.list``'s
    projection (``_SUBAGENT_SNAPSHOT_FIELDS``) is read from the real registry."""
    from tools import delegate_tool, delegate_tool_registry as reg
    from tools.delegate_tool_child_run import _lifecycle_stop_reason

    inner = delegate_tool._run_single_child
    seen = {}

    def run(index, goal, child, parent):
        reg._register_subagent({"subagent_id": child._subagent_id, "goal": goal, "status": "running",
                                "agent": child, "stop_reason": _lifecycle_stop_reason(child)})
        try:
            return inner(index, goal, child, parent)
        finally:
            seen[child._subagent_id] = snapshot(child._subagent_id)
            reg._unregister_subagent(child._subagent_id, agent=child)

    def snapshot(sid):
        from tui_gateway.contracts.profiles_vault_complete_foreign_subagents import SubagentSnapshot
        from tui_gateway.methods_subagents import _SUBAGENT_SNAPSHOT_FIELDS
        with reg._active_subagents_lock:
            row = dict(reg._active_subagents[sid])
        projected = {k: row.get(k) for k in _SUBAGENT_SNAPSHOT_FIELDS}
        SubagentSnapshot.model_validate({k: v for k, v in projected.items() if v is not None})
        return projected

    monkeypatch.setattr("tools.delegate_tool._run_single_child", run)
    return SimpleNamespace(snapshot=snapshot, final=seen)


def test_expiry_shows_stopping_then_deadline_outcome_in_threads(harness, roster, deadline_alarm):
    handle = harness.service.launch(SubagentLaunchRequest(goal="x", deadline_seconds=0.15))
    wait_until(lambda: harness.steps, what="the attached worker's roster row to be registered")
    deadline_alarm()
    assert harness.children[0].interrupted.wait(2)
    row = roster.snapshot(harness.children[0]._subagent_id)
    # Stopping, not terminal: the row stays running and names the deadline.
    assert row["status"] == "running" and row["stop_reason"] == "deadline_expired"
    harness.release.set()
    assert harness.service.wait(handle, timeout_seconds=10).state is SubagentState.EXPIRED
    assert harness.service.result(handle).deadline["expired"] is True


def test_cancel_shows_cancel_requested_and_expiry_outranks_it(harness, roster, deadline_alarm):
    handle = harness.service.launch(SubagentLaunchRequest(goal="x", deadline_seconds=0.3))
    wait_until(lambda: harness.steps, what="the attached worker to start")
    harness.service.cancel(handle, reason="user stop")
    child = harness.children[0]
    assert roster.snapshot(child._subagent_id)["stop_reason"] == "cancel_requested"
    deadline_alarm()  # Fire the registered deadline while the cancel is still pending.
    assert roster.snapshot(child._subagent_id)["stop_reason"] == "deadline_expired"
    harness.release.set()
    assert harness.service.wait(handle, timeout_seconds=10).state is SubagentState.EXPIRED


def test_complete_event_stop_reason_only_rides_an_interrupted_status():
    from tools.delegate_tool_child_run import _lifecycle_stop_reason
    from tui_gateway.contracts.events import SubagentEventPayload

    child = SimpleNamespace(_lifecycle_stop_reason="deadline_expired")
    assert _lifecycle_stop_reason(child, "interrupted") == "deadline_expired"
    assert _lifecycle_stop_reason(child, "completed") is None  # finished anyway: no false expiry
    assert _lifecycle_stop_reason(SimpleNamespace(), "interrupted") is None
    assert _lifecycle_stop_reason(SimpleNamespace(_lifecycle_stop_reason=object()), None) is None
    SubagentEventPayload.model_validate({"goal": "x", "task_count": 1, "task_index": 0,
                                         "status": "interrupted", "stop_reason": "deadline_expired"})


def test_queued_launch_expiring_before_a_slot_never_starts_work(harness, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    pool = ThreadPoolExecutor(max_workers=1)
    gate = threading.Event()
    pool.submit(gate.wait)  # the only slot is busy until the test releases it
    monkeypatch.setattr("agent.subagent_lifecycle._EXECUTOR", pool)
    try:
        handle = harness.service.launch(SubagentLaunchRequest(goal="x", deadline_seconds=0.05))
        wait_until(lambda: harness.service.status(handle).state is SubagentState.CANCEL_REQUESTED,
                   what="the queued worker's deadline to expire")
        assert harness.service.status(handle).state is SubagentState.CANCEL_REQUESTED
        gate.set()
        terminal = harness.service.wait(handle, timeout_seconds=10)
        assert terminal.state is SubagentState.EXPIRED and terminal.completed
        assert harness.steps == []  # no work step ever ran
        result = harness.service.result(handle)
        assert result.error_classification == "DEADLINE_EXPIRED"
        assert result.error_message == "Deadline expired before the worker started."
        assert result.deadline["expired"] is True
    finally:
        gate.set()
        pool.shutdown(wait=True)
