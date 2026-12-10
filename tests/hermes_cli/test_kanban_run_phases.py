"""Run-phase order is explicit, and both entry points install the same phases (hermes-agent-dkt.51)."""

from __future__ import annotations

import pytest

from gateway import epic_run_executor as executor
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_delivery as rd
from hermes_cli import kanban_run_integrate as ri
from hermes_cli import kanban_run_phases as phases

# The order a run step runs the built-in phases in (the bead's list; ``run_release`` also reserves
# the Beads close; ``store_outage`` follows the health checks; the elapsed cap parks before
# ``run_incomplete``).
EXPECTED_ORDER = [
    "run_cards",
    "beads_health",
    "store_outage",
    "beads_claims",
    "run_handoff",
    "run_verify",
    "run_discoveries",
    "run_blocked",
    "run_integrate",
    "run_release",
    "run_delivery",
    "run_elapsed_cap",
    "run_incomplete",
    "chat_answers",
    "run_end_cleanup",  # ended runs only (hermes-agent-dkt.66)
]

_DICTS = (runs._PHASES, runs._PHASE_STATUSES, runs._PHASE_ORDER, runs._ACTION_RULES, chat._CONSUMERS,
          chat._NON_BLOCKING, rd._DELIVERED_HOOKS, ri._INTEGRATED_HOOKS, executor.DEFAULT_REGISTRY._handlers,
          executor.DEFAULT_OBSERVERS._handlers, executor.DEFAULT_OBSERVE_TARGETS._targets)


def _clear() -> None:
    for registry in _DICTS:
        registry.clear()


@pytest.fixture(autouse=True)
def empty_registries():
    saved = [dict(registry) for registry in _DICTS]
    _clear()
    try:
        yield
    finally:
        for registry, before in zip(_DICTS, saved):
            registry.clear()
            registry.update(before)


def _board_side() -> dict:
    """Everything the run step decides with: phases in run order (with their statuses and order),
    result rules, hooks and answer consumers."""
    return {
        "phases": [(name, runs._PHASES[name], runs._PHASE_STATUSES[name], runs._PHASE_ORDER.get(name))
                   for name in runs.phase_names()],
        "rules": dict(runs._ACTION_RULES),
        "consumers": dict(chat._CONSUMERS),
        "non_blocking": dict(chat._NON_BLOCKING),
        "delivered_hooks": dict(rd._DELIVERED_HOOKS),
        "integrated_hooks": dict(ri._INTEGRATED_HOOKS),
    }


def test_the_built_in_phases_run_in_their_explicit_order():
    phases.install_run_phases()
    assert runs.phase_names() == EXPECTED_ORDER
    assert list(phases.PHASE_ORDER) == EXPECTED_ORDER
    assert all(name in runs._PHASE_ORDER for name in runs._PHASES)  # no phase left unordered


def test_the_order_does_not_depend_on_which_installer_ran_first():
    from hermes_cli import kanban_epic_run_chat, kanban_run_delivery, kanban_run_release
    # The gateway used to install release, delivery and chat before the tick installed the rest.
    kanban_epic_run_chat.install()
    kanban_run_delivery.install()
    kanban_run_release.install()
    phases.install_run_phases()
    assert runs.phase_names() == EXPECTED_ORDER


def test_an_unordered_phase_runs_after_the_ordered_ones_in_registration_order():
    runs.register_run_phase("late_b", lambda ctx: None)
    runs.register_run_phase("late_a", lambda ctx: None)
    phases.install_run_phases()
    assert runs.phase_names() == [*EXPECTED_ORDER, "late_b", "late_a"]
    runs.register_run_phase("early", lambda ctx: None, order=0)
    assert runs.phase_names()[0] == "early"
    runs.unregister_run_phase("early")
    assert "early" not in runs._PHASE_ORDER


def test_the_dispatcher_and_the_gateway_install_the_same_phases(monkeypatch):
    # The dispatcher tick (all a standalone `hermes kanban daemon --force` runs).
    monkeypatch.setattr(runs, "run_step", lambda conn, startup=False: runs.RunStepResult())
    assert kbd._run_epic_run_step(None) is not None
    dispatcher = _board_side()
    assert [p[0] for p in dispatcher["phases"]] == EXPECTED_ORDER

    # The gateway executor's startup, from a clean slate.
    _clear()
    from gateway.epic_run_install import install_all
    install_all({})
    gateway = _board_side()
    assert gateway == dispatcher
    # The gateway alone adds the executor's handlers.
    assert {"claim", "close", "file", "observe", "publish", "deploy", "smoke"} <= executor.DEFAULT_REGISTRY.kinds()
