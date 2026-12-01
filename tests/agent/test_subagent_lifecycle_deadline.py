"""Attached-worker deadline: at expiry no new step starts, partial work is preserved, and the state stays
"stopping" (CANCEL_REQUESTED) until the child's run actually returns; only then is it EXPIRED."""

import threading
from types import SimpleNamespace

import pytest

from agent.subagent_lifecycle import (
    SubagentLaunchRequest, SubagentLifecycleError, SubagentLifecycleService, SubagentState,
)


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


def test_deadline_expiry_stops_new_steps_and_reports_stopping_until_confirmed(harness):
    svc = harness.service
    handle = svc.launch(SubagentLaunchRequest(goal="x", deadline_seconds=0.15))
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
    terminal = svc.wait(handle, timeout_seconds=2)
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


def test_worker_finishing_before_deadline_is_unaffected(harness):
    harness.state["slow"] = False
    svc = harness.service
    handle = svc.launch(SubagentLaunchRequest(goal="x", deadline_seconds=5))
    assert svc.wait(handle, timeout_seconds=2).state is SubagentState.SUCCEEDED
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
