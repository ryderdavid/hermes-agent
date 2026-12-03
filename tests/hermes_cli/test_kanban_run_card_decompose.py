"""Run cards never reach the decomposer (hermes-agent-dkt.20).

Spec: beads-epic-runner, design Decision 13; requirement "Run cards never reach
the decomposer". Run membership is checked at decomposer intake and when a
decomposition is applied. A run card that hits the block-recurrence limit stays
blocked with a durable question for its run instead of moving to Triage. Triage
outside runs is unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_decompose as decomp
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_cards as rc
from hermes_cli.kanban_db_graph import decompose_triage_task

FANOUT = json.dumps({
    "fanout": True,
    "rationale": "split",
    "tasks": [
        {"title": "research", "body": "look", "assignee": "engineer", "parents": []},
        {"title": "build", "body": "code", "assignee": "engineer", "parents": [0]},
    ],
})


@pytest.fixture(autouse=True)
def _beads_healthy(monkeypatch):
    """These tests are not about Beads health: treat every run's Beads as healthy.
    (The real hook refuses a run card until its run has a healthy Beads check.)"""
    from hermes_cli import kanban_run_admission as _adm
    monkeypatch.setattr(_adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setitem(_adm._CHECKS, "beads_health", (_adm.BEADS_UNAVAILABLE, lambda conn, member: None))


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    c = kbc.connect()
    try:
        yield c
    finally:
        c.close()


@pytest.fixture
def fake_llm():
    """Profiles plus an aux LLM that always proposes a two-card fan-out."""
    names = ["orchestrator", "engineer"]
    profiles = [
        SimpleNamespace(name=n, is_default=(i == 0), description=f"desc {n}", description_auto=False,
                        model="m", provider="p", skill_count=1)
        for i, n in enumerate(names)
    ]
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = FANOUT
    with patch("hermes_cli.profiles.list_profiles", return_value=profiles), \
            patch("hermes_cli.profiles.profile_exists", side_effect=lambda x: x in names), \
            patch("hermes_cli.profiles.get_active_profile_name", return_value=names[0]), \
            patch("agent.auxiliary_client.call_llm", return_value=resp) as call_llm:
        yield call_llm


def _run_card(conn, issue_id="bd-1"):
    run_id = runs.create_run(conn, epic_id="bd-epic")
    with kb.write_txn(conn):
        conn.execute(
            "INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, 1, 1)", (run_id, issue_id, "issue"),
        )
    tid = rc.create_run_card(conn, run_id=run_id, issue_id=issue_id, title=f"Do {issue_id}", assignee="worker")
    return run_id, tid


def _claim(conn, tid):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    assert kb.claim_task(conn, tid, claimer="worker") is not None


def _block_twice(conn, tid, reason="needs the staging password"):
    _claim(conn, tid)
    assert kb.block_task(conn, tid, reason=reason, kind="needs_input")
    assert kb.unblock_task(conn, tid)
    _claim(conn, tid)
    assert kb.block_task(conn, tid, reason=reason, kind="needs_input")


def _task_count(conn):
    return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


def _force_triage(conn, tid):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='triage' WHERE id=?", (tid,))


# --------------------------------------------------------------------------
# Recurrence keeps a run card blocked, with one question per block
# --------------------------------------------------------------------------

def test_run_card_blocked_twice_stays_blocked_with_a_question_and_no_decomposed_cards(conn, fake_llm):
    run_id, tid = _run_card(conn)
    _block_twice(conn, tid)

    task = kb.get_task(conn, tid)
    assert (task.status, task.block_kind, task.block_recurrences) == ("blocked", "needs_input", 2)
    assert not [e for e in kb.list_events(conn, tid) if e.kind == "block_loop_detected"]
    last = [e for e in kb.list_events(conn, tid) if e.kind == "blocked"][-1].payload
    assert (last["run_id"], last["recurrences"], last["limit"]) == (run_id, 2, kb.BLOCK_RECURRENCE_LIMIT)

    questions = runs.list_questions(conn, run_id)
    assert len(questions) == 1
    q = questions[0]
    assert (q["status"], q["kind"], q["question_key"]) == ("pending", "question", last["question_key"])
    assert tid in q["question_key"] and tid in q["body"] and "bd-1" in q["body"]
    assert "needs the staging password" in q["body"]
    assert "question_recorded" in [e["kind"] for e in runs.list_events(conn, run_id)]

    # The auto-decomposer finds nothing to take, and asking for this card refuses it.
    before = _task_count(conn)
    assert decomp.list_triage_ids() == []
    assert not decomp.decompose_task(tid, author="auto-decomposer").ok
    assert _task_count(conn) == before
    fake_llm.assert_not_called()


def test_each_block_gets_its_own_question_and_a_repeat_adds_nothing(conn):
    run_id, tid = _run_card(conn)
    _block_twice(conn, tid)
    (first,) = runs.list_questions(conn, run_id)

    # Recording the same block again is a no-op.
    with kb.write_txn(conn):
        again = runs.record_question(conn, run_id, first["question_key"], "other text")
    assert again == (first["id"], False)
    assert len(runs.list_questions(conn, run_id)) == 1
    assert [e["kind"] for e in runs.list_events(conn, run_id)].count("question_recorded") == 1

    # A later block of the same card is a new block, with its own question.
    assert kb.unblock_task(conn, tid)
    _claim(conn, tid)
    assert kb.block_task(conn, tid, reason="still no password", kind="needs_input")
    assert kb.get_task(conn, tid).status == "blocked"
    keys = [q["question_key"] for q in runs.list_questions(conn, run_id)]
    assert len(keys) == 2 and len(set(keys)) == 2


# --------------------------------------------------------------------------
# Intake and apply both check membership
# --------------------------------------------------------------------------

def test_run_card_in_triage_is_refused_at_intake(conn, fake_llm):
    _, tid = _run_card(conn)
    _force_triage(conn, tid)
    before = _task_count(conn)

    assert tid not in decomp.list_triage_ids()
    outcome = decomp.decompose_task(tid, author="auto-decomposer")
    assert not outcome.ok and "epic-run card" in outcome.reason
    fake_llm.assert_not_called()
    assert _task_count(conn) == before
    assert kb.get_task(conn, tid).status == "triage"


def test_run_card_in_triage_is_refused_at_apply(conn):
    _, tid = _run_card(conn)
    _force_triage(conn, tid)
    before = _task_count(conn)

    children = [{"title": "a", "assignee": "engineer"}, {"title": "b", "assignee": "engineer"}]
    assert decompose_triage_task(conn, tid, root_assignee="orchestrator", children=children) is None
    assert not kb.specify_triage_task(conn, tid, title="rewritten", body="new scope")
    task = kb.get_task(conn, tid)
    assert (task.status, task.title) == ("triage", "Do bd-1")
    assert _task_count(conn) == before
    assert not [e for e in kb.list_events(conn, tid) if e.kind in ("decomposed", "specified")]


# --------------------------------------------------------------------------
# Triage outside runs is unchanged
# --------------------------------------------------------------------------

def test_ordinary_card_blocked_twice_still_goes_to_triage_and_decomposes(conn, fake_llm):
    tid = kb.create_task(conn, title="ordinary", assignee="worker")
    _block_twice(conn, tid)
    assert kb.get_task(conn, tid).status == "triage"
    assert [e for e in kb.list_events(conn, tid) if e.kind == "block_loop_detected"]
    assert conn.execute("SELECT COUNT(*) FROM epic_run_questions").fetchone()[0] == 0

    assert decomp.list_triage_ids() == [tid]
    outcome = decomp.decompose_task(tid, author="auto-decomposer")
    assert outcome.ok and outcome.fanout, outcome.reason
    assert len(outcome.child_ids) == 2
    assert kb.get_task(conn, tid).status == "todo"
