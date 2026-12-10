"""Everything the gateway's epic-run executor needs, installed at its startup (hermes-agent-dkt.51).

First the board side, from the same installer the dispatcher tick calls
(:func:`hermes_cli.kanban_run_phases.install_run_phases`), so the gateway and a standalone dispatcher
run the same phases in the same order. Then the executor's action handlers, observers and observe
targets, which only the gateway has: the Beads health read, the ``claim``, ``close`` and ``file``
writes, and the delivery adapters (staging targets from ``kanban.run_staging_targets``). Each of those
``install()`` calls also reinstalls its board side, which changes nothing: registration is idempotent
and the order is explicit.
"""

from __future__ import annotations

from typing import Any


def install_all(kanban_cfg: Any) -> None:
    """Install the board side, then the gateway executor's handlers (idempotent)."""
    from gateway import (epic_run_adapters, epic_run_beads_claims, epic_run_beads_close, epic_run_beads_health,
                         epic_run_discoveries)
    from hermes_cli.kanban_run_phases import install_run_phases
    install_run_phases()
    epic_run_beads_health.install()
    epic_run_beads_claims.install()
    epic_run_beads_close.install()
    epic_run_discoveries.install()
    epic_run_adapters.install_from_config(kanban_cfg)


__all__ = ["install_all"]
