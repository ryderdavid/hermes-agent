"""Attached-worker handoff seam: a launch's trusted verification contract gates VERIFIED handoff.

Required checks that are missing or fail leave the handoff UNVERIFIED (the worker's own result is still
delivered); optional checks are reported pending and never block or delay it.
"""

import subprocess
import time
from types import SimpleNamespace

import pytest

from agent.subagent_lifecycle import (
    SubagentLaunchRequest, SubagentLifecycleError, SubagentLifecycleService, SubagentState,
)
from agent.verification_evidence import mark_workspace_edited
from agent.verification_stop import build_verify_on_stop_nudge

# Would stall the handoff for ten minutes (and fail) if optional checks were ever run or awaited.
SLOW_FAILING_OPTIONAL = "sleep 600; false"


class _Child:
    def __init__(self, ident):
        self._subagent_id, self._delegate_role, self._delegate_depth = ident, "leaf", 1
        self.provider, self.model, self.session_id = "test", "test-model", f"{ident}-session"

    def interrupt(self, _reason):
        pass


@pytest.fixture(autouse=True)
def _ledger_on(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_VERIFY_ON_STOP", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes-home"))
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)


def _git(project, *args):
    return subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=project, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.ts").write_text("export const a = 1\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    return root


@pytest.fixture
def worker_status():
    return {"status": "completed"}


@pytest.fixture
def service(monkeypatch, worker_status):
    parent = SimpleNamespace(session_id="parent-1", enabled_toolsets=["file"])
    counter = iter(range(1000))
    monkeypatch.setattr("tools.delegate_tool._build_child_agent", lambda **_k: _Child(f"sa-h{next(counter)}"))
    monkeypatch.setattr("tools.delegate_tool._run_single_child", lambda *_a, **_k: {
        "task_index": 0, "status": worker_status["status"], "summary": "worker summary",
        "error": None if worker_status["status"] == "completed" else "boom", "api_calls": 1, "duration_seconds": 0.01,
    })
    return SubagentLifecycleService(lambda: parent)


def _edited(project):
    changed = str(project / "src" / "app.ts")
    mark_workspace_edited(session_id="parent-1", cwd=project, paths=[changed])
    assert build_verify_on_stop_nudge(session_id="parent-1", changed_paths=[changed]) is not None
    return changed


def _run(service, project, **contract):
    contract = {"root": str(project), "revision": _git(project, "rev-parse", "HEAD"), **contract}
    started = time.monotonic()
    handle = service.launch(SubagentLaunchRequest(goal="patch it", handoff_verification=contract))
    assert service.wait(handle, timeout_seconds=60).completed
    return service.result(handle), time.monotonic() - started


def test_required_pass_is_verified_while_optional_pending(service, project):
    changed = _edited(project)
    result, elapsed = _run(service, project, required=["test -f src/app.ts"], optional=[SLOW_FAILING_OPTIONAL])
    assert result.terminal_state is SubagentState.SUCCEEDED and result.summary == "worker summary"
    assert result.handoff["status"] == "VERIFIED", result.handoff
    assert result.handoff["verified_revision"] == _git(project, "rev-parse", "HEAD")
    assert result.handoff["pending_optional"] == [SLOW_FAILING_OPTIONAL]
    assert elapsed < 30  # optional work neither ran nor was awaited
    assert build_verify_on_stop_nudge(session_id="parent-1", changed_paths=[changed]) is None


def test_failed_required_check_blocks_verified_but_keeps_worker_result(service, project):
    changed = _edited(project)
    result, _ = _run(service, project, required=["true", "false"], optional=["true"])
    assert result.terminal_state is SubagentState.SUCCEEDED and result.summary == "worker summary"
    assert result.handoff["status"] == "UNVERIFIED" and "`false`" in result.handoff["reason"]
    assert result.handoff["verified_revision"] is None
    assert build_verify_on_stop_nudge(session_id="parent-1", changed_paths=[changed]) is not None


def test_missing_required_evidence_blocks_verified(service, project):
    """Evidence at a revision other than the named one is missing evidence: the check never runs."""
    changed = _edited(project)
    pinned = _git(project, "rev-parse", "HEAD")
    (project / "src" / "app.ts").write_text("export const a = 2\n", encoding="utf-8")
    _git(project, "commit", "-qam", "drift")
    marker = project / "ran"
    result, _ = _run(service, project, revision=pinned, required=[f"touch {marker}"])
    assert result.handoff["status"] == "UNVERIFIED" and "is not the handoff revision" in result.handoff["reason"]
    assert not marker.exists() and result.summary == "worker summary"
    assert build_verify_on_stop_nudge(session_id="parent-1", changed_paths=[changed]) is not None


def test_wedged_required_check_is_bounded_and_unverified(service, project):
    result, elapsed = _run(service, project, required=["sleep 60"], check_timeout_seconds=1)
    assert result.handoff["status"] == "UNVERIFIED" and elapsed < 30
    assert result.summary == "worker summary"


def test_failed_worker_is_never_verified_and_checks_do_not_run(service, project, worker_status):
    worker_status["status"] = "failed"
    marker = project / "ran"
    result, _ = _run(service, project, required=[f"touch {marker}"])
    assert result.terminal_state is SubagentState.FAILED and result.summary == "worker summary"
    assert result.handoff["status"] == "UNVERIFIED" and not marker.exists()


def test_no_contract_keeps_legacy_result_shape(service):
    handle = service.launch(SubagentLaunchRequest(goal="x"))
    service.wait(handle, timeout_seconds=10)
    assert service.result(handle).handoff is None


@pytest.mark.parametrize("contract, message", [
    ({"revision": "HEAD", "required": ["true"]}, "root"),
    ({"root": "<project>", "required": ["true"]}, "revision"),
    ({"root": "<project>", "revision": "HEAD", "required": []}, "at least one check"),
    ({"root": "<project>", "revision": "HEAD"}, "required"),
    ({"root": "<project>", "revision": "HEAD", "required": "true"}, "required"),
    ({"root": "<project>", "revision": "HEAD", "required": ["true"], "extra": 1}, "Unknown"),
    ({"root": "<project>", "revision": "HEAD", "required": ["true"], "check_timeout_seconds": 0}, "check_timeout"),
])
def test_malformed_contract_refuses_launch(service, project, contract, message):
    contract = {k: (str(project) if v == "<project>" else v) for k, v in contract.items()}
    with pytest.raises(SubagentLifecycleError, match=message):
        service.launch({"goal": "x", "handoff_verification": contract})


def test_model_facing_delegate_schema_cannot_carry_a_contract():
    from tools.delegate_tool import DELEGATE_TASK_SCHEMA
    assert "handoff_verification" not in str(DELEGATE_TASK_SCHEMA)
