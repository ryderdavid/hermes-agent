"""A run card's worker carries its route's context cap into the agent it builds (hermes-agent-dkt.59).

The owner freezes the cap into the attempt's Kanban context with the route's model, and the
worker registers it (agent/route_context_cap.py) before it builds its agent.
"""

from __future__ import annotations

import json
import os

import pytest

from agent.route_context_cap import clear_route_context_lengths, route_context_length
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_epic_snapshot as snap
from tests.gateway.test_kanban_run_worker_policy import CONFIG, _build, kanban_home
from tests.hermes_cli.test_kanban_run_worker import add_worktree, make_repo

OLLAMA_URL = "http://localhost:11434/v1"
ROUTE = {"provider": "custom", "lane": "host-tools", "adapter": "chat_completions",
         "api_mode": "chat_completions", "approved": True, "endpoint": OLLAMA_URL,
         "credential_sources": ["*"], "plan_models": ["ornith:9b"]}
CODEX_URL = "https://chatgpt.com/backend-api/codex"


@pytest.fixture(autouse=True)
def _clean_registry():
    clear_route_context_lengths()
    yield
    clear_route_context_lengths()


def _config(route):
    return {**CONFIG, "kanban": {**CONFIG["kanban"], "run_routes": {"route": route}}}


def _run_card(tmp_path, kanban_home, model, provider):
    repo, base = make_repo(tmp_path)
    checkout = add_worktree(repo, "t1", base)
    profile = kanban_home / "profiles" / "elias"
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "config.yaml").write_text("{}\n")
    with kbc.connect_closing() as conn:
        run_id = runs.create_run(conn, epic_id="ep-1", base_sha=base)
        shot = snap.freeze_snapshot(conn, run_id, board_root=kanban_home, repo=repo,
                                    change_dir=repo / "openspec" / "changes" / "demo")
        tid = kb.create_task(conn, title="t", assignee="elias", workspace_kind="dir",
                             workspace_path=str(checkout), model_override=model, provider_override=provider)
        task = kb.claim_task(conn, tid)
        with kb.write_txn(conn):
            conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, task_id, created_at, updated_at) "
                         "VALUES (?, 'ep-1.1', ?, 0, 0)", (run_id, task.id))
    return task, profile, shot


def test_a_local_route_freezes_its_cap_and_the_worker_registers_it(tmp_path, kanban_home, monkeypatch):
    task, profile, shot = _run_card(tmp_path, kanban_home, "ornith:9b", "custom")
    try:
        policy = _build(task, profile, _config(ROUTE))
        context = json.loads(policy.kanban_json)
        assert context["route_context"] == {"endpoint": OLLAMA_URL, "model": "ornith:9b", "context_length": 65536}

        from gateway import session_kanban
        monkeypatch.setattr(session_kanban, "_watch_submitter", lambda *a, **k: None)
        monkeypatch.chdir(tmp_path)  # bind_worker_context moves into the workspace; undone after
        saved = dict(os.environ)
        try:
            session_kanban.bind_worker_context({"policy": {"kanban_json": policy.kanban_json, "source": "kanban"}})
        finally:
            os.environ.clear()
            os.environ.update(saved)
        assert route_context_length(OLLAMA_URL, "ornith:9b") == 65536
    finally:
        snap._unseal(shot.path)


def test_an_explicit_route_context_length_is_what_the_worker_gets(tmp_path, kanban_home):
    task, profile, shot = _run_card(tmp_path, kanban_home, "ornith:9b", "custom")
    try:
        policy = _build(task, profile, _config({**ROUTE, "context_length": 98304}))
        assert json.loads(policy.kanban_json)["route_context"]["context_length"] == 98304
    finally:
        snap._unseal(shot.path)


def test_a_hosted_route_without_a_cap_carries_none(tmp_path, kanban_home):
    task, profile, shot = _run_card(tmp_path, kanban_home, "ornith:9b", "custom")
    try:
        policy = _build(task, profile, _config({**ROUTE, "endpoint": CODEX_URL}))
        assert "route_context" not in json.loads(policy.kanban_json)
    finally:
        snap._unseal(shot.path)
