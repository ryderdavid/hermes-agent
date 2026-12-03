"""A test-only provider fault inside a real run worker (hermes-agent-dkt.69).

Live acceptance (7.2 case 12) needs a provider quota error mid-attempt inside a real
``agent.managed_worker`` process, which a patch in the gateway cannot reach (the dispatcher strips
Hermes-owned ``PYTHONPATH`` entries from its workers). This driver wraps the worker agent's provider
request, the boundary :class:`hermes_cli.kanban_route_scripted_model.ScriptedAdapter` replaces:
requests before the ``on_call``-th go to the route's real provider; that one and every later one
raise what the Codex Responses client raises for a usage-limit 429. Everything after the raise is
real: the loop's retry and classification, the worker result, the outage record, the attempt end,
admission and the owner's chat offer.

It is installed only when the worker's own profile config.yaml carries, under ``kanban.run_worker``::

    test_fault:
      test_only: true        # the explicit flag; without it the block is refused
      kind: provider_quota
      on_call: 3             # the attempt's 1-based provider request that fails
      times: 1               # attempts of one card that fault (its recorded provider outages)

It is never in ``DEFAULT_CONFIG``, and it is refused on the default profile and for any card that is
not on an epic run.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

_log = logging.getLogger(__name__)

KINDS = ("provider_quota",)
MESSAGE = "The usage limit has been reached (test fault: kanban.run_worker.test_fault)"


class TestFaultProviderError(Exception):
    """The shape of the Codex Responses client's HTTP error: ``status_code`` and the JSON body."""

    __test__ = False  # not a pytest class

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(f"Error code: {status_code} - {message}")
        self.status_code = status_code
        self.body = {"error": {"code": code, "message": message}}


@dataclass(frozen=True)
class FaultSpec:
    kind: str
    on_call: int
    times: int = 1


def resolve(config: Any, home: Optional[str]) -> tuple[Optional[FaultSpec], Optional[str]]:
    """``(spec, None)`` when the profile asks for a fault and may have one, ``(None, refusal)`` when
    it asks and may not, ``(None, None)`` when it does not ask."""
    run_worker = ((config or {}).get("kanban") or {}).get("run_worker") if isinstance(config, dict) else None
    block = run_worker.get("test_fault") if isinstance(run_worker, dict) else None
    if block is None:
        return None, None
    if not isinstance(block, dict) or block.get("test_only") is not True:
        return None, "kanban.run_worker.test_fault needs test_only: true"
    if not home or Path(home).parent.name != "profiles":
        return None, "kanban.run_worker.test_fault is refused on the default profile"
    kind, on_call, times = block.get("kind"), block.get("on_call"), block.get("times", 1)
    if kind not in KINDS:
        return None, f"kanban.run_worker.test_fault.kind must be one of {', '.join(KINDS)}"
    if type(on_call) is not int or on_call < 1 or type(times) is not int or times < 1:
        return None, "kanban.run_worker.test_fault needs on_call and times as positive integers"
    return FaultSpec(kind, on_call, times), None


def _outages(db: str, task_id: str) -> int:
    with closing(sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id = ? AND kind = 'provider_outage'",
                            (task_id,)).fetchone()[0]


def install(agent: Any, spec: FaultSpec, *, db: str, task_id: str) -> bool:
    """Wrap ``agent``'s provider requests with ``spec``. False (nothing wrapped) once the card has
    faulted ``spec.times`` times, so the attempt after the owner's retry runs clean."""
    if _outages(db, task_id) >= spec.times:
        return False
    calls = {"n": 0, "depth": 0}

    def wrap(real):
        def request(*args, **kwargs):
            # One provider request, counted once: the streaming entry calls the plain one inside
            # (Codex passthrough), and both are wrapped.
            if calls["depth"]:
                return real(*args, **kwargs)
            calls["n"] += 1
            if calls["n"] >= spec.on_call:
                _log.warning("kanban test fault: provider request %d of card %s raises a quota 429",
                             calls["n"], task_id)
                raise TestFaultProviderError(429, "usage_limit_reached", MESSAGE)
            calls["depth"] += 1
            try:
                return real(*args, **kwargs)
            finally:
                calls["depth"] -= 1
        return request

    agent._interruptible_api_call = wrap(agent._interruptible_api_call)
    agent._interruptible_streaming_api_call = wrap(agent._interruptible_streaming_api_call)
    return True


def install_for_worker(agent: Any, frame: dict, context: dict) -> bool:
    """The managed worker's hook: install the profile's fault on a run card's agent, if asked and
    allowed. Read from the worker's own profile file (``frame['home']``), never the caller's. A
    refused block is logged and leaves the worker untouched."""
    from hermes_cli.config import read_user_config_raw
    home = frame.get("home")
    spec, refusal = resolve(read_user_config_raw(Path(home) / "config.yaml") if home else {}, home)
    if refusal:
        _log.error("kanban test fault refused: %s", refusal)
    if spec is None:
        return False
    from hermes_cli.kanban_run_cards import is_run_card
    if not is_run_card(context["task_id"], db_path=context.get("db")):
        return False
    return install(agent, spec, db=context["db"], task_id=context["task_id"])
