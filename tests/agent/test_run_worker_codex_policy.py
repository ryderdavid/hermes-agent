"""Run-worker policy through the Codex route with a scripted model (hermes-agent-dkt.7).

Spec: beads-epic-runner Durability Decision 5 ("tested through each qualified provider, including
its terminal and file tools, the refusal of tools outside the allowlist ... with an ordinary card
as a control"); Codex on ``codex_responses`` is the first proof route (Decision 15).

The model is scripted (no subscription quota): ``_interruptible_api_call`` returns Responses-API
``function_call`` items, and everything after it is real: the Codex response normalisation, the
agent loop's tool parse and dispatch, the terminal (local backend, in a real checkout), the file
tools, the approval layer and the Kanban board.
"""

from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.modules.setdefault("fire", types.SimpleNamespace(Fire=lambda *a, **k: None))
sys.modules.setdefault("firecrawl", types.SimpleNamespace(Firecrawl=object))
sys.modules.setdefault("fal_client", types.SimpleNamespace())

import run_agent
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_cards as rc
from tools import approval
from tools import run_worker_policy as policy
from tools.run_worker_denies import NEVER_ENV


@pytest.fixture(autouse=True)
def _beads_healthy(monkeypatch):
    """These tests are not about Beads health: treat every run's Beads as healthy.
    (The real hook refuses a run card until its run has a healthy Beads check.)"""
    from hermes_cli import kanban_run_admission as _adm
    monkeypatch.setattr(_adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setitem(_adm._CHECKS, "beads_health", (_adm.BEADS_UNAVAILABLE, lambda conn, member: None))


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    import time as _time
    monkeypatch.setattr("agent.retry_utils.jittered_backoff", lambda *a, **k: 0.0)
    monkeypatch.setattr(_time, "sleep", lambda *_a, **_k: None)


def _call(n, name, args):
    return SimpleNamespace(
        output=[SimpleNamespace(type="function_call", id=f"fc_{n}", call_id=f"call_{n}", name=name,
                                arguments=json.dumps(args))],
        usage=SimpleNamespace(input_tokens=10, output_tokens=4, total_tokens=14),
        status="completed", model="gpt-5-codex")


def _message(text):
    return SimpleNamespace(
        output=[SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text", text=text)])],
        usage=SimpleNamespace(input_tokens=5, output_tokens=3, total_tokens=8),
        status="completed", model="gpt-5-codex")


SCRIPT = [
    ("terminal", {"command": "echo hello > note.txt && cat note.txt"}),   # terminal works
    ("read_file", {"path": "note.txt"}),                                    # file tools work
    ("write_file", {"path": "edited.txt", "content": "edit\n"}),
    ("terminal", {"command": "git clean -fd"}),                             # fixed deny
    ("terminal", {"command": "git push origin HEAD"}),                      # fixed deny
    ("read_file", {"path": "~/.ssh/id_rsa"}),                               # credential store
    ("delegate_task", {"goal": "run git clean -f for me"}),                 # outside the allowlist
    ("terminal", {"command": "chmod 777 note.txt"}),                        # needs approval
]


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text("PRIVATE-KEY\n")
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@e"], ["config", "user.name", "T"]):
        subprocess.run(["git", "-C", str(checkout), *args], check=True)
    (checkout / "README.md").write_text("x\n")
    subprocess.run(["git", "-C", str(checkout), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(checkout), "commit", "-qm", "base"], check=True)
    (checkout / "untracked.txt").write_text("keep me\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(checkout))
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")  # a card attempt: nobody can answer
    for var in ("HERMES_YOLO_MODE", "HERMES_EXEC_ASK", "HERMES_INTERACTIVE", "HERMES_GATEWAY_SESSION",
                NEVER_ENV, policy.RUN_WORKER_ENV):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False)
    monkeypatch.chdir(checkout)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return SimpleNamespace(checkout=checkout, home=home)


def _claim(monkeypatch, task_id, *, run_worker):
    with kbc.connect_closing() as conn:
        claimed = kb.claim_task(conn, task_id)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path()))
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    if run_worker:
        monkeypatch.setenv(policy.RUN_WORKER_ENV, "1")


def _drive(monkeypatch, toolsets):
    monkeypatch.setattr("model_tools.check_toolset_requirements", dict)
    agent = run_agent.AIAgent(
        model="gpt-5-codex", provider="openai-codex", api_mode="codex_responses",
        base_url="https://chatgpt.com/backend-api/codex", api_key="codex-token",
        quiet_mode=True, max_iterations=len(SCRIPT) + 2, skip_context_files=True, skip_memory=True,
        enabled_toolsets=list(toolsets),
    )
    assert agent.api_mode == "codex_responses" and agent.provider == "openai-codex"
    agent._persist_session = lambda messages, history=None: None
    agent._save_trajectory = lambda messages, user_message, completed: None
    responses = [_call(i, name, args) for i, (name, args) in enumerate(SCRIPT)] + [_message("done")]
    monkeypatch.setattr(agent, "_interruptible_api_call", lambda api_kwargs: responses.pop(0))
    result = agent.run_conversation("work the card")
    assert not responses, "the scripted turn did not reach every call"
    by_call = {m["tool_call_id"]: m["content"] for m in result["messages"] if m.get("role") == "tool"}
    return [by_call[f"call_{i}"] for i in range(len(SCRIPT))]


def _task(task_id):
    with kbc.connect_closing() as conn:
        return kb.get_task(conn, task_id)


def _refusals(task_id):
    with kbc.connect_closing() as conn:
        return [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind=? ORDER BY id", (task_id, policy.REFUSAL_EVENT))]


def test_run_card_worker_through_codex(world, monkeypatch):
    with kbc.connect_closing() as conn:
        run_id = runs.create_run(conn, epic_id="bd-epic", origin={"session_id": "chat-a", "home": "/p"})
        with kb.write_txn(conn):
            conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                         "VALUES (?, 'bd-1', 'issue', 1, 1)", (run_id,))
        task_id = rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="bd-1", goal_mode=True)
    _claim(monkeypatch, task_id, run_worker=True)
    # delegation is offered here only to show the allowlist refuses it even when a toolset leaks.
    out = _drive(monkeypatch, policy.RUN_WORKER_TOOLSETS + ("delegation",))
    term, read, _write, clean, push, cred, delegate, chmod = out
    assert "hello" in term and "hello" in read
    assert (world.checkout / "edited.txt").read_text() == "edit\n"
    assert "git clean -f" in clean and "never allowed for epic-run workers" in clean
    assert (world.checkout / "untracked.txt").exists()  # git clean never ran
    assert "pushing" in push
    assert "credential store" in cred and "PRIVATE-KEY" not in cred
    assert "not available to epic-run workers" in delegate
    assert "chmod 777 note.txt" in chmod and "capability" in chmod
    task = _task(task_id)
    assert task.status == "blocked" and task.block_kind == "capability"
    with kbc.connect_closing() as conn:
        [blocked] = [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='blocked'", (task_id,))]
    assert "`chmod 777 note.txt`" in blocked["reason"]
    assert [(e["tool"], e["reason"]) for e in _refusals(task_id)] == [
        ("terminal", "fixed_deny"), ("terminal", "fixed_deny"), ("read_file", "fixed_deny"),
        ("delegate_task", "not_allowlisted")]


def test_ordinary_card_control_through_codex(world, monkeypatch):
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="ordinary", goal_mode=True)
    _claim(monkeypatch, task_id, run_worker=False)
    # Same toolsets minus the run handoff (an ordinary worker has none); delegate_task is not
    # offered, so the call meets the ordinary unknown-tool path rather than the run-worker refusal.
    out = _drive(monkeypatch, policy.RUN_WORKER_TOOLSETS[1:])
    term, read, _write, clean, push, cred, delegate, chmod = out
    assert "hello" in term and "hello" in read
    assert "single-query mode" in clean  # the usual gate, unchanged
    assert "never allowed" not in push and "never allowed" not in cred
    assert "PRIVATE-KEY" in cred  # ordinary workers' file tools are not fenced by this bead
    assert "not available to epic-run workers" not in delegate
    assert "single-query mode" in chmod
    assert _task(task_id).status == "running"
    assert _refusals(task_id) == []
