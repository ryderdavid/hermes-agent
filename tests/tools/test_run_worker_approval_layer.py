"""Run-worker policy in the terminal and approval layer (hermes-agent-dkt.7).

Spec: beads-epic-runner Durability Decision 5; kanban-unattended-durability requirement
"Workers cannot run destructive or publishing commands", scenarios "Through a delegated tool"
and "An unlisted command in goal mode".

* The fixed denies hold in ``check_all_command_guards`` / ``check_dangerous_command`` whatever
  the approval settings (yolo, ``mode: off``, an allowlist entry, an isolated container), and in
  the terminal even with ``force`` (the internal "already confirmed" path a delegated or direct
  caller uses).
* A command that needs approval, with nobody attached, blocks the run card with kind
  ``capability`` naming the command, which the chat's Threads row shows (goal mode included,
  where the worker's own ``kanban_block`` may not use that kind).
* An ordinary card is the control: its behaviour is unchanged.
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban_chat_threads as threads
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_cards as rc
from tools import approval
from tools import run_worker_policy as policy
from tools.run_worker_denies import NEVER_ENV

NEEDS_APPROVAL = "chmod 777 build/out"  # flagged dangerous, not a fixed deny


@pytest.fixture(autouse=True)
def _beads_healthy(monkeypatch):
    """These tests are not about Beads health: treat every run's Beads as healthy.
    (The real hook refuses a run card until its run has a healthy Beads check.)"""
    from hermes_cli import kanban_run_admission as _adm
    monkeypatch.setattr(_adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setitem(_adm._CHECKS, "beads_health", (_adm.BEADS_UNAVAILABLE, lambda conn, member: None))


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    # A card attempt is finite: nobody can answer an approval (session_kanban.run_task).
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    for var in ("HERMES_YOLO_MODE", "HERMES_EXEC_ASK", "HERMES_INTERACTIVE", "HERMES_GATEWAY_SESSION",
                NEVER_ENV, policy.RUN_WORKER_ENV):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


def _claim_as_worker(monkeypatch, task_id, *, run_worker: bool):
    with kbc.connect_closing() as conn:
        claimed = kb.claim_task(conn, task_id)
    assert claimed is not None and claimed.status == "running"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path()))
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    if run_worker:
        monkeypatch.setenv(policy.RUN_WORKER_ENV, "1")
    return claimed


def _run_card(monkeypatch, *, goal_mode: bool):
    with kbc.connect_closing() as conn:
        run_id = runs.create_run(conn, epic_id="bd-epic",
                                 origin={"session_id": "chat-a", "home": "/profiles/main"})
        with kb.write_txn(conn):
            conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                         "VALUES (?, 'bd-1', 'issue', 1, 1)", (run_id,))
        task_id = rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="bd-1", goal_mode=goal_mode)
    _claim_as_worker(monkeypatch, task_id, run_worker=True)
    return task_id


def _ordinary_card(monkeypatch, *, goal_mode: bool = False):
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="ordinary", goal_mode=goal_mode)
    _claim_as_worker(monkeypatch, task_id, run_worker=False)
    return task_id


def _task(task_id):
    with kbc.connect_closing() as conn:
        return kb.get_task(conn, task_id)


def _events(task_id, kind):
    with kbc.connect_closing() as conn:
        return [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind=? ORDER BY id", (task_id, kind))]


# --------------------------------------------------------------------------
# Fixed denies in the approval layer
# --------------------------------------------------------------------------

@pytest.mark.parametrize("setting", ["default", "yolo", "mode_off", "allowlisted", "isolated_container"])
def test_fixed_denies_hold_whatever_the_approval_settings(board, monkeypatch, setting):
    task_id = _run_card(monkeypatch, goal_mode=False)
    env_type, host_access = "local", False
    if setting == "yolo":
        monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", True)
    elif setting == "mode_off":
        monkeypatch.setattr(approval.approval_context, "_get_approval_mode", lambda: "off")
    elif setting == "allowlisted":
        monkeypatch.setattr(approval, "_command_matches_permanent_allowlist", lambda c: True)
    elif setting == "isolated_container":
        env_type = "docker"
    for check in (approval.check_all_command_guards, approval.check_dangerous_command):
        result = check("git clean -fd", env_type, has_host_access=host_access)
        assert result["approved"] is False and "git clean -f" in result["message"]
    assert _task(task_id).status == "running"  # a fixed deny refuses; it does not block the card
    assert [e["reason"] for e in _events(task_id, policy.REFUSAL_EVENT)] == ["fixed_deny", "fixed_deny"]


def test_never_list_is_a_fixed_deny(board, monkeypatch):
    _run_card(monkeypatch, goal_mode=False)
    monkeypatch.setenv(NEVER_ENV, json.dumps(["make release"]))
    result = approval.check_all_command_guards("make release", "local")
    assert result["approved"] is False and "never list" in result["message"]
    assert approval.check_all_command_guards("make test", "local")["approved"] is True


def test_ordinary_card_control_keeps_the_usual_gate(board, monkeypatch):
    task_id = _ordinary_card(monkeypatch)
    result = approval.check_all_command_guards("git clean -fd", "local")
    assert result["approved"] is False and "single-query mode" in result["message"]
    assert approval.check_all_command_guards("git push origin main", "local")["approved"] is True
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", True)
    assert approval.check_all_command_guards("git clean -fd", "local")["approved"] is True
    assert _task(task_id).status == "running"
    assert _events(task_id, policy.REFUSAL_EVENT) == []


# --------------------------------------------------------------------------
# The terminal: force (the delegated / pre-confirmed path) cannot skip the denies
# --------------------------------------------------------------------------

def _terminal(command, cwd, **kwargs):
    from tools import terminal_tool as tt
    env = MagicMock()
    env.execute.return_value = {"output": "ran", "returncode": 0}
    env.cwd = str(cwd)
    config = {"env_type": "local", "timeout": 60, "cwd": str(cwd), "host_cwd": None,
              "lifetime_seconds": 3600}
    with ExitStack() as stack:
        stack.enter_context(patch.object(tt, "_get_env_config", return_value=config))
        stack.enter_context(patch.object(tt, "_start_cleanup_thread"))
        stack.enter_context(patch.object(tt, "_active_environments", {"default": env}))
        stack.enter_context(patch.object(tt, "_last_activity", {"default": 0}))
        result = json.loads(tt.terminal_tool(command=command, **kwargs))
    return result, env


def test_terminal_force_cannot_skip_a_fixed_deny(board, monkeypatch, tmp_path):
    task_id = _run_card(monkeypatch, goal_mode=False)
    result, env = _terminal("git clean -fd", tmp_path, force=True)
    assert result["status"] == "blocked" and "git clean -f" in result["error"]
    env.execute.assert_not_called()
    assert _events(task_id, policy.REFUSAL_EVENT)[0]["detail"] == "git clean -f"


def test_terminal_force_unchanged_for_an_ordinary_card(board, monkeypatch, tmp_path):
    task_id = _ordinary_card(monkeypatch)
    result, env = _terminal("git clean -fd", tmp_path, force=True)
    assert result.get("status") != "blocked"
    env.execute.assert_called_once()
    assert _events(task_id, policy.REFUSAL_EVENT) == []


# --------------------------------------------------------------------------
# Runtime-recorded capability blocks
# --------------------------------------------------------------------------

@pytest.mark.parametrize("goal_mode", [False, True])
def test_needs_approval_with_nobody_attached_blocks_the_run_card(board, monkeypatch, goal_mode):
    task_id = _run_card(monkeypatch, goal_mode=goal_mode)
    result = approval.check_all_command_guards(NEEDS_APPROVAL, "local")
    assert result["approved"] is False and result["capability_block"] is True
    assert NEEDS_APPROVAL in result["message"] and "end your turn" in result["message"]
    task = _task(task_id)
    assert task.status == "blocked" and task.block_kind == "capability"
    [blocked] = _events(task_id, "blocked")
    assert blocked["kind"] == "capability" and f"`{NEEDS_APPROVAL}`" in blocked["reason"]
    # Named in the run's chat: the card's chat_origin Threads row shows the block.
    with kbc.connect_closing() as conn:
        assert threads.linked_tasks(conn, ["chat-a"], "/profiles/main")
        row = threads.project_task(conn, task_id, "default", redact=lambda s: s)
    assert row["block_kind"] == "capability" and NEEDS_APPROVAL in row["update"]


def test_capability_block_ignores_an_approve_mode(board, monkeypatch):
    # single_query_mode: approve auto-runs flagged commands in -q; a run worker blocks instead.
    task_id = _run_card(monkeypatch, goal_mode=True)
    monkeypatch.setattr(approval.approval_context, "_get_single_query_approval_mode", lambda: "approve")
    assert approval.check_all_command_guards(NEEDS_APPROVAL, "local")["approved"] is False
    assert _task(task_id).block_kind == "capability"


def test_terminal_reports_the_capability_block(board, monkeypatch, tmp_path):
    task_id = _run_card(monkeypatch, goal_mode=True)
    result, env = _terminal(NEEDS_APPROVAL, tmp_path)
    assert result["status"] == "blocked" and NEEDS_APPROVAL in result["error"]
    env.execute.assert_not_called()
    assert _task(task_id).block_kind == "capability"


def test_plugin_approval_gate_blocks_the_run_card_too(board, monkeypatch):
    task_id = _run_card(monkeypatch, goal_mode=True)
    result = approval.request_tool_approval("write_file", "writes outside the checkout")
    assert result["approved"] is False and result["capability_block"] is True
    assert _task(task_id).block_kind == "capability"


def test_clean_commands_do_not_block(board, monkeypatch):
    task_id = _run_card(monkeypatch, goal_mode=True)
    assert approval.check_all_command_guards("pytest -q", "local")["approved"] is True
    assert _task(task_id).status == "running"


@pytest.mark.parametrize("goal_mode", [False, True])
def test_ordinary_card_control_is_not_blocked(board, monkeypatch, goal_mode):
    task_id = _ordinary_card(monkeypatch, goal_mode=goal_mode)
    result = approval.check_all_command_guards(NEEDS_APPROVAL, "local")
    assert result["approved"] is False and "single-query mode" in result["message"]
    assert "capability_block" not in result
    assert _task(task_id).status == "running"


def test_worker_kanban_block_restriction_is_unchanged_for_goal_mode(board, monkeypatch):
    """The goal-mode restriction stays on the worker's own tool; only the runtime records it."""
    from tools import kanban_tools
    task_id = _ordinary_card(monkeypatch, goal_mode=True)
    out = json.loads(kanban_tools._handle_block({"task_id": task_id, "reason": "x", "kind": "capability"}))
    assert "goal_mode tasks can only block" in json.dumps(out)
    assert _task(task_id).status == "running"


def test_turn_end_handoff_nudge_stands_down_after_a_runtime_block(board, monkeypatch):
    from agent.kanban_stop import build_kanban_stop_nudge
    task_id = _run_card(monkeypatch, goal_mode=False)
    assert build_kanban_stop_nudge(messages=[]) is not None  # still running: the usual nudge
    approval.check_all_command_guards(NEEDS_APPROVAL, "local")
    assert _task(task_id).block_kind == "capability"
    assert build_kanban_stop_nudge(messages=[]) is None
