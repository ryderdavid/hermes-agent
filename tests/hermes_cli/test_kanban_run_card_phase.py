"""The run step creates one run card per required issue (hermes-agent-dkt.46).

Acceptance: confirming a run with A -> B creates exactly two run cards, linked A before B, with
limits and route; a restart mid-creation creates no duplicates; repair rows get no card here.
Plus one walking skeleton: the real kickoff, the dispatcher tick's run step, then A is claimable
while B stays in ``todo``.
"""

from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_run_beads_health as beads_health
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_epic_snapshot as snapshot
from hermes_cli import kanban_run_card_phase as phase
from hermes_cli import kanban_run_release as rel
from hermes_cli.kanban_run_cards import create_run_card
from tests.hermes_cli.test_kanban_epic_run_start import (ORIGIN, ROUTE, FakeReader, _confirm, _issue,
                                                         _kwargs)
from tests.hermes_cli.test_kanban_epic_run_start import conn, kanban_home  # fixtures

A, B = "bd-a", "bd-b"


@pytest.fixture(autouse=True)
def _phase_installed():
    phase.install()
    yield
    runs.unregister_run_phase(phase.PHASE_NAME)


def _start(conn, tmp_path):
    """Confirm a run with A -> B through the real kickoff; return its ID."""
    reader = FakeReader([_issue(A), _issue(B, deps=[A])])
    return _confirm(conn, _kwargs(tmp_path, reader))


def _settle_beads(conn, run_id, *, healthy=True):
    """Play the executor for the run's Beads health check."""
    check = beads_health.latest_check(conn, run_id)
    claimed = runs.claim_actions(conn, kinds=["observe"])
    assert [a["id"] for a in claimed] == [check["id"]]
    assert runs.record_action_result(conn, check["id"], outcome="succeeded",
                                     result={"healthy": healthy, "summary": "checked"})


def _step(conn):
    result = runs.run_step(conn)
    assert not result.errors, result.errors
    return result


def _cards(conn, run_id):
    return {r["issue_id"]: r["task_id"] for r in conn.execute(
        "SELECT issue_id, task_id FROM epic_run_requirements WHERE run_id = ? ORDER BY id", (run_id,))}


def _run_tasks(conn, run_id):
    return conn.execute("SELECT * FROM tasks WHERE created_by = ? ORDER BY rowid",
                        (f"epic-run:{run_id}",)).fetchall()


def test_confirming_a_run_with_a_then_b_creates_two_linked_cards_with_limits_and_route(conn, tmp_path):
    run_id = _start(conn, tmp_path)
    _settle_beads(conn, run_id)
    _step(conn)

    cards = _cards(conn, run_id)
    tasks = _run_tasks(conn, run_id)
    assert len(tasks) == 2 and set(cards) == {A, B} and all(cards.values())
    assert [t["id"] for t in tasks] == [cards[A], cards[B]]  # A is created before B
    assert kb.parent_ids(conn, cards[B]) == [cards[A]]
    assert kb.parent_ids(conn, cards[A]) == []
    status = {iid: kb.get_task(conn, tid).status for iid, tid in cards.items()}
    assert status == {A: "ready", B: "todo"}

    run = runs.get_run(conn, run_id)
    limits = json.loads(run["terms"])["card_limits"]
    assignee = phase.run_worker_assignee()
    for iid, tid in cards.items():
        task = kb.get_task(conn, tid)
        assert task.title == f"title {iid}" and iid in (task.body or "")
        assert task.assignee == assignee
        assert (task.workspace_kind, task.workspace_path) == ("worktree", run["repo"])
        assert task.max_runtime_seconds == limits["max_runtime_seconds"]
        assert task.goal_max_turns == limits["max_turns"]
        assert (task.model_override, task.provider_override) == (ROUTE["model"], ROUTE["provider"])
        origin = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'chat_origin'",
                              (tid,)).fetchone()
        assert origin is not None and json.loads(origin["payload"])["session_id"] == ORIGIN["session_id"]
    created = [json.loads(e["payload"])["issue_id"] for e in runs.list_events(conn, run_id)
               if e["kind"] == "card_created"]
    assert created == [A, B]


def test_no_cards_until_the_runs_beads_health_check_passes(conn, tmp_path):
    run_id = _start(conn, tmp_path)
    _step(conn)  # the confirmation check is still reserved
    assert not any(_cards(conn, run_id).values()) and not _run_tasks(conn, run_id)

    _settle_beads(conn, run_id, healthy=False)
    _step(conn)
    assert beads_health.beads_health_status(conn, run_id)["state"] == "unhealthy"
    assert not any(_cards(conn, run_id).values()) and not _run_tasks(conn, run_id)


def test_a_restart_mid_creation_creates_no_duplicates(conn, tmp_path, monkeypatch):
    run_id = _start(conn, tmp_path)
    _settle_beads(conn, run_id)
    real, calls = kb.create_task, []

    def crash_on_second(*args, **kwargs):
        calls.append(kwargs.get("title"))
        if len(calls) == 2:
            raise RuntimeError("process died mid-creation")
        return real(*args, **kwargs)

    monkeypatch.setattr(kb, "create_task", crash_on_second)
    assert runs.run_step(conn).errors  # the step for this run rolled back
    assert not _run_tasks(conn, run_id) and not any(_cards(conn, run_id).values())

    monkeypatch.setattr(kb, "create_task", real)
    _step(conn)
    _step(conn)  # and again: nothing new
    cards = _cards(conn, run_id)
    assert len(_run_tasks(conn, run_id)) == 2 and all(cards.values())
    assert kb.parent_ids(conn, cards[B]) == [cards[A]]


def test_a_card_that_already_exists_is_kept_and_only_the_missing_one_is_created(conn, tmp_path):
    run_id = _start(conn, tmp_path)
    _settle_beads(conn, run_id)
    a_card = create_run_card(conn, run_id=run_id, issue_id=A, title="made before the restart")
    _step(conn)
    cards = _cards(conn, run_id)
    assert cards[A] == a_card and len(_run_tasks(conn, run_id)) == 2
    assert kb.parent_ids(conn, cards[B]) == [a_card]
    assert kb.get_task(conn, cards[B]).status == "todo"


def test_repair_rows_get_no_card_here(conn, tmp_path):
    run_id = _start(conn, tmp_path)
    _settle_beads(conn, run_id)
    conn.execute(
        "INSERT INTO epic_run_requirements (run_id, issue_id, title, repair_of, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 0, 0)", (run_id, f"{A}~repair", "Repair integration of A", A))
    conn.commit()
    _step(conn)
    cards = _cards(conn, run_id)
    assert cards[f"{A}~repair"] is None
    assert cards[A] and cards[B] and len(_run_tasks(conn, run_id)) == 2


def test_the_run_worker_assignee_honours_kanban_default_assignee(monkeypatch):
    from hermes_cli import config as config_mod
    monkeypatch.setattr(config_mod, "load_config_readonly", lambda: {"kanban": {"default_assignee": "runner"}})
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: (lambda name: name == "runner"))
    assert phase.run_worker_assignee() == "runner"
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: (lambda name: False))
    from hermes_cli.profiles import get_active_profile_name
    assert phase.run_worker_assignee() == (get_active_profile_name() or "default")


# --- The card body carries the Beads issue text (hermes-agent-dkt.62) ---------------------

def _start_with(conn, tmp_path, *issues):
    reader = FakeReader(list(issues))
    return _confirm(conn, _kwargs(tmp_path, reader)), reader


def _body_of(conn, run_id, issue_id):
    return kb.get_task(conn, _cards(conn, run_id)[issue_id]).body or ""


def test_the_card_body_carries_the_issues_description_design_and_notes(conn, tmp_path):
    run_id, _ = _start_with(conn, tmp_path, _issue(A, description="Run the barrier step before handing off.",
                                                   design="Poll every 5 s.", notes="The folder exists."),
                            _issue(B, deps=[A]))
    _settle_beads(conn, run_id)
    _step(conn)

    body = _body_of(conn, run_id, A)
    assert "Issue description (from Beads, frozen when the run was confirmed):\n" \
           "Run the barrier step before handing off." in body
    assert "Design (from Beads, frozen when the run was confirmed):\nPoll every 5 s." in body
    assert "Notes (from Beads, frozen when the run was confirmed):\nThe folder exists." in body
    assert body.index("Issue description") < body.index("Acceptance criteria:\n- it works")
    # B has no Beads text: no empty sections.
    b_body = _body_of(conn, run_id, B)
    assert "Acceptance criteria:" in b_body
    assert not any(label in b_body for label in ("Issue description", "Design (", "Notes ("))


def test_a_description_changed_after_confirmation_does_not_change_the_card(conn, tmp_path):
    run_id, reader = _start_with(conn, tmp_path, _issue(A, description="the confirmed instructions"))
    reader.issues[A]["description"] = "edited in Beads after the confirmation"
    _settle_beads(conn, run_id)
    _step(conn)
    body = _body_of(conn, run_id, A)
    assert "the confirmed instructions" in body and "edited in Beads" not in body


def test_a_long_description_is_truncated_with_an_explicit_marker(conn, tmp_path):
    from hermes_cli.kanban_db_context import _CTX_MAX_BODY_BYTES
    cap = phase.ISSUE_TEXT_CAP
    long_text = "a" * cap + "TAIL" + "b" * 500
    run_id, _ = _start_with(conn, tmp_path, _issue(A, description=long_text, notes="short notes"))
    _settle_beads(conn, run_id)
    _step(conn)

    body = _body_of(conn, run_id, A)
    full = f"{snapshot.get_snapshot(conn, run_id).path}/required-set.json"
    assert "a" * cap + f"\n[truncated: showing the first {cap} of {len(long_text)} characters; " \
                       f"the full text is in {full}]" in body and "TAIL" not in body
    # The cap is shared: the notes after a description that used it all are named, not dropped.
    assert ("Notes (from Beads, frozen when the run was confirmed):\n[truncated: showing the first 0 of 11 "
            f"characters; the full text is in {full}]") in body
    # The whole body fits what the worker context shows of it, criteria included.
    assert len(body) <= _CTX_MAX_BODY_BYTES and body.endswith("Scope: src/bd-a")
    assert "Acceptance criteria:\n- it works" in body
    frozen = json.loads((snapshot.get_snapshot(conn, run_id).path / "required-set.json").read_text())
    assert frozen[0]["description"] == long_text  # the snapshot keeps the whole text


def test_long_criteria_shrink_the_issue_text_budget_and_are_never_cut(conn, tmp_path):
    from hermes_cli.kanban_db_context import _CTX_MAX_BODY_BYTES
    run_id, _ = _start_with(conn, tmp_path, _issue(A))
    run = runs.get_run(conn, run_id)
    criteria = [{"id": f"{A}#c{n}", "text": f"criterion {n} " + "c" * 400, "probe": None} for n in range(10)]
    req = {"issue_id": A, "description": "d" * 5000, "criteria": criteria, "scope": ["src/a"], "depends_on": []}
    body = phase._body(run, A, req, snapshot_path="/snap")
    assert len(body) <= _CTX_MAX_BODY_BYTES
    assert all(f"- {c['text']}" in body for c in criteria) and body.endswith("Scope: src/a")
    assert "of 5000 characters; the full text is in /snap/required-set.json]" in body


def test_terms_from_before_issue_text_still_make_cards(conn, tmp_path):
    """A run confirmed before hermes-agent-dkt.62 has no description, design or notes in its terms
    (and an old snapshot none in required-set.json): its cards are made, without those sections."""
    run_id, _ = _start_with(conn, tmp_path, _issue(A, description="A's steps"), _issue(B, description="B's steps"))
    terms = json.loads(runs.get_run(conn, run_id)["terms"])
    for req in terms["required"]:
        if req["issue_id"] == A:
            for field in ("description", "design", "notes"):
                req.pop(field)
    with kb.write_txn(conn):
        conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps(terms), run_id))
    _settle_beads(conn, run_id)
    _step(conn)

    a_body, b_body = _body_of(conn, run_id, A), _body_of(conn, run_id, B)
    assert "Acceptance criteria:\n- it works" in a_body and "Issue description" not in a_body
    assert "Issue description (from Beads, frozen when the run was confirmed):\nB's steps" in b_body
    old_row = {"issue_id": A, "title": "t", "criteria": [{"id": f"{A}#c1", "text": "it works", "probe": None}],
               "scope": ["src/a"], "depends_on": []}
    run = runs.get_run(conn, run_id)
    assert phase._body(run, A, old_row) == (f"Beads issue {A} of epic {run['epic_id']}, in epic run {run_id}.\n\n"
                                            "Acceptance criteria:\n- it works\n\nScope: src/a")


# --- The card body carries the epic's own text (hermes-agent-dkt.65) -----------------------

EPIC_LABEL = "Epic description (from Beads, frozen when the run was confirmed):"


def test_the_card_body_carries_the_epics_description_after_the_issues_text(conn, tmp_path):
    reader = FakeReader([_issue(A, description="A's steps."), _issue(B, deps=[A])],
                        epic={"description": "The epic's purpose.", "notes": "Epic-wide rule."})
    run_id = _confirm(conn, _kwargs(tmp_path, reader))
    reader.epic_issue["description"] = "edited in Beads after the confirmation"
    _settle_beads(conn, run_id)
    _step(conn)

    for issue_id in (A, B):
        body = _body_of(conn, run_id, issue_id)
        assert f"{EPIC_LABEL}\nThe epic's purpose." in body and "edited in Beads" not in body
        assert "Epic notes (from Beads, frozen when the run was confirmed):\nEpic-wide rule." in body
        assert "Epic design" not in body  # empty: no section
        assert body.index(EPIC_LABEL) < body.index("Acceptance criteria:\n- it works")
    a_body = _body_of(conn, run_id, A)
    assert a_body.index("Issue description") < a_body.index(EPIC_LABEL)


def test_a_long_epic_text_is_cut_before_the_issue_text_and_criteria_stay_whole(conn, tmp_path):
    from hermes_cli.kanban_db_context import _CTX_MAX_BODY_BYTES
    run_id, _ = _start_with(conn, tmp_path, _issue(A))
    run = runs.get_run(conn, run_id)
    criteria = [{"id": f"{A}#c{n}", "text": f"criterion {n} " + "c" * 100, "probe": None} for n in range(5)]
    issue_text = "i" * 5800
    epic_text = "e" * 4000
    req = {"issue_id": A, "description": issue_text, "criteria": criteria, "scope": ["src/a"], "depends_on": []}
    body = phase._body(run, A, req, snapshot_path="/snap", epic={"description": epic_text})

    assert len(body) <= _CTX_MAX_BODY_BYTES
    assert issue_text in body  # the issue text arrives whole
    assert all(f"- {c['text']}" in body for c in criteria) and body.endswith("Scope: src/a")
    assert f"of {len(epic_text)} characters; the full text is in /snap/epic.json]" in body
    assert "e" * 4000 not in body

    # An issue text over its own cap keeps exactly that cap, epic or not; the epic gets what is left.
    req["description"] = "i" * (phase.ISSUE_TEXT_CAP + 500)
    alone = phase._body(run, A, req, snapshot_path="/snap")
    body = phase._body(run, A, req, snapshot_path="/snap", epic={"description": epic_text})
    assert len(body) <= _CTX_MAX_BODY_BYTES
    marker = f"[truncated: showing the first {phase.ISSUE_TEXT_CAP} of {phase.ISSUE_TEXT_CAP + 500} characters"
    assert marker in alone and marker in body
    assert all(f"- {c['text']}" in body for c in criteria)

    # When the room is too small for the whole issue text, the epic text is cut to nothing first.
    long_criteria = [{"id": f"{A}#c{n}", "text": f"criterion {n} " + "c" * 400, "probe": None} for n in range(8)]
    req.update(criteria=long_criteria, description="i" * 5000)
    body = phase._body(run, A, req, snapshot_path="/snap", epic={"description": epic_text})
    assert len(body) <= _CTX_MAX_BODY_BYTES
    assert all(f"- {c['text']}" in body for c in long_criteria) and body.endswith("Scope: src/a")
    assert "of 5000 characters; the full text is in /snap/required-set.json]" in body
    assert (f"{EPIC_LABEL}\n[truncated: showing the first 0 of {len(epic_text)} characters; "
            "the full text is in /snap/epic.json]") in body

    # With a short issue text the epic gets up to its own cap.
    req["description"] = "short"
    body = phase._body(run, A, req, snapshot_path="/snap", epic={"description": epic_text})
    assert "e" * phase.EPIC_TEXT_CAP + "\n[truncated: showing the first " \
           f"{phase.EPIC_TEXT_CAP} of {len(epic_text)} characters; the full text is in /snap/epic.json]" in body


def test_terms_from_before_the_epic_text_still_make_cards(conn, tmp_path):
    """A run confirmed before hermes-agent-dkt.65 has no ``epic_text`` in its terms (and no epic.json
    in its snapshot): its cards are made, without the epic sections."""
    reader = FakeReader([_issue(A, description="A's steps")], epic={"description": "The epic's purpose."})
    run_id = _confirm(conn, _kwargs(tmp_path, reader))
    terms = json.loads(runs.get_run(conn, run_id)["terms"])
    terms.pop("epic_text")
    with kb.write_txn(conn):
        conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps(terms), run_id))
    _settle_beads(conn, run_id)
    _step(conn)

    body = _body_of(conn, run_id, A)
    assert "Issue description (from Beads, frozen when the run was confirmed):\nA's steps" in body
    assert "Epic " not in body and "Acceptance criteria:\n- it works" in body


@pytest.mark.usefixtures("epic_beads_healthy")
def test_walking_skeleton_kickoff_to_a_claimable_first_card(conn, tmp_path):
    """The real kickoff, then the dispatcher tick's own run step (with every phase it installs):
    A's card is ready and claimable, and B's waits in ``todo`` on A's integration."""
    runs.unregister_run_phase(phase.PHASE_NAME)  # the tick installs it itself
    run_id = _start(conn, tmp_path)
    _settle_beads(conn, run_id)

    result = kbd._run_epic_run_step(conn)
    assert result is not None and not result.errors, result and result.errors
    cards = _cards(conn, run_id)
    assert all(cards.values())
    assert kb.get_task(conn, cards[A]).status == "ready"
    assert kb.get_task(conn, cards[B]).status == "todo"
    assert rel.readiness(conn, run_id)[B]["waiting_on"] == [f"{A} is not integrated yet"]

    assert kb.claim_task(conn, cards[A]) is not None
    assert kb.get_task(conn, cards[A]).status == "running"
    assert kb.claim_task(conn, cards[B]) is None
    assert kb.get_task(conn, cards[B]).status == "todo"
