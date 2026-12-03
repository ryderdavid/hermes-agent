"""Acceptance 7.2: a provider quota error mid-attempt (hermes-agent-dkt.36).

Spec: beads-epic-runner tasks.md 7.2; design Decision 15 and durability decision 1; requirement
"No silent fallback between providers", scenario "A subscription quota runs out".

Two issues on the Codex route. Issue 1's worker has already run tool rounds (it edited and tested)
when the route's quota wall ends its turn; issue 2 has not started. The provider is faked at the
transport boundary (the Codex Responses 429 the client raises, read by Hermes's real classifier);
the failed turn goes through the real worker path, the dispatcher's dead-worker sweep, run
admission, a gateway restart and the chat answer. No provider is called.
"""

from __future__ import annotations

import json

import pytest

from gateway import session_kanban
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_run_routes as rr
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_provider_outages as po
from hermes_cli import kanban_run_admission as adm
from hermes_cli.kanban_interruptions import free_interruption_count
from tests.hermes_cli.epic_run_invariants import WriterGuard, assert_invariants, end_causes
from tests.hermes_cli.test_kanban_provider_outages import (  # fixtures
    CLAUDE, CODEX, CODEX_QUOTA, _answer, _kwargs, _messages, _qualify, _start, _turn_failure, conn, installed,
    kanban_home, outages_installed, resolved, worker,
)

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")


def _mid_attempt_quota():
    """The turn ran two tool rounds (an edit and a test run), then the next model call hit the wall."""
    result = _turn_failure(CODEX_QUOTA, CODEX["provider"])
    result["messages"] = [
        {"role": "user", "content": "work"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {
            "name": "write_file", "arguments": json.dumps({"path": "lib/a.py", "content": "x = 1\n"})}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {
            "name": "terminal", "arguments": json.dumps({"command": "python3 -m unittest"})}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "OK"},
    ]
    result["api_calls"] = 3
    return result


def test_provider_quota_error_mid_attempt(conn, tmp_path, resolved, worker, outages_installed, monkeypatch):
    _qualify(conn, CODEX)
    _qualify(conn, CLAUDE)
    run_id, cards = _start(conn, _kwargs(tmp_path, issues=("bd-1", "bd-2")))
    guard = WriterGuard(monkeypatch, conn, run_id)

    first = worker.claim(cards["bd-1"])
    agent = worker(first, _mid_attempt_quota())
    assert agent.calls == 1  # the quota wall is not retried in place
    assert session_kanban.worker_exit_code(kb.kanban_db_path(), {
        "task_id": first.id, "run_id": first.current_run_id, "claim_lock": first.claim_lock,
    }) == kb.KANBAN_RATE_LIMIT_EXIT_CODE
    kbd.detect_crashed_workers(conn)  # the dead-worker sweep books the attempt end

    outage_id = f"outage-{run_id}-1"
    (end,) = end_causes(conn, first.id)
    assert end["cause"] == "confirmed_provider_outage" and end["outage_id"] == outage_id and end["charged"] is False
    assert free_interruption_count(conn, first.id) == 1

    # The route's cards wait, across ticks and a gateway restart, and no other provider is used.
    for startup in (False, True):
        runs.run_step(conn, startup=startup)
        for issue in ("bd-1", "bd-2"):
            refusal = adm.check_claim(conn, cards[issue])
            assert refusal.reason == po.PROVIDER_OUTAGE and outage_id in refusal.detail
            assert kb.claim_task(conn, cards[issue]) is None
    terms = json.loads(runs.get_run(conn, run_id)["terms"])
    assert {rr.route_for(terms, i)["provider"] for i in ("bd-1", "bd-2")} == {CODEX["provider"]}
    assert len(_messages(conn, run_id)) == 1  # one offer, not repeated by the restart
    assert len(po.outages(conn, run_id)) == 1

    # The owner says retry: the hold lifts, and issue 1 gets exactly one fresh attempt on its route.
    _answer(conn, run_id, "retry")
    second = kb.claim_task(conn, cards["bd-1"])
    assert second is not None and second.current_run_id != first.current_run_id
    assert rr.attempt_route(conn, second.current_run_id)["provider"] == CODEX["provider"]
    assert kb.claim_task(conn, cards["bd-1"]) is None

    assert [t for t, _ in guard.claims] == [cards["bd-1"], cards["bd-1"]]
    assert_invariants(conn, run_id, guard, {cards["bd-1"]: 0, cards["bd-2"]: 0})
