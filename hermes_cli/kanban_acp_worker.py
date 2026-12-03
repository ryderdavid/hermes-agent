"""The dispatcher's worker for a run card in the external-agent lane (hermes-agent-dkt.52).

Design Decision 15 of ``beads-epic-runner`` ("Antigravity through ACP"). The dispatcher claims a run
card as usual: the claim opens the attempt and records its confirmed route
(:func:`hermes_cli.kanban_epic_run_routes.apply_attempt_route`). :func:`worker_module` then picks the
process ``_default_spawn`` starts. A host-tools card (and an ordinary card) gets the owner client, as
before. A card whose attempt's route is in the external-agent lane gets this module instead, run as
``python -m hermes_cli.kanban_acp_worker`` in its checkout, with the same claim binding in its
environment (``HERMES_KANBAN_TASK``/``_RUN_ID``/``_CLAIM_LOCK``/``_DB``). Its PID is the attempt's
worker PID, so the dispatcher's sweeps, reclaim and the attempt process tree treat it like any worker.

The worker:

1. checks that its attempt still holds the card and that the attempt's route is the Antigravity ACP
   adapter, records the run-worker boundary (:func:`hermes_cli.kanban_run_worker.prepare_boundary`)
   and writes the card's context as the prompt file;
2. runs one :class:`~agent.transports.antigravity_acp_run_worker.AcpRunAttempt` turn, heartbeating
   the claim, while a monitor ends it when the attempt loses the card or a stop is recorded;
3. on ``SIGTERM`` (a cancel: ``reclaim_task`` writes the durable stop, then signals this PID) kills
   ``agy``'s whole process tree at once, without waiting for ``agy`` to end the turn;
4. records the attempt's ``worker_result`` (and a provider error, as the host-tools worker does) and
   exits. ``agy`` saved the run handoff through the Hermes MCP server; once this process is gone the
   run's handoff phase reserves the runner's commit, exactly as for a host-tools worker.
"""
# Spawned as a bare ``sys.executable -m``, like hermes_cli.kanban_worker_client: the bootstrap
# selects the committed environment first. Only then: the dispatcher imports :func:`worker_module`.
if __name__ == "__main__":
    try:
        import hermes_bootstrap
    except ModuleNotFoundError as exc:
        if exc.name != "hermes_bootstrap" and not "hermes_bootstrap".startswith(f"{exc.name}."):
            raise

import json
import logging
import os
import signal
import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

_log = logging.getLogger(__name__)

EXTERNAL_AGENT_LANE = "external-agent"
ACP_WORKER_MODULE = "hermes_cli.kanban_acp_worker"
HOST_WORKER_MODULE = "hermes_cli.kanban_worker_client"
HEARTBEAT_SECONDS = 60.0
MONITOR_SECONDS = 1.0
KILL_GRACE_SECONDS = 1.0


class AcpWorkerError(RuntimeError):
    pass


def _read_only(db_path: os.PathLike | str) -> sqlite3.Connection:
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def worker_module(task: Any, board: Optional[str] = None) -> str:
    """The module the dispatcher's worker runs for ``task``'s current attempt: this one when the
    attempt's confirmed route is in the external-agent lane, else the owner client."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_epic_run_routes import attempt_route
    if getattr(task, "current_run_id", None) is None:
        return HOST_WORKER_MODULE
    path = kb.kanban_db_path(board=board)
    if not Path(path).exists():
        return HOST_WORKER_MODULE
    with closing(_read_only(path)) as conn:
        route = attempt_route(conn, task.current_run_id)
    return ACP_WORKER_MODULE if route and route.get("lane") == EXTERNAL_AGENT_LANE else HOST_WORKER_MODULE


class AcpCardWorker:
    """One external-agent attempt of a run card, bound to its claim."""

    def __init__(self, *, task_id: str, run_id: int, claim_lock: str, db: str, config: Optional[dict] = None):
        from hermes_cli.kanban_attempt import AttemptBinding
        self.task_id, self.run_id, self.claim_lock, self.db = task_id, int(run_id), claim_lock, db
        self.binding = AttemptBinding(self.run_id, claim_lock)
        self.config = config
        self.route: dict = {}
        self.attempt: Any = None
        self.stop_reason: Optional[str] = None
        self._stop = threading.Event()
        self._done = threading.Event()
        self._kill_lock = threading.Lock()
        self._killed = False

    @classmethod
    def from_env(cls) -> "AcpCardWorker":
        env = os.environ
        try:
            return cls(task_id=env["HERMES_KANBAN_TASK"], run_id=int(env["HERMES_KANBAN_RUN_ID"]),
                       claim_lock=env["HERMES_KANBAN_CLAIM_LOCK"], db=env["HERMES_KANBAN_DB"])
        except (KeyError, ValueError) as exc:
            raise AcpWorkerError(f"the external-agent worker has no attempt binding: {exc}") from exc

    # ------------------------------------------------------------------ setup
    def _live(self, conn: sqlite3.Connection) -> bool:
        from hermes_cli.kanban_attempt import attempt_is_live
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (self.task_id,)).fetchone()
        return row is not None and row["status"] == "running" and attempt_is_live(conn, self.task_id, self.binding)

    def prepare(self) -> None:
        """Check the claim and the route, record the boundary and write the prompt file."""
        from agent.transports.antigravity_acp_options import Requested
        from agent.transports.antigravity_acp_run_worker import ADAPTER, AcpRunAttempt
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_run_worker as run_worker
        from hermes_cli.kanban_epic_run_routes import attempt_route
        from hermes_cli.kanban_epic_snapshot import board_root_for_db
        from hermes_cli.kanban_route_qualification_acp import acp_home
        from hermes_cli.kanban_run_worker_sandbox import artifacts_root, load_sandbox
        from hermes_constants import get_hermes_home
        from tools.external_worker_runtime import _resolve_command, antigravity_settings
        if self.config is None:
            from hermes_cli.config import load_config
            self.config = load_config() or {}
        config = self.config
        with closing(_read_only(self.db)) as conn:
            if not self._live(conn):
                raise AcpWorkerError(f"attempt {self.run_id} no longer holds task {self.task_id}")
            route = attempt_route(conn, self.run_id)
            if not route or route.get("lane") != EXTERNAL_AGENT_LANE:
                raise AcpWorkerError(f"attempt {self.run_id}'s route is not in the external-agent lane: {route}")
            if route.get("adapter") != ADAPTER:
                raise AcpWorkerError(f"the external-agent lane runs only the {ADAPTER} adapter "
                                     f"(Antigravity through agy acp), not {route.get('adapter')}")
            task = kb.get_task(conn, self.task_id)
            root = artifacts_root(load_sandbox(config), board_root_for_db(self.db))
            boundary = run_worker.prepare_boundary(conn, board_root=root, task_id=self.task_id,
                                                   attempt=self.run_id, checkout=task.workspace_path, image="")
            context = kb.build_worker_context(conn, self.task_id)
            claimed = conn.execute("SELECT payload, created_at FROM task_events WHERE task_id = ? AND run_id = ? "
                                   "AND kind = 'claimed' ORDER BY id DESC LIMIT 1",
                                   (self.task_id, self.run_id)).fetchone()
        expires = json.loads(claimed["payload"] or "{}").get("expires") if claimed else None
        self.claim_ttl = max(1, expires - int(claimed["created_at"])) if isinstance(expires, int) else None
        self.route = route
        delegation = config.get("delegation") if isinstance(config, dict) else None
        settings = antigravity_settings(delegation if isinstance(delegation, dict) else {})
        executable = _resolve_command(settings.command)
        if not executable:
            raise AcpWorkerError(f"the Antigravity CLI ({settings.command}) is not installed")
        self.settings = settings
        self.attempt = AcpRunAttempt(
            boundary=boundary, settings=settings, executable=executable, private_home=acp_home(config),
            binding={"HERMES_KANBAN_DB": self.db, "HERMES_KANBAN_TASK": self.task_id,
                     "HERMES_KANBAN_RUN_ID": str(self.run_id), "HERMES_KANBAN_CLAIM_LOCK": self.claim_lock},
            board_home=str(get_hermes_home()), model=Requested(route["model"], "route_default"))
        self.attempt.write_prompt(context)

    # ------------------------------------------------------------------ stop
    def stop(self, reason: str) -> None:
        """End the attempt now: kill agy's whole tree (from a thread: this may be a signal handler)."""
        if self._stop.is_set():
            return
        self.stop_reason = reason
        self._stop.set()
        threading.Thread(target=self._kill, daemon=True, name="acp-worker-kill").start()

    def _kill(self) -> None:
        with self._kill_lock:
            session = getattr(self.attempt, "session", None)
            if self._killed or session is None or session.client is None:
                return  # nothing started yet: run() kills it once agy is up
            self._killed = True
            try:
                self.attempt.kill(grace=KILL_GRACE_SECONDS)
            except Exception:
                _log.exception("external-agent worker: killing the agy tree failed")

    def _heartbeat(self, conn: sqlite3.Connection) -> bool:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_dispatch as kbd
        claimed = kb.heartbeat_claim(conn, self.task_id, ttl_seconds=getattr(self, "claim_ttl", None),
                                     claimer=self.claim_lock)
        beat = kbd.heartbeat_worker(conn, self.task_id, expected_run_id=self.run_id)
        return bool(claimed and beat)

    def _monitor(self) -> None:
        """Heartbeat the claim, and stop the attempt once it no longer holds the card or a stop is recorded."""
        from hermes_cli.kanban_db_connect import connect_closing
        from hermes_cli.kanban_interruptions import stop_requested
        last_beat = 0.0
        while not self._done.is_set():
            try:
                with connect_closing(Path(self.db)) as conn:
                    if stop_requested(conn, self.task_id, self.run_id):
                        self.stop("the attempt was cancelled")
                    elif not self._live(conn):
                        self.stop("the attempt no longer holds the card")
                    elif time.monotonic() - last_beat >= HEARTBEAT_SECONDS:
                        last_beat = time.monotonic()
                        if not self._heartbeat(conn):
                            self.stop("the claim could not be extended")
            except Exception:
                _log.debug("external-agent worker: monitor tick failed", exc_info=True)
            if self._stop.is_set() or self._done.wait(MONITOR_SECONDS):
                return

    # ------------------------------------------------------------------ run
    def run(self) -> int:
        """Run the attempt; returns the exit code (0: the turn completed)."""
        from agent.transports.antigravity_acp import AntigravityWorkerError
        from hermes_cli.kanban_provider_outages import recognise_exception
        code, last_output, provider_error = 1, "", None
        try:
            self.prepare()
            if self._stop.is_set():
                raise AcpWorkerError(f"stopped before agy started: {self.stop_reason}")
            threading.Thread(target=self._monitor, daemon=True, name="acp-worker-monitor").start()
            self.attempt.start()
            if self._stop.is_set():  # stopped while agy was starting
                self._kill()
            outcome = self.attempt.run(interrupted=self._stop.is_set,
                                       timeout=self.settings.turn_timeout_seconds)
            if self._stop.is_set():
                last_output = f"stopped: {self.stop_reason}"
            elif outcome.status == "completed":
                code = 0
                last_output = self._last_text()
            else:
                last_output = outcome.error or f"the agy turn ended {outcome.status}"
                # An ACP turn error arrives as a generic failure: held on this attempt only.
                provider_error = recognise_exception(AntigravityWorkerError(outcome.stage or "turn", last_output),
                                                     provider=self.route.get("provider", ""),
                                                     model=self.route.get("model", ""))
        except AntigravityWorkerError as exc:  # a missing sign-in at startup is a provider outage
            last_output = str(exc)
            provider_error = recognise_exception(exc, provider=self.route.get("provider", ""),
                                                 model=self.route.get("model", ""))
        except Exception as exc:
            last_output = f"{type(exc).__name__}: {exc}"
            _log.error("external-agent worker for %s failed: %s", self.task_id, last_output)
        finally:
            self._done.set()
            if self.attempt is not None:
                try:
                    self.attempt.close()
                except Exception:
                    _log.exception("external-agent worker: closing the attempt failed")
            self._record_result(code, last_output[-500:], provider_error)
        return code

    def _last_text(self) -> str:
        events = self.attempt.events if self.attempt is not None else []
        return "".join(str((e.get("content") or {}).get("text") or "") for e in events
                       if e.get("sessionUpdate") == "agent_message_chunk")

    def _record_result(self, code: int, last_output: str, provider_error) -> None:
        """The attempt's ``worker_result`` (this PID is the run's worker PID), and a run card's
        provider error, as ``gateway.session_kanban._record_worker_result`` records them."""
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        try:
            with connect_closing(Path(self.db)) as conn, kb.write_txn(conn):
                kb._append_event(conn, self.task_id, "worker_result",
                                 {"pid": os.getpid(), "claim_lock": self.claim_lock, "exit_code": code,
                                  "last_output": last_output, "lane": EXTERNAL_AGENT_LANE},
                                 run_id=self.run_id)
                if provider_error is not None:
                    from hermes_cli.kanban_provider_outages import record_attempt_error
                    try:
                        with kb.write_txn(conn, allow_nested=True):
                            record_attempt_error(conn, self.task_id, self.run_id, provider_error)
                    except Exception:
                        _log.exception("external-agent worker: provider error record failed")
        except Exception:
            _log.exception("external-agent worker: worker_result record failed")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        worker = AcpCardWorker.from_env()
    except AcpWorkerError as exc:
        _log.error("%s", exc)
        return 1
    signal.signal(signal.SIGTERM, lambda *_: worker.stop("the worker was signalled to stop"))
    return worker.run()


__all__ = ["ACP_WORKER_MODULE", "EXTERNAL_AGENT_LANE", "HOST_WORKER_MODULE", "AcpCardWorker", "AcpWorkerError",
           "main", "worker_module"]


if __name__ == "__main__":
    sys.exit(main())
