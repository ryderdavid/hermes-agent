"""Revision-bound handoff gate: required checks block the turn-end handoff seam
(verify-on-stop guard), optional checks never do."""

import json
import subprocess

import pytest

from agent.verification_evidence import mark_workspace_edited
from agent.verification_stop import build_verify_on_stop_nudge
from agent.verify.handoff import HandoffContract, gate_handoff

# Would hang the gate (and fail) if optional checks were ever run or awaited.
SLOW_FAILING_OPTIONAL = "sleep 600; false"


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
    (root / "package.json").write_text(json.dumps({"scripts": {"test": "vitest"}}), encoding="utf-8")
    (root / "src" / "app.ts").write_text("export const a = 1\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    return root


def _edited(project):
    changed = str(project / "src" / "app.ts")
    mark_workspace_edited(session_id="s1", cwd=project, paths=[changed])
    assert build_verify_on_stop_nudge(session_id="s1", changed_paths=[changed]) is not None
    return changed


def test_required_pass_hands_off_while_optional_pending(project):
    changed = _edited(project)
    head = _git(project, "rev-parse", "HEAD")
    decision = gate_handoff(project, HandoffContract(
        revision=head, required=("test -f src/app.ts",), optional=(SLOW_FAILING_OPTIONAL,),
    ), session_id="s1", phase_timeout=30)

    assert decision.allowed, decision.reason
    assert decision.revision == head
    assert decision.pending_optional == (SLOW_FAILING_OPTIONAL,)
    assert decision.required is not None
    assert [p.command for p in decision.required.phases] == ["test -f src/app.ts"]
    assert build_verify_on_stop_nudge(session_id="s1", changed_paths=[changed]) is None


def test_failed_required_check_blocks_handoff(project):
    changed = _edited(project)
    head = _git(project, "rev-parse", "HEAD")
    decision = gate_handoff(project, HandoffContract(
        revision=head, required=("true", "false"), optional=("true",),
    ), session_id="s1", phase_timeout=30)

    assert not decision.allowed
    assert "`false`" in decision.reason
    nudge = build_verify_on_stop_nudge(session_id="s1", changed_paths=[changed])
    assert nudge is not None and "required check failed" in nudge


@pytest.mark.parametrize("drift", ["new_commit", "dirty_tree"])
def test_evidence_not_at_exact_revision_blocks_without_running(project, drift):
    changed = _edited(project)
    pinned = _git(project, "rev-parse", "HEAD")
    (project / "src" / "app.ts").write_text("export const a = 2\n", encoding="utf-8")
    if drift == "new_commit":
        _git(project, "commit", "-qam", "drift")
    marker = project / "ran"
    decision = gate_handoff(project, HandoffContract(
        revision=pinned, required=(f"touch {marker}",),
    ), session_id="s1", phase_timeout=30)

    assert not decision.allowed
    assert decision.required is None and not marker.exists()
    assert build_verify_on_stop_nudge(session_id="s1", changed_paths=[changed]) is not None


def test_check_that_rewrites_tracked_files_invalidates_its_evidence(project):
    changed = _edited(project)
    head = _git(project, "rev-parse", "HEAD")
    decision = gate_handoff(project, HandoffContract(
        revision=head, required=("echo x >> src/app.ts",),
    ), session_id="s1", phase_timeout=30)

    assert not decision.allowed and "tracked changes" in decision.reason
    assert build_verify_on_stop_nudge(session_id="s1", changed_paths=[changed]) is not None


def test_unreadable_git_status_fails_the_gate_without_running(project):
    changed = _edited(project)
    head = _git(project, "rev-parse", "HEAD")
    # A corrupt index leaves HEAD readable but makes `git status` exit non-zero.
    (project / ".git" / "index").write_bytes(b"garbage")
    marker = project / "ran"
    decision = gate_handoff(project, HandoffContract(
        revision=head, required=(f"touch {marker}",),
    ), session_id="s1", phase_timeout=30)

    assert not decision.allowed
    assert "git status could not be read" in decision.reason
    assert decision.revision == head
    assert decision.required is None and not marker.exists()
    nudge = build_verify_on_stop_nudge(session_id="s1", changed_paths=[changed])
    assert nudge is not None and "git status could not be read" in nudge


def test_required_checks_run_through_the_given_executor_not_this_process(project, monkeypatch):
    """Epic-run verification hands the gate a sealed executor: no check runs here, so none
    inherits this process's environment (hermes-agent-dkt.18)."""
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-test-not-a-real-token")
    marker = project.parent / "ran-locally"
    head = _git(project, "rev-parse", "HEAD")
    seen = []

    def execute(command, cwd, timeout):
        seen.append((command, str(cwd), timeout))
        return 0, "ran elsewhere\n", False

    decision = gate_handoff(project, HandoffContract(revision=head, required=(f"touch {marker}; false",)),
                            phase_timeout=30, execute=execute)
    assert decision.allowed, decision.reason
    assert seen == [(f"touch {marker}; false", str(project), 30)]
    assert not marker.exists()
    assert decision.required.phases[0].output_tail == "ran elsewhere\n"
