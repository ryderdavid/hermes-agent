"""The built-in epic-run phases: their order and the one installer (hermes-agent-dkt.51).

A run step runs its phases in :data:`PHASE_ORDER`, whichever process installed them first. Each
phase module's ``install()`` registers its phase with ``order=PHASE_ORDER[name]``, and
:func:`install_run_phases` installs every built-in phase, result rule, hook and answer consumer.
Both entry points call it: the dispatcher tick (``kanban_db_dispatch._run_epic_run_step``, which is
all a standalone ``hermes kanban daemon --force`` runs) and the gateway executor's startup
(``gateway.epic_run_install``), so both decide alike on the same board. The gateway then adds the
executor's action handlers, which only it has.

The order, and why:

* ``run_cards`` first, so a new card's claim, dependency links and hold are settled in the same step.
* ``beads_health``, then ``store_outage`` (a Beads outage follows the health checks), before
  ``beads_claims`` reserves claims.
* ``run_handoff``, ``run_verify``: a worker's commit, then its verification.
* ``run_discoveries``, ``run_blocked``: discoveries a handoff reported, then the cards blocked on them.
* ``run_integrate``, then ``run_release`` (releases dependants and reserves the Beads close).
* ``run_delivery`` once integration and closes are settled.
* ``run_elapsed_cap`` (which parks), then ``run_incomplete``.
* ``chat_answers`` last; what an answer changes is acted on by the next step.
* ``run_end_cleanup`` runs only for runs that have ended (hermes-agent-dkt.66), so its place among
  the others is nominal.
"""

from __future__ import annotations

_ORDERED_NAMES = (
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
    "run_end_cleanup",
)

# Gaps of ten leave room for a later phase without renumbering.
PHASE_ORDER: dict[str, int] = {name: (i + 1) * 10 for i, name in enumerate(_ORDERED_NAMES)}


def install_run_phases() -> None:
    """Install every built-in run phase, result rule, hook and answer consumer (idempotent)."""
    from hermes_cli import (kanban_epic_run_beads_claims, kanban_epic_run_beads_health, kanban_epic_run_chat,
                            kanban_provider_outages, kanban_run_blocked, kanban_run_card_phase,
                            kanban_run_delivery, kanban_run_discoveries, kanban_run_handoff,
                            kanban_run_integrate, kanban_run_release, kanban_run_store_outage, kanban_run_verify)
    kanban_run_card_phase.install()  # one run card per required issue, once Beads is healthy (dkt.46)
    kanban_epic_run_beads_health.install()  # Beads health checks
    kanban_run_store_outage.install()  # store outages (dkt.9)
    kanban_epic_run_beads_claims.install()  # Beads claims (dkt.14)
    kanban_run_handoff.install()  # the run handoff's phase and commit rule (dkt.17)
    kanban_run_verify.install()  # verification of stamped handoffs (dkt.18)
    kanban_run_discoveries.install()  # filing handoff discoveries (dkt.19)
    kanban_run_blocked.install()  # cards blocked on a discovery (dkt.44)
    kanban_run_integrate.install()  # integration of accepted handoffs (dkt.21)
    kanban_run_release.install()  # releasing dependants and the Beads close (dkt.22)
    kanban_run_delivery.install()  # delivery, the receipt, the elapsed cap, incomplete runs, end cleanup (dkt.23, 24, 25, 48, 66)
    kanban_epic_run_chat.install()  # answers from the originating chat (dkt.26)
    kanban_provider_outages.install()  # outage offers: move the waiting issues, or retry (dkt.29)


__all__ = ["PHASE_ORDER", "install_run_phases"]
