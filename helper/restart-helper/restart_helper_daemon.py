#!/usr/bin/env python3
"""Restart helper daemon: polls the request spool and restarts the gateway/dashboard safely.

Runs as its own LaunchAgent (``ai.hermes.restart-helper``), outside the gateway's process
tree. Each spool entry passes intake (regular file, owner, mode, size), schema validation,
dedupe, freshness, rate limiting and the checkout guard before any command runs. Every state
transition is written to ``results/<id>.json`` and appended to ``audit.jsonl``.

    python3 restart_helper_daemon.py --hermes-home /path/to/hermes-home [--once]
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import signal
import stat
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from restart_helper_config import ConfigError, HelperConfig, load_config
from restart_helper_protocol import (
    ID_RE,
    MAX_FUTURE_SKEW_SECONDS,
    MAX_REQUEST_BYTES,
    PROTOCOL_VERSION,
    TERMINAL_STATES,
    HelperPaths,
    InvalidRequest,
    atomic_write_json,
    default_hermes_home,
    ensure_private_dir,
    read_json,
    validate_request,
)

HOUR_SECONDS = 3600.0
STEP_ORDER = {"gateway": ("gateway",), "dashboard": ("dashboard",), "both": ("gateway", "dashboard")}
EXIT_CONFIG = 78
EXIT_LOCKED = 75

Rejection = tuple[str, str, dict[str, Any]]


def _log(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} restart-helper[{os.getpid()}] {message}", flush=True)


def append_audit(path: Path, entry: dict[str, Any]) -> None:
    """Append one JSON line and fsync it: the audit log is append-only and durable."""
    line = (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


def acquire_single_instance_lock(path: Path) -> Optional[int]:
    """Hold an exclusive ``flock`` on *path* for the process lifetime; ``None`` if taken."""
    import fcntl  # POSIX-only; imported here so the module (and its tests) import anywhere

    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return None
        raise
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    return fd


class RestartHelper:
    """One spool consumer. *services* provides ``pid``, ``restart``, ``health`` and
    ``checkout_state`` (``restart_helper_services.LaunchdServices`` in production)."""

    def __init__(
        self,
        paths: HelperPaths,
        config: HelperConfig,
        services: Any,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        uid: Optional[int] = None,
    ) -> None:
        self.paths = paths
        self.config = config
        self.services = services
        self.clock = clock
        self.sleep = sleep
        self.uid = os.getuid() if uid is None else uid
        self.stop_requested = False

    # -- lifecycle --------------------------------------------------------------------------

    def prepare(self) -> None:
        for directory in (self.paths.root, self.paths.requests, self.paths.results, self.paths.quarantine):
            ensure_private_dir(directory)
        self.recover_interrupted()

    def recover_interrupted(self) -> None:
        """Finalize results a previous helper instance left mid-flight."""
        for path in sorted(self.paths.results.glob("*.json")):
            result = read_json(path)
            if result and result.get("state") not in TERMINAL_STATES and ID_RE.match(path.stem):
                self._transition(result, "failed", reason="helper_interrupted",
                                 detail="the helper restarted while this request was in flight")

    def run(self) -> None:
        _log(f"watching {self.paths.requests}")
        while not self.stop_requested:
            self.poll_once()
            if not self.stop_requested:
                self.sleep(self.config.poll_interval_seconds)
        _log("stopping")

    def poll_once(self) -> list[str]:
        """Handle every ready spool entry, oldest name first; returns the entry names handled."""
        try:
            names = sorted(name for name in os.listdir(self.paths.requests)
                           if name.endswith(".json") and not name.startswith("."))
        except FileNotFoundError:
            ensure_private_dir(self.paths.requests)
            return []
        for name in names:
            self.handle_entry(self.paths.requests / name)
        return names

    # -- per request ------------------------------------------------------------------------

    def handle_entry(self, path: Path) -> None:
        request, rejection = self._intake(path)
        if rejection is not None:
            self._reject(path.stem, request, *rejection)
            return
        assert request is not None
        if self.paths.result_path(request["id"]).exists():
            self._audit(request["id"], "rejected", reason="duplicate",
                        detail="a result already exists for this id; it was left unchanged")
            return
        now = self.clock()
        rejection = self._freshness_error(request, now) or self._rate_limit_error(now)
        checkout: dict[str, Any] = {}
        if rejection is None:
            checkout = self.services.checkout_state()
            rejection = self._checkout_error(request, checkout)
        if rejection is not None:
            reason, detail, extra = rejection
            self._reject(request["id"], request, reason, detail, {**extra, "checkout": checkout} if checkout else extra)
            return
        self._execute(request, checkout)

    def _intake(self, path: Path) -> tuple[Optional[dict[str, Any]], Optional[Rejection]]:
        """Read and validate one spool entry, removing it from the spool in every case."""
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return None, ("vanished", "the request file disappeared before it was read", {})
        rejection = self._file_rejection(path, info)
        if rejection is not None:
            return None, rejection
        try:
            raw = self._read_regular(path, info)
            return validate_request(json.loads(raw.decode("utf-8")), file_stem=path.stem), None
        except (ValueError, UnicodeDecodeError, InvalidRequest) as exc:
            return None, ("invalid_request", str(exc), {})
        except OSError as exc:
            return None, ("unreadable", str(exc), {})
        finally:
            self._discard(path)

    def _file_rejection(self, path: Path, info: os.stat_result) -> Optional[Rejection]:
        if stat.S_ISLNK(info.st_mode):
            path.unlink()
            return "not_regular_file", "request entries must be regular files, not symlinks", {}
        if not stat.S_ISREG(info.st_mode):
            os.replace(path, self.paths.quarantine / f"{path.name}.{int(self.clock())}")
            return "not_regular_file", "request entries must be regular files", {}
        checks = (
            (info.st_uid != self.uid, "bad_owner", f"owned by uid {info.st_uid}, expected {self.uid}"),
            (bool(info.st_mode & 0o022), "bad_permissions", f"mode {oct(info.st_mode & 0o777)} is group/world-writable"),
            (info.st_size > MAX_REQUEST_BYTES, "too_large", f"{info.st_size} bytes > {MAX_REQUEST_BYTES}"),
        )
        for failed, reason, detail in checks:
            if failed:
                self._discard(path)
                return reason, detail, {}
        return None

    @staticmethod
    def _read_regular(path: Path, info: os.stat_result) -> bytes:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        try:
            opened = os.fstat(fd)
            if (opened.st_ino, opened.st_dev) != (info.st_ino, info.st_dev) or not stat.S_ISREG(opened.st_mode):
                raise OSError("the request file changed while it was being read")
            return os.read(fd, MAX_REQUEST_BYTES + 1)
        finally:
            os.close(fd)

    @staticmethod
    def _discard(path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    def _freshness_error(self, request: dict[str, Any], now: float) -> Optional[Rejection]:
        age = now - float(request["created_at"])
        if age > self.config.max_request_age_seconds:
            return "stale", f"request is {age:.0f}s old (max {self.config.max_request_age_seconds:.0f}s)", {}
        if age < -MAX_FUTURE_SKEW_SECONDS:
            return "clock_skew", f"created_at is {-age:.0f}s in the future", {}
        return None

    # -- rate limiting ----------------------------------------------------------------------

    def _recent_executions(self, now: float) -> list[float]:
        state = read_json(self.paths.state_file) or {}
        stamps = state.get("executions") if isinstance(state.get("executions"), list) else []
        return sorted(float(t) for t in stamps
                      if isinstance(t, (int, float)) and not isinstance(t, bool) and now - float(t) < HOUR_SECONDS)

    def _record_execution(self, now: float) -> None:
        atomic_write_json(self.paths.state_file, {"executions": self._recent_executions(now) + [now]})

    def _rate_limit_error(self, now: float) -> Optional[Rejection]:
        recent = self._recent_executions(now)
        if recent and now - recent[-1] < self.config.min_interval_seconds:
            wait = self.config.min_interval_seconds - (now - recent[-1])
            return "cooldown", f"last restart was {now - recent[-1]:.0f}s ago", {"retry_after_seconds": round(wait, 1)}
        if len(recent) >= self.config.max_per_hour:
            wait = recent[0] + HOUR_SECONDS - now
            return ("rate_limited", f"{len(recent)} restarts in the last hour (max {self.config.max_per_hour})",
                    {"retry_after_seconds": round(wait, 1)})
        return None

    # -- checkout guard ---------------------------------------------------------------------

    def _checkout_error(self, request: dict[str, Any], checkout: dict[str, Any]) -> Optional[Rejection]:
        if checkout.get("error"):
            return "checkout_unavailable", str(checkout["error"]), {}
        if self.config.require_clean_tree and checkout.get("dirty") is not False:
            if checkout.get("dirty") is None:
                return "checkout_unavailable", "could not read the checkout's status", {}
            return "dirty_tree", f"{self.config.checkout} has uncommitted changes to tracked files", {}
        expected_sha = request.get("expected_sha")
        if expected_sha and expected_sha != checkout.get("head"):
            return "sha_mismatch", f"HEAD is {checkout.get('head')}, expected {expected_sha}", {}
        expected_ref = request.get("expected_ref")
        if expected_ref and expected_ref != checkout.get("branch") and expected_ref not in (checkout.get("tags") or []):
            return "ref_mismatch", f"HEAD is not branch or tag {expected_ref!r}", {}
        return None

    # -- execution --------------------------------------------------------------------------

    def _execute(self, request: dict[str, Any], checkout: dict[str, Any]) -> None:
        result = self._new_result(request, checkout=checkout)
        self._transition(result, "accepted")
        # Counted before running, so a helper that dies mid-restart still respects the limits.
        self._record_execution(self.clock())
        self._transition(result, "running")
        final = "succeeded"
        for target in STEP_ORDER[request["target"]]:
            if final != "succeeded":
                result["steps"].append({"target": target, "state": "skipped",
                                        "detail": "an earlier step did not succeed"})
                continue
            step = self._run_step(target)
            result["steps"].append(step)
            final = step["state"]
            self._write_result(result)
        failed = [s for s in result["steps"] if s["state"] not in ("succeeded", "skipped")]
        detail = f"{failed[0]['target']} step {failed[0]['state']}" if failed else None
        self._transition(result, final, detail=detail)

    def _run_step(self, target: str) -> dict[str, Any]:
        timeout = self.config.timeout_for(target)
        old_pid = self.services.pid(target)
        started = self.clock()
        _log(f"restarting {target} (old pid {old_pid})")
        command = self.services.restart(target, timeout)
        step: dict[str, Any] = {"target": target, "old_pid": old_pid, "started_at": started,
                                "command": command.as_dict()}
        if command.timed_out:
            state = "timed_out"
        elif command.returncode != 0:
            state = "failed"
        else:
            state = self._await_replacement(target, old_pid, started + timeout)
        new_pid = self.services.pid(target)
        step.update(state=state, new_pid=new_pid, health=self.services.health(target).as_dict(),
                    finished_at=self.clock())
        _log(f"{target}: {state} (pid {old_pid} -> {new_pid})")
        return step

    def _await_replacement(self, target: str, old_pid: Optional[int], deadline: float) -> str:
        """Poll until a new PID is up and healthy, or the deadline passes."""
        while True:
            new_pid = self.services.pid(target)
            if new_pid is not None and new_pid != old_pid and self.services.health(target).ok:
                return "succeeded"
            if self.clock() >= deadline:
                return "timed_out"
            self.sleep(self.config.poll_interval_seconds)

    # -- results ----------------------------------------------------------------------------

    def _new_result(self, request: Optional[dict[str, Any]], *, request_id: Optional[str] = None,
                    checkout: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        request = request or {}
        return {
            "id": request.get("id", request_id),
            "target": request.get("target"),
            "requested_by": request.get("requested_by"),
            "request_reason": request.get("reason"),
            "expected_sha": request.get("expected_sha"),
            "expected_ref": request.get("expected_ref"),
            "created_at": request.get("created_at"),
            "received_at": self.clock(),
            "state": None,
            "reason": None,
            "detail": None,
            "checkout": checkout or {},
            "steps": [],
            "history": [],
            "helper": {"pid": os.getpid(), "protocol_version": PROTOCOL_VERSION},
        }

    def _write_result(self, result: dict[str, Any]) -> None:
        atomic_write_json(self.paths.result_path(result["id"]), result)

    def _transition(self, result: dict[str, Any], state: str, *, reason: Optional[str] = None,
                    detail: Optional[str] = None) -> None:
        now = self.clock()
        result.update(state=state, updated_at=now)
        if reason is not None:
            result["reason"] = reason
        if detail is not None:
            result["detail"] = detail
        result.setdefault("history", []).append({"state": state, "at": now})
        self._write_result(result)
        self._audit(result["id"], state, reason=result.get("reason"), detail=result.get("detail"),
                    target=result.get("target"), requested_by=result.get("requested_by"))

    def _reject(self, stem: str, request: Optional[dict[str, Any]], reason: str, detail: str,
                extra: dict[str, Any]) -> None:
        request_id = request["id"] if request else (stem if ID_RE.match(stem) else None)
        _log(f"rejected {request_id or stem!r}: {reason} ({detail})")
        if request_id is None or self.paths.result_path(request_id).exists():
            self._audit(request_id, "rejected", reason=reason, detail=detail, file=f"{stem}.json")
            return
        result = self._new_result(request, request_id=request_id)
        result.update(extra)
        self._transition(result, "rejected", reason=reason, detail=detail)

    def _audit(self, request_id: Optional[str], state: str, **fields: Any) -> None:
        entry = {"ts": self.clock(), "id": request_id, "state": state}
        entry.update({k: v for k, v in fields.items() if v is not None})
        append_audit(self.paths.audit_log, entry)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Hermes restart helper daemon")
    parser.add_argument("--hermes-home", type=Path, default=None, help="defaults to $HERMES_HOME")
    parser.add_argument("--once", action="store_true", help="process the spool once and exit")
    return parser


def main(argv: Optional[list[str]] = None, services_factory: Optional[Callable[..., Any]] = None) -> int:
    args = build_parser().parse_args(argv)
    hermes_home = (args.hermes_home or default_hermes_home()).resolve()
    paths = HelperPaths.for_home(hermes_home)
    ensure_private_dir(paths.root)
    try:
        config = load_config(paths.config_file)
    except ConfigError as exc:
        _log(f"refusing to start: {exc}")
        return EXIT_CONFIG
    lock_fd = acquire_single_instance_lock(paths.lock_file)
    if lock_fd is None:
        _log("another restart helper holds the lock; exiting")
        return EXIT_LOCKED
    if services_factory is None:
        from restart_helper_services import LaunchdServices as services_factory
    helper = RestartHelper(paths, config, services_factory(config, hermes_home))

    def _stop(signum: int, _frame: Any) -> None:
        helper.stop_requested = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    helper.prepare()
    if args.once:
        helper.poll_once()
    else:
        helper.run()
    os.close(lock_fd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
