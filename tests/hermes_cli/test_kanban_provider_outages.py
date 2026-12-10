"""Provider outages need evidence; no silent fallback (hermes-agent-dkt.29, task 6.3).

Spec: beads-epic-runner, design Decision 15 ("Provider outages need evidence"); requirements
"A provider outage is free only with evidence" and "No silent fallback between providers".

The provider is faked at the transport boundary: each fake raises the error its transport
raises (a Codex Responses 429 usage limit, the Claude subscription plugin's status-coded
errors, Antigravity ACP's startup sign-in failure), Hermes's real classifier reads it, and the
failed turn reaches the real worker path (``gateway.session_kanban.run_worker_turns``), the
dispatcher's dead-worker sweep, run admission and the chat answers. No provider is called.
"""

from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from agent import kanban_turn_recovery as recovery
from agent.error_classifier import classify_api_error
from gateway import session_kanban
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_run_routes as rr
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_provider_outages as po
from hermes_cli import kanban_run_admission as adm
from hermes_cli.auth_constants import AuthError
from hermes_cli.kanban_interruptions import free_interruption_count
from tests.hermes_cli.test_kanban_epic_run_routes import (  # conn, kanban_home, resolved: fixtures
    CLAUDE, CODEX, _kwargs, _qualify, _start, conn, installed, kanban_home, resolved,
)

# These tests claim run cards but are not about Beads.
pytestmark = pytest.mark.usefixtures("epic_beads_healthy")

_LOCK = f"{kb._host_prefix()}outage"


# --- Fakes at the transport boundary ---------------------------------------------------------

class CodexResponsesError(Exception):
    """What the Codex Responses client raises for an HTTP error (status, JSON body)."""

    def __init__(self, status_code, code, message):
        super().__init__(f"Error code: {status_code} - {message}")
        self.status_code = status_code
        self.body = {"error": {"code": code, "message": message}}


class ClaudeAPIError(RuntimeError):
    """The Claude subscription plugin's error for a native-answered failure (read-only plugin:
    same class name and ``status_code`` contract, ``NATIVE_ERROR_STATUS``)."""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class ClaudeCodeLoggedOut(RuntimeError):
    status_code = 401


class ClaudeCodeMissing(RuntimeError):
    status_code = 503


def _turn_failure(exc, provider):
    """The failed turn the conversation loop returns for a transport error it gave up on."""
    classified = classify_api_error(exc, provider=provider, model="m")
    return {"failed": True, "completed": False, "error": str(exc), "final_response": str(exc),
            "failure_reason": classified.reason.value, "failure_retryable": bool(classified.retryable),
            "messages": [{"role": "user", "content": "work"}]}


CODEX_QUOTA = CodexResponsesError(429, "usage_limit_reached", "The usage limit has been reached")
GENERIC = RuntimeError("Connection reset while reading the response stream")


# --- Recognition ------------------------------------------------------------------------------

@pytest.mark.parametrize("exc, provider, kind", [
    (CODEX_QUOTA, "openai-codex", po.QUOTA),
    (CodexResponsesError(401, "invalid_token", "Your session has expired, sign in again"), "openai-codex",
     po.SIGN_IN),
    (ClaudeAPIError("Native API error: You've hit your session limit", 429),
     "claude-subscription-directsdk-experimental", po.QUOTA),
    (ClaudeAPIError("Native API error: credit balance too low", 402),
     "claude-subscription-directsdk-experimental", po.QUOTA),
    (ClaudeAPIError("Native API error: overloaded", 529), "claude-subscription-directsdk-experimental",
     po.VENDOR),
    (GENERIC, "openai-codex", None),
])
def test_turn_failures_map_to_quota_sign_in_vendor_or_nothing(exc, provider, kind):
    error = po.recognise_result(_turn_failure(exc, provider))
    assert error.kind == kind and error.recognised is (kind is not None)
    assert error.evidence.startswith(error.reason)
    assert po.recognise_result({"completed": True, "final_response": "done"}) is None


def test_errors_before_the_turn_map_by_their_transport():
    from agent.transports.antigravity_acp import AntigravityWorkerError
    from hermes_cli.auth import CODEX_RATE_LIMITED_CODE

    acp = po.recognise_exception(AntigravityWorkerError("auth", "Antigravity is not signed in"))
    assert (acp.kind, acp.reason) == (po.SIGN_IN, "antigravity_auth")
    assert po.recognise_exception(AntigravityWorkerError("turn", "turn failed")).kind is None
    wrapped = RuntimeError("agent construction failed")
    wrapped.__cause__ = ClaudeCodeLoggedOut("Claude Code is installed but has no usable login")
    assert po.recognise_exception(wrapped, provider="claude-subscription-directsdk-experimental").kind == po.SIGN_IN
    assert po.recognise_exception(ClaudeCodeMissing("Claude Code is not installed")).kind is None
    assert po.recognise_exception(AuthError("429", code=CODEX_RATE_LIMITED_CODE)).kind == po.QUOTA
    assert po.recognise_exception(AuthError("expired", relogin_required=True)).kind == po.SIGN_IN
    assert po.recognise_exception(GENERIC).kind is None


# --- The worker path ----------------------------------------------------------------------------

class _Agent:
    session_id = "s1"
    provider, model = CODEX["provider"], CODEX["model"]

    def __init__(self, result):
        self.result, self.calls = result, 0
        self._session_db = self

    def get_messages_as_conversation(self, _sid):
        return []

    def run_conversation(self, message, conversation_history=None, turn_author=None):
        self.calls += 1
        return dict(self.result)


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


@pytest.fixture
def worker(conn, monkeypatch):
    """``run(task_id, result)``: claim the card, run its worker's turn to ``result`` through the
    real worker path, then leave the attempt with a dead worker for the sweep."""
    monkeypatch.setattr("agent.skill_commands.build_preloaded_skills_prompt", lambda *a, **k: ("", [], []))
    monkeypatch.setattr(recovery, "RECOVERY_DELAYS_SECONDS", (0.0,))
    monkeypatch.delenv("HERMES_KANBAN_TURN_RECOVERY", raising=False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")

    def claim(task_id):
        task = kb.claim_task(conn, task_id, claimer=_LOCK)
        assert task is not None
        with kb.write_txn(conn):
            kb._append_event(conn, task_id, "worker_bound", {"pid": os.getpid(), "claim_lock": task.claim_lock},
                             run_id=task.current_run_id)
        return task

    def run(task, result):
        context = {"db": str(kb.kanban_db_path()), "task_id": task.id, "run_id": task.current_run_id,
                   "claim_lock": task.claim_lock, "skills": [], "context": "", "goal_mode": False,
                   "goal_text": "g", "goal_max_turns": 2, "run_worker": {"run_id": "boundary"}}
        frame = {"text": "work", "policy": {"kanban_json": json.dumps(context)}}
        agent = _Agent(result)
        session_kanban.run_worker_turns(agent, frame, [])
        kbd._set_worker_pid(conn, task.id, _dead_pid())
        old = int(time.time()) - 600
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET started_at = ? WHERE id = ?", (old, task.current_run_id))
            conn.execute("UPDATE tasks SET started_at = ? WHERE id = ?", (old, task.id))
        return agent

    run.claim = claim
    return run


@pytest.fixture
def outages_installed(monkeypatch):
    """The outage hold and the offer's answer consumers (``epic_beads_healthy`` keeps the default
    checks from installing)."""
    monkeypatch.setitem(adm._CHECKS, po.CHECK_NAME, (po.PROVIDER_OUTAGE, po.admission_check))
    monkeypatch.setitem(chat._CONSUMERS, po.OFFER_PREFIX, po._consume_offer)
    monkeypatch.setitem(chat._CONSUMERS, po.CONFIRM_PREFIX, po._consume_confirmation)


def _end_cause(conn, attempt):
    return json.loads(conn.execute("SELECT metadata FROM task_runs WHERE id = ?", (attempt,)).fetchone()[0])["end_cause"]


def _messages(conn, run_id):
    return conn.execute("SELECT * FROM epic_run_messages WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()


def _consume(conn, run_id):
    """The run step's answer phase, for this run alone."""
    with kb.write_txn(conn):
        ctx = runs.RunStepContext(conn=conn, run=runs.get_run(conn, run_id), now=int(time.time()),
                                  startup=False, result=runs.RunStepResult())
        chat.consume_answers(ctx)


def _answer(conn, run_id, text):
    question = chat.pending_questions(conn, run_id)[-1]
    assert chat.answer_question(conn, run_id, text, question_id=question["id"])["outcome"] == "applied"
    _consume(conn, run_id)
    return question


# --- Acceptance: a forced quota error -----------------------------------------------------------

def test_a_forced_quota_error_is_a_free_outage_that_holds_its_route_and_offers_one_move(
        conn, tmp_path, resolved, worker, outages_installed):
    _qualify(conn, CODEX)
    _qualify(conn, CLAUDE)
    run_id, cards = _start(conn, _kwargs(tmp_path, issues=("bd-1", "bd-2", "bd-3")))
    one, two = worker.claim(cards["bd-1"]), worker.claim(cards["bd-2"])

    # Both running attempts hit the subscription's quota wall.
    for task in (one, two):
        agent = worker(task, _turn_failure(CODEX_QUOTA, CODEX["provider"]))
        assert agent.calls == 1  # a quota wall is not retried in place
        assert session_kanban.worker_exit_code(kb.kanban_db_path(), {
            "task_id": task.id, "run_id": task.current_run_id, "claim_lock": task.claim_lock,
        }) == kb.KANBAN_RATE_LIMIT_EXIT_CODE
    kbd.detect_crashed_workers(conn)

    # Not charged, and both attempts carry the one outage ID of this incident on this route.
    outage_id = f"outage-{run_id}-1"
    for task in (one, two):
        end = _end_cause(conn, task.current_run_id)
        assert end["cause"] == "confirmed_provider_outage" and end["outage_id"] == outage_id
        assert end["charged"] is False
        assert kb.get_task(conn, task.id).consecutive_failures == 0
    assert free_interruption_count(conn, one.id) == 1
    [opened] = po.outages(conn, run_id)
    assert opened["route"] == CODEX and opened["kind"] == po.QUOTA and opened["open"]
    assert "usage limit" in opened["evidence"].lower()

    # The route's cards wait, the retried ones and the one never started alike; no other provider is used.
    for issue in ("bd-1", "bd-2", "bd-3"):
        refusal = adm.check_claim(conn, cards[issue])
        assert refusal.reason == po.PROVIDER_OUTAGE and outage_id in refusal.detail
        assert kb.claim_task(conn, cards[issue], claimer=_LOCK) is None
    terms = json.loads(runs.get_run(conn, run_id)["terms"])
    assert {rr.route_for(terms, i)["provider"] for i in ("bd-1", "bd-2", "bd-3")} == {CODEX["provider"]}

    # One message, offering to move the waiting issues to another qualified route.
    [offer] = _messages(conn, run_id)
    assert offer["kind"] == "question"
    assert "bd-1, bd-2, bd-3" in offer["body"] and f"{CLAUDE['provider']}/{CLAUDE['model']}" in offer["body"]

    # The owner accepts: the move is proposed, and nothing changes until it is confirmed.
    _answer(conn, run_id, f"{CLAUDE['provider']}/{CLAUDE['model']}")
    assert rr.route_for(json.loads(runs.get_run(conn, run_id)["terms"]), "bd-1") == CODEX
    confirm = chat.pending_questions(conn, run_id)
    assert len(confirm) == 1 and confirm[0]["question_key"].startswith(po.CONFIRM_PREFIX)
    assert kb.claim_task(conn, cards["bd-1"], claimer=_LOCK) is None
    _answer(conn, run_id, "confirm")

    terms = json.loads(runs.get_run(conn, run_id)["terms"])
    assert all(rr.route_for(terms, i) == CLAUDE for i in ("bd-1", "bd-2", "bd-3"))
    assert not po.outages(conn, run_id)[0]["open"]  # nothing waits on the route any more
    task = kb.claim_task(conn, cards["bd-1"], claimer=_LOCK)
    assert task is not None and rr.attempt_route(conn, task.current_run_id)["provider"] == CLAUDE["provider"]


def test_retry_lifts_the_hold_and_a_new_incident_gets_a_new_outage_id(
        conn, tmp_path, resolved, worker, outages_installed):
    _qualify(conn, CODEX)
    run_id, cards = _start(conn, _kwargs(tmp_path, issues=("bd-1",)))
    worker(worker.claim(cards["bd-1"]), _turn_failure(CODEX_QUOTA, CODEX["provider"]))
    kbd.detect_crashed_workers(conn)
    assert adm.check_claim(conn, cards["bd-1"]).reason == po.PROVIDER_OUTAGE

    _answer(conn, run_id, "lunch")  # not a route: asked again, still waiting
    assert adm.check_claim(conn, cards["bd-1"]).reason == po.PROVIDER_OUTAGE
    assert "'lunch' is not a route" in chat.pending_questions(conn, run_id)[0]["body"]
    _answer(conn, run_id, "retry")
    assert adm.check_claim(conn, cards["bd-1"]) is None

    second = worker.claim(cards["bd-1"])
    worker(second, _turn_failure(CodexResponsesError(401, "invalid_token", "sign in again"), CODEX["provider"]))
    kbd.detect_crashed_workers(conn)
    end = _end_cause(conn, second.current_run_id)
    assert end["cause"] == "confirmed_provider_outage" and end["outage_id"] == f"outage-{run_id}-2"
    assert po.outages(conn, run_id)[-1]["kind"] == po.SIGN_IN


def test_owner_retry_lifts_the_rate_limit_cooldown_for_the_waiting_card(
        conn, tmp_path, resolved, worker, outages_installed, monkeypatch):
    """hermes-agent-dkt.74: after ``retry`` the card is spawnable at once, not five minutes later."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    _qualify(conn, CODEX)
    run_id, cards = _start(conn, _kwargs(tmp_path, issues=("bd-1",)))
    worker(worker.claim(cards["bd-1"]), _turn_failure(CODEX_QUOTA, CODEX["provider"]))
    kbd.detect_crashed_workers(conn)
    assert kbd.check_respawn_guard(conn, cards["bd-1"]) == "rate_limit_cooldown"

    _answer(conn, run_id, "retry")
    assert adm.check_claim(conn, cards["bd-1"]) is None
    assert kbd.check_respawn_guard(conn, cards["bd-1"]) is None
    assert "without the rate-limit cooldown" in _messages(conn, run_id)[-1]["body"]

    # A new rate-limited end AFTER the retry cools down again: the answer covers one incident only.
    second = worker.claim(cards["bd-1"])
    worker(second, _turn_failure(CODEX_QUOTA, CODEX["provider"]))
    kbd.detect_crashed_workers(conn)
    with kb.write_txn(conn):  # the new end lands strictly after the retry event's second
        conn.execute("UPDATE task_runs SET ended_at = ended_at + 2 WHERE id = ?", (second.current_run_id,))
    assert kbd.check_respawn_guard(conn, cards["bd-1"]) == "rate_limit_cooldown"


def test_a_declined_move_changes_nothing_and_offers_it_again(conn, tmp_path, resolved, worker, outages_installed):
    _qualify(conn, CODEX)
    _qualify(conn, CLAUDE)
    run_id, cards = _start(conn, _kwargs(tmp_path, issues=("bd-1",)))
    worker(worker.claim(cards["bd-1"]), _turn_failure(CODEX_QUOTA, CODEX["provider"]))
    kbd.detect_crashed_workers(conn)

    _answer(conn, run_id, f"{CLAUDE['provider']} {CLAUDE['model']}")
    _answer(conn, run_id, "no")

    assert rr.route_for(json.loads(runs.get_run(conn, run_id)["terms"]), "bd-1") == CODEX
    assert adm.check_claim(conn, cards["bd-1"]).reason == po.PROVIDER_OUTAGE
    [again] = chat.pending_questions(conn, run_id)
    assert again["question_key"].startswith(po.OFFER_PREFIX) and "was not confirmed" in again["body"]


# --- Acceptance: a forced generic error -----------------------------------------------------------

def test_a_forced_generic_error_holds_only_that_attempt(conn, tmp_path, resolved, worker, outages_installed):
    _qualify(conn, CODEX)
    _qualify(conn, CLAUDE)
    run_id, cards = _start(conn, _kwargs(tmp_path, issues=("bd-1", "bd-2")))
    task = worker.claim(cards["bd-1"])
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET consecutive_failures = 1 WHERE id = ?", (task.id,))

    worker(task, _turn_failure(GENERIC, CODEX["provider"]))
    kbd.detect_crashed_workers(conn)

    held = kb.get_task(conn, task.id)
    assert held.status == "blocked" and held.consecutive_failures == 1  # held, not charged
    end = _end_cause(conn, task.current_run_id)
    assert end["cause"] == "ambiguous" and end["retry"] is False and end["charged"] is False
    assert "unrecognised provider error" in end["detail"] and "Connection reset" in end["detail"]
    kb.recompute_ready(conn)
    assert kb.get_task(conn, task.id).status == "blocked"  # not retried
    # No outage, no message, no move: the route still admits its other cards, on the same provider.
    assert po.outages(conn, run_id) == [] and _messages(conn, run_id) == []
    assert adm.check_claim(conn, cards["bd-2"]) is None
    assert rr.route_for(json.loads(runs.get_run(conn, run_id)["terms"]), "bd-1") == CODEX


def test_an_ordinary_card_records_nothing(conn):
    tid = kb.create_task(conn, title="ordinary", assignee="worker")
    task = kb.claim_task(conn, tid, claimer=_LOCK)
    with kb.write_txn(conn):
        error = po.recognise_result(_turn_failure(CODEX_QUOTA, "openai-codex"))
        assert po.record_attempt_error(conn, tid, task.current_run_id, error) is None
        unrecognised = po.recognise_result(_turn_failure(GENERIC, "openai-codex"))
        assert po.record_attempt_error(conn, tid, task.current_run_id, unrecognised) is None
    kinds = {r[0] for r in conn.execute("SELECT kind FROM task_events WHERE task_id = ?", (tid,))}
    assert not kinds & {"provider_outage", po.UNRECOGNISED_EVENT}


def test_the_default_checks_include_the_outage_check(monkeypatch):
    monkeypatch.setattr(adm, "_DEFAULT_CHECKS_INSTALLED", False)
    monkeypatch.setattr(adm, "_CHECKS", {})
    adm._registered_checks()
    assert adm._CHECKS[po.CHECK_NAME][0] == po.PROVIDER_OUTAGE
