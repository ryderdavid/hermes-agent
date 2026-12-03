"""A run worker's agent gets a model-call cap of its own (hermes-agent-dkt.76).

Run cards are not goal cards, so ``card_max_turns`` never applies, and the profile's chat
``agent.max_turns`` is unlimited by default. The owner freezes ``kanban.run_worker.max_iterations``
(or the route's own ``max_iterations``; default 100) into the attempt's Kanban context, and the
managed worker builds its agent with it. Ordinary cards and chats keep ``agent.max_turns``.

The managed worker's wiring and a looping worker stopping at the cap import ``run_agent``, so they
live in tests/agent/test_kanban_run_worker_iteration_cap.py (standalone-clone rule).
"""

from __future__ import annotations

import json
import sys

import pytest

from gateway.session_kanban import worker_max_iterations
from hermes_cli.kanban_budget import (DEFAULT_RUN_WORKER_MAX_ITERATIONS, is_iteration_cap_error,
                                      iteration_cap_error, run_worker_max_iterations)
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_routes as routes
from hermes_cli import kanban_epic_snapshot as snap
from tests.gateway.test_kanban_run_route_context import ROUTE, _run_card
from tests.gateway.test_kanban_run_worker_policy import CONFIG, _build, _claimed, kanban_home


def _config(run_worker=None, route=None):
    kanban = {**CONFIG["kanban"]}
    if run_worker is not None:
        kanban["run_worker"] = run_worker
    if route is not None:
        kanban["run_routes"] = {"route": route}
    return {**CONFIG, "kanban": kanban}


# ---- resolution ---------------------------------------------------------------------------------

def test_the_default_cap_is_100():
    assert DEFAULT_RUN_WORKER_MAX_ITERATIONS == 100
    assert run_worker_max_iterations(None) == run_worker_max_iterations({}) == 100


def test_run_worker_setting_then_route_override():
    assert run_worker_max_iterations({"run_worker": {"max_iterations": 40}}) == 40
    assert run_worker_max_iterations({"run_worker": {"max_iterations": 40}}, route_max_iterations=12) == 12


@pytest.mark.parametrize("bad", [0, -3, True, "50", 2.5])
def test_an_unreadable_setting_falls_back(bad):
    assert run_worker_max_iterations({"run_worker": {"max_iterations": bad}}) == 100


def test_a_route_entry_names_its_cap_and_a_bad_one_is_refused():
    kanban = {"run_routes": {"route": {**ROUTE, "max_iterations": 30}}}
    assert routes.route_max_iterations(kanban, "custom") == 30
    assert routes.route_max_iterations(kanban, "openai-codex") is None
    assert routes.route_max_iterations({"run_routes": {"route": ROUTE}}, "custom") is None
    specs, errors = routes.parse_allowlist({"run_routes": {"route": {**ROUTE, "max_iterations": 0}}})
    assert not specs and "max_iterations" in errors["custom"]


def test_the_owner_facing_text():
    assert iteration_cap_error(100) == "stopped after 100 model calls without a handoff"
    assert is_iteration_cap_error(iteration_cap_error(7))
    assert not is_iteration_cap_error("Iteration budget exhausted (7/7)")


# ---- frozen into the attempt --------------------------------------------------------------------

def _frame(policy):
    return {"policy": {"kanban_json": policy.kanban_json, "source": "kanban"}}


@pytest.mark.parametrize("run_worker, route, expected", [
    (None, None, 100),
    ({"max_iterations": 7}, None, 7),
    ({"max_iterations": 7}, {**ROUTE, "max_iterations": 12}, 12),
])
def test_a_run_card_freezes_its_cap(tmp_path, kanban_home, run_worker, route, expected):
    task, profile, shot = _run_card(tmp_path, kanban_home, "ornith:9b", "custom")
    try:
        policy = _build(task, profile, _config(run_worker, route))
        assert json.loads(policy.kanban_json)["max_iterations"] == expected
        # Not the session's chat cap, which stays unlimited.
        assert worker_max_iterations(_frame(policy), policy.max_turns) == expected
    finally:
        snap._unseal(shot.path)


def test_the_cap_does_not_follow_a_later_config_change(tmp_path, kanban_home, monkeypatch):
    task, profile, shot = _run_card(tmp_path, kanban_home, "ornith:9b", "custom")
    try:
        frame = _frame(_build(task, profile, _config({"max_iterations": 7})))
        changed = _config({"max_iterations": 500})
        monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda *a, **k: changed)
        monkeypatch.setattr("hermes_cli.config.load_config", lambda *a, **k: changed)
        assert worker_max_iterations(frame, sys.maxsize) == 7
    finally:
        snap._unseal(shot.path)


def test_an_ordinary_card_keeps_its_profile_cap(tmp_path, kanban_home):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with kbc.connect_closing() as conn:
        task, profile = _claimed(conn, kanban_home, workspace)
    policy = _build(task, profile, _config({"max_iterations": 7}))
    assert "max_iterations" not in json.loads(policy.kanban_json)
    assert worker_max_iterations(_frame(policy), 90) == 90
