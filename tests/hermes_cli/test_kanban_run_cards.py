"""Trusted run membership and run-card prompts (hermes-agent-dkt.16).

Spec: beads-epic-runner, design Decisions 6 and 12; requirement "Workers report
discoveries instead of creating cards". A card is a run card only when the run
created it, with ``chat_origin``, in one transaction. Run cards' recovery prompt,
goal finalizer and worker prompt point to the run handoff; ordinary cards keep
theirs. The tool refusals are in tests/tools/test_kanban_run_card_refusals.py.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import goals
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_cards as rc

HANDOFF = rc.RUN_HANDOFF_TOOL


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID"):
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


def _run_with_issue(conn, *, origin=None, issue_id="bd-1"):
    run_id = runs.create_run(conn, epic_id="bd-epic", origin=origin)
    with kb.write_txn(conn):
        conn.execute(
            "INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, 1, 1)", (run_id, issue_id, "issue"),
        )
    return run_id


def _origins(conn, task_id):
    return [json.loads(r[0]) for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'chat_origin' ORDER BY id",
        (task_id,))]


# --------------------------------------------------------------------------
# Trusted membership and chat_origin
# --------------------------------------------------------------------------

def test_run_card_is_linked_with_chat_origin_in_one_transaction(conn):
    origin = {"session_id": "chat-a", "home": "/profiles/main"}
    run_id = _run_with_issue(conn, origin=origin)
    tid = rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="Do bd-1", assignee="w")

    member = rc.run_membership(conn, tid)
    assert (member["run_id"], member["issue_id"]) == (run_id, "bd-1")
    assert _origins(conn, tid) == [origin]
    assert kb.get_task(conn, tid).created_by == f"epic-run:{run_id}"
    assert "card_created" in [e["kind"] for e in runs.list_events(conn, run_id)]
    # Idempotent: the requirement's card is returned, nothing new is created or linked.
    assert rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="again") == tid
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    assert len(_origins(conn, tid)) == 1


def test_a_failed_origin_write_leaves_no_card_and_no_link(conn, monkeypatch):
    from hermes_cli import kanban_chat_threads

    run_id = _run_with_issue(conn, origin={"session_id": "chat-a", "home": "/h"})

    def fail(*_a, **_k):
        raise RuntimeError("origin write failed")
    monkeypatch.setattr(kanban_chat_threads, "record_chat_origin", fail)
    with pytest.raises(RuntimeError):
        rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="Do bd-1")
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    assert conn.execute("SELECT task_id FROM epic_run_requirements").fetchone()[0] is None


def test_existing_cards_never_become_run_cards(conn):
    run_id = _run_with_issue(conn)
    # A worker-made card, even one under a key the run might use, is not adopted.
    planted = kb.create_task(conn, title="planted", assignee="w", idempotency_key="bd-1")
    with pytest.raises(ValueError):
        rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="x", idempotency_key="bd-1")
    tid = rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="Do bd-1")
    assert tid != planted
    assert rc.run_membership(conn, planted) is None
    # Only issues in the required set, of an open run, get cards.
    with pytest.raises(ValueError):
        rc.create_run_card(conn, run_id=run_id, issue_id="bd-other", title="x")
    runs.set_run_status(conn, run_id, "abandoned")
    with pytest.raises(ValueError):
        rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="x")


def test_is_run_card_reads_the_board_without_creating_one(conn, tmp_path):
    run_id = _run_with_issue(conn)
    tid = rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="Do bd-1")
    ordinary = kb.create_task(conn, title="ordinary", assignee="w")
    assert rc.is_run_card(tid) is True
    assert rc.is_run_card(ordinary) is False
    missing = tmp_path / "nowhere" / "kanban.db"
    assert rc.is_run_card(tid, db_path=str(missing)) is False
    assert not missing.exists()


# --------------------------------------------------------------------------
# Prompts
# --------------------------------------------------------------------------

def test_worker_prompt_for_run_cards_points_to_the_handoff(conn):
    from agent.prompt_builder import KANBAN_GUIDANCE, kanban_worker_guidance

    run_id = _run_with_issue(conn)
    tid = rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="Do bd-1")
    ordinary = kb.create_task(conn, title="ordinary", assignee="w")

    assert kanban_worker_guidance(ordinary) == KANBAN_GUIDANCE
    run_prompt = kanban_worker_guidance(tid)
    assert HANDOFF in run_prompt
    assert "kanban_create(title=" not in run_prompt.split("## Orchestrator mode")[0]
    assert HANDOFF not in KANBAN_GUIDANCE


def test_run_card_prompt_says_the_run_handles_beads(conn):
    """hermes-agent-dkt.56: bd init's AGENTS.md tells agents to update Beads; a run worker must not."""
    from agent.prompt_builder import KANBAN_GUIDANCE, kanban_worker_guidance

    run_id = _run_with_issue(conn)
    tid = rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="Do bd-1")
    run_prompt = kanban_worker_guidance(tid)
    assert "The run handles Beads" in run_prompt
    assert "Do not call `bd`" in run_prompt and "AGENTS.md" in run_prompt
    assert "The run handles Beads" not in KANBAN_GUIDANCE and "Do not call `bd`" not in KANBAN_GUIDANCE


def test_recovery_prompt_for_run_cards_points_to_the_handoff(conn):
    from agent.kanban_turn_recovery import build_recovery_nudge

    run_id = _run_with_issue(conn)
    tid = rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="Do bd-1")
    ordinary = kb.create_task(conn, title="ordinary", assignee="w")
    failed = {"failed": True, "error": "stream reset"}

    run_nudge = build_recovery_nudge(failed, attempt=1, max_attempts=3, task_id=tid)
    assert HANDOFF in run_nudge
    assert "End with a terminal `kanban_complete" not in run_nudge
    plain = build_recovery_nudge(failed, attempt=1, max_attempts=3, task_id=ordinary)
    assert "End with a terminal `kanban_complete(summary=..., artifacts=[...])`" in plain
    assert HANDOFF not in plain


def _patch_judge(monkeypatch, verdicts):
    seq = list(verdicts)
    monkeypatch.setattr(goals, "judge_goal",
                        lambda *a, **k: (seq.pop(0) if seq else "done", "scripted", False, None, False))


def _loop_prompts(task_id, monkeypatch, verdicts):
    _patch_judge(monkeypatch, verdicts)
    prompts, blocks = [], []
    result = goals.run_kanban_goal_loop(
        task_id=task_id, goal_text="do it", run_turn=lambda p: prompts.append(p) or "x",
        task_status_fn=lambda: "running", block_fn=blocks.append, max_turns=5, first_response="x")
    return prompts, blocks, result


def test_goal_finalizer_for_run_cards_points_to_the_handoff(conn, monkeypatch):
    run_id = _run_with_issue(conn)
    tid = rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="Do bd-1")

    prompts, blocks, result = _loop_prompts(tid, monkeypatch, ["continue", "done", "done"])
    continuation, finalize = prompts
    for prompt in (continuation, finalize):
        assert HANDOFF in prompt
        assert "call kanban_complete with" not in prompt
        assert "call kanban_complete now" not in prompt
    assert result["outcome"] == "blocked_budget"
    assert "requested the run handoff" in blocks[0]


def test_goal_finalizer_for_an_ordinary_card_is_unchanged(conn, monkeypatch):
    ordinary = kb.create_task(conn, title="ordinary", assignee="w")

    prompts, blocks, _ = _loop_prompts(ordinary, monkeypatch, ["continue", "done", "done"])
    assert prompts == [
        goals.KANBAN_GOAL_CONTINUATION_TEMPLATE.format(reason="scripted"),
        goals.KANBAN_GOAL_FINALIZE_TEMPLATE.format(reason="scripted"),
    ]
    assert "called kanban_complete" in blocks[0]


def test_run_card_handoff_pointer_names_the_registered_tool():
    """The prompts and refusals must name the tool run workers can actually call."""
    from hermes_cli import kanban_run_cards
    from tools import run_worker_policy

    assert kanban_run_cards.RUN_HANDOFF_TOOL == run_worker_policy.RUN_HANDOFF_TOOL
