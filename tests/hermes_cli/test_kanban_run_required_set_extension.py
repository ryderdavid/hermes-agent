"""Answering a new-obligation question can extend the required set (hermes-agent-dkt.45).

Spec: beads-epic-runner design Decisions 2 and 12; requirements "Discoveries stay within the
confirmed scope" (scenario "A new obligation": the owner decides whether it joins the required set)
and "A person starts each run with one bound confirmation" (scenario "A material term changes").

Acceptance: answering yes produces a change proposal; confirming it adds exactly one requirement;
answering no files the item as a follow-up. Answers go through the chat's answer path and the
``chat_answers`` phase; filing goes through the real ``file`` executor action into a disposable
Beads repository (the discoveries tests' sandbox).
"""

from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_run_beads_health as beads_health
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_card_phase as card_phase
from hermes_cli import kanban_run_delivery as rd
from hermes_cli import kanban_run_discoveries as disc
from hermes_cli import kanban_run_scope as scope
from tests.hermes_cli.test_kanban_run_discoveries import Run, _execute, _executor, board, sandbox

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")
CHAT = "chat-dkt45"


@pytest.fixture
def world(board, sandbox, monkeypatch):
    """A run started from ``CHAT``, with the answer phase and the card phase installed."""
    monkeypatch.setattr(beads_health, "beads_admission_refusal", lambda conn, run_id: None)
    saved = dict(chat._CONSUMERS)
    chat.install()
    disc.install()  # again, after chat.install: the new-obligation consumers
    card_phase.install()
    run = Run(board, sandbox)
    home = kb.kanban_db_path().parent
    with kb.write_txn(board):
        board.execute("UPDATE epic_runs SET origin = ? WHERE id = ?",
                      (json.dumps({"session_id": CHAT, "home": str(home)}), run.run_id))
    run.home = home
    executor = _executor(sandbox)
    run.executor = executor
    try:
        yield run
    finally:
        executor.shutdown(wait=True)
        chat._CONSUMERS.clear()
        chat._CONSUMERS.update(saved)


def step(run, rounds=1):
    for _ in range(rounds):
        runs.run_step(run.conn)
        _execute(run.executor)
    runs.run_step(run.conn)


def epic(run, args, session=CHAT):
    return chat.run_command(args, session_ids={session}, home=str(run.home),
                            boards=[("default", kb.kanban_db_path())])


def questions(run, prefix):
    return [q for q in runs.list_questions(run.conn, run.run_id) if q["question_key"].startswith(prefix)]


def events(run, kind):
    return [json.loads(e["payload"]) for e in runs.list_events(run.conn, run.run_id) if e["kind"] == kind]


def requirement_ids(run):
    return [r[0] for r in run.conn.execute("SELECT issue_id FROM epic_run_requirements WHERE run_id = ? ORDER BY id",
                                           (run.run_id,))]


def obligation(run):
    """The worker on Login reports rate limiting as required; the owner is asked."""
    hid = run.handoff(run.card_a, [{"text": "Login needs rate limiting to be safe", "required": True,
                                    "scope": ["src/rate_limit.py"]}])
    did = disc.discovery_id(hid, f"{hid}.d1")
    step(run)
    (question,) = questions(run, disc.QUESTION_PREFIX)
    assert question["status"] == "pending"
    return did, question


# --------------------------------------------------------------------------
# Yes: a change proposal; confirm: exactly one requirement
# --------------------------------------------------------------------------

def test_yes_proposes_a_change_and_confirming_it_adds_exactly_one_requirement(world):
    run = world
    did, question = obligation(run)
    before_terms = runs.get_run(run.conn, run.run_id)["terms"]

    # Another chat cannot answer for the owner.
    assert epic(run, f"answer {question['id']} yes", session="someone-else") == "This chat has no unfinished epic run."
    reply = epic(run, f"answer {question['id']} yes, add it")
    assert reply.startswith(f"Answer recorded for question #{question['id']}"), reply
    step(run)

    # Yes produces a change proposal, and nothing else yet.
    (proposal,) = questions(run, scope.CONFIRM_PREFIX)
    (proposed,) = events(run, scope.PROPOSED_EVENT)
    assert proposal["question_key"] == scope.CONFIRM_PREFIX + proposed["digest"]
    assert proposal["status"] == "pending" and proposal["kind"] == "requirement_change"
    for words in ("add one required issue", "Login needs rate limiting", "src/rate_limit.py", "Answer confirm"):
        assert words in proposal["body"]
    assert proposed["change"]["terms_digest"] == scope.terms_digest(runs.get_run(run.conn, run.run_id))
    assert requirement_ids(run) == [run.a, run.b] and runs.get_run(run.conn, run.run_id)["terms"] == before_terms
    assert run.file_keys() == [] and run.filed(did) == []
    # Until it is settled, the proposal blocks publication.
    assert f"question #{proposal['id']} is unanswered" in rd.publish_blockers(run.conn, runs.get_run(run.conn, run.run_id))
    assert f"#{proposal['id']}: Proposed change" in epic(run, "status")

    epic(run, f"answer {proposal['id']} confirm")
    step(run, rounds=2)

    # Exactly one requirement: the filed issue, under the epic, with the discovery's scope and criterion.
    (issue,) = run.filed(did)
    new = issue["id"]
    assert run.show(new).get("parent") == run.epic
    assert requirement_ids(run) == [run.a, run.b, new]
    row = run.conn.execute("SELECT * FROM epic_run_requirements WHERE run_id = ? AND issue_id = ?",
                           (run.run_id, new)).fetchone()
    assert json.loads(row["scope"]) == ["src/rate_limit.py"] and row["repair_of"] is None
    terms = json.loads(runs.get_run(run.conn, run.run_id)["terms"])
    added = terms["required"][-1]
    assert [r["issue_id"] for r in terms["required"]] == [run.a, run.b, new]
    assert added["criteria"] == [{"id": f"{new}#c1", "text": "Login needs rate limiting to be safe",
                                  "probe": {"check": "Login needs rate limiting to be safe", "expected":
                                            "it holds on the delivered revision", "where": "observation",
                                            "observer": "owner"}}]
    # Recorded and digest-tracked, and visible in /epic status.
    (amended,) = events(run, scope.AMENDED_EVENT)
    assert amended["issue_id"] == new and amended["change_digest"] == proposed["digest"]
    assert amended["terms_digest_before"] == proposed["change"]["terms_digest"]
    assert amended["terms_digest_after"] == scope.terms_digest(runs.get_run(run.conn, run.run_id))
    assert amended["terms_digest_before"] != amended["terms_digest_after"]
    assert f"Added to scope by your confirmed change: {new}" in epic(run, "status")

    # Planned like the others: exactly one run card, delivery waits for it and will ask its observation.
    step(run, rounds=2)
    assert requirement_ids(run) == [run.a, run.b, new]
    assert len(run.filed(did)) == 1 and len(run.file_keys()) == 1
    (card,) = [r[0] for r in run.conn.execute("SELECT task_id FROM epic_run_requirements WHERE run_id = ? AND "
                                              "issue_id = ?", (run.run_id, new))]
    assert card and "Login needs rate limiting" in kb.get_task(run.conn, card).body
    assert [c["criterion_id"] for c in rd.criteria(runs.get_run(run.conn, run.run_id), "observation", [new])] == [
        f"{new}#c1"]
    assert f"{new} is not integrated" in rd.publish_blockers(run.conn, runs.get_run(run.conn, run.run_id))


# --------------------------------------------------------------------------
# No: a follow-up
# --------------------------------------------------------------------------

def test_answering_no_files_the_item_as_a_follow_up(world):
    run = world
    did, question = obligation(run)
    before_terms = runs.get_run(run.conn, run.run_id)["terms"]

    epic(run, f"answer {question['id']} no, not for this run")
    step(run, rounds=2)

    assert questions(run, scope.CONFIRM_PREFIX) == [] and events(run, scope.PROPOSED_EVENT) == []
    row = disc.get_discovery(run.conn, did)
    assert (row["kind"], row["status"]) == (disc.FOLLOW_UP, disc.FILED)
    (issue,) = run.filed(did)
    assert issue["id"] == row["beads_id"] and run.show(issue["id"]).get("parent") == run.epic
    assert requirement_ids(run) == [run.a, run.b]
    assert runs.get_run(run.conn, run.run_id)["terms"] == before_terms
    assert events(run, scope.AMENDED_EVENT) == [] and "Added to scope" not in epic(run, "status")
    (declined,) = events(run, scope.DECLINED_EVENT)
    assert declined["discovery_id"] == did


def test_a_proposal_not_confirmed_files_a_follow_up_and_adds_nothing(world):
    run = world
    did, question = obligation(run)
    epic(run, f"answer {question['id']} yes")
    step(run)
    (proposal,) = questions(run, scope.CONFIRM_PREFIX)

    epic(run, f"answer {proposal['id']} actually no, leave it out")
    step(run, rounds=2)

    assert disc.get_discovery(run.conn, did)["kind"] == disc.FOLLOW_UP and len(run.filed(did)) == 1
    assert requirement_ids(run) == [run.a, run.b] and events(run, scope.CONFIRMED_EVENT) == []
    assert events(run, scope.AMENDED_EVENT) == []


# --------------------------------------------------------------------------
# A material term changes before the confirmation is applied
# --------------------------------------------------------------------------

def test_a_confirmation_made_against_changed_terms_asks_again(world):
    run = world
    did, question = obligation(run)
    epic(run, f"answer {question['id']} yes")
    step(run)
    (first,) = questions(run, scope.CONFIRM_PREFIX)
    # The terms change meanwhile (a route change, say).
    terms = json.loads(runs.get_run(run.conn, run.run_id)["terms"])
    terms["required"][0]["route"] = {"provider": "openai-codex", "model": "gpt-5.5"}
    with kb.write_txn(run.conn):
        run.conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (runs._canonical(terms), run.run_id))

    epic(run, f"answer {first['id']} confirm")
    step(run, rounds=2)

    # The earlier confirmation adds nothing; the change is proposed again against the current terms.
    assert requirement_ids(run) == [run.a, run.b] and run.filed(did) == []
    old, again = questions(run, scope.CONFIRM_PREFIX)
    assert old["id"] == first["id"] and again["status"] == "pending"
    assert "terms changed" in again["body"] and "openai-codex/gpt-5.5" in again["body"]

    epic(run, f"answer {again['id']} confirm")
    step(run, rounds=2)
    (issue,) = run.filed(did)
    assert requirement_ids(run) == [run.a, run.b, issue["id"]]
    assert len(events(run, scope.AMENDED_EVENT)) == 1
