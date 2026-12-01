"""Antigravity ACP wire client: newline-delimited JSON-RPC 2.0 over ``agy acp``'s stdio.

Wire-level speaker only. One reader thread routes replies to their pending request, and
notifications (``session/update``) and agent->client requests (``session/request_permission``)
to their own queues; another thread captures stderr. Session lifecycle, option selection and
projection live in the ``antigravity_acp_session`` / ``antigravity_acp_projector`` siblings.
"""

from __future__ import annotations

import contextlib
import json
import queue
import signal
import subprocess
import threading
from dataclasses import dataclass
from typing import Any, Optional

from agent.deadline import kill_process_tree
from agent.memory_provider import spawn_context_thread
from agent.transports.process_tree import reap_snapshotted, snapshot_descendants
from hermes_cli.process_identity import release_process_group_once_empty, spawn_owned

TRANSPORT_LOST_CODE = -32099


@dataclass
class AntigravityACPError(RuntimeError):
    """A JSON-RPC error reply from the ACP server."""

    code: int
    message: str
    data: Optional[Any] = None

    def __str__(self) -> str:
        return f"ACP error {self.code}: {self.message}"


class AntigravityACPTransportError(AntigravityACPError):
    """The transport is gone (the process exited, a write failed, or the client closed)."""

    def __str__(self) -> str:
        return self.message


class PendingRequest:
    """A sent request whose reply arrives on the reader thread."""

    def __init__(self, method: str) -> None:
        self.method = method
        self._slot: queue.Queue = queue.Queue(maxsize=1)

    def deliver(self, msg: dict) -> None:
        with contextlib.suppress(queue.Full):
            self._slot.put_nowait(msg)

    def poll(self, timeout: float = 0.0) -> Optional[dict]:
        """The reply's ``result`` once it arrived (raises on an error reply), else None."""
        try:
            msg = self._slot.get_nowait() if timeout <= 0 else self._slot.get(timeout=timeout)
        except queue.Empty:
            return None
        self._slot.put_nowait(msg)  # idempotent: later polls see the same reply
        if "error" in msg:
            err = msg["error"] or {}
            cls = AntigravityACPTransportError if msg.get("transportLost") else AntigravityACPError
            raise cls(code=err.get("code", -1), message=str(err.get("message", "")), data=err.get("data"))
        return msg.get("result") or {}


class AntigravityACPClient:
    """Synchronous JSON-RPC client for one ``agy acp`` process (an owned process group: it dies
    with Hermes however Hermes dies)."""

    def __init__(self, argv: list[str], *, env: dict[str, str], cwd: str) -> None:
        self.argv = list(argv)
        self._proc = spawn_owned(
            self.argv, purpose="antigravity-acp", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, bufsize=0, env=env, cwd=cwd,
        )
        self._next_id = 1
        self._id_lock = threading.Lock()
        self._pending: dict[int, PendingRequest] = {}
        self._pending_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._notifications: queue.Queue = queue.Queue()
        self._agent_requests: queue.Queue = queue.Queue()
        self._stderr_lines: list[str] = []
        self._stderr_lock = threading.Lock()
        self._closed = False
        self._reader = spawn_context_thread(self._read_stdout, name="agy-acp-stdout")
        self._stderr_reader = spawn_context_thread(self._read_stderr, name="agy-acp-stderr")
        self._reader.start()
        self._stderr_reader.start()

    @property
    def pid(self) -> int:
        return self._proc.pid

    def is_alive(self) -> bool:
        return self._proc.poll() is None

    def returncode(self) -> Optional[int]:
        return self._proc.poll()

    # -- requests -----------------------------------------------------------------------------
    def send_request(self, method: str, params: Optional[dict] = None) -> PendingRequest:
        with self._id_lock:
            rid, self._next_id = self._next_id, self._next_id + 1
        pending = PendingRequest(method)
        with self._pending_lock:
            self._pending[rid] = pending
        try:
            self._send({"id": rid, "method": method, "params": params or {}})
        except AntigravityACPTransportError:
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise
        return pending

    def request(self, method: str, params: Optional[dict] = None, timeout: float = 30.0) -> dict:
        """Send a request and block for its result; raises on an error reply or timeout."""
        pending = self.send_request(method, params)
        result = pending.poll(timeout=timeout)
        if result is None:
            raise TimeoutError(f"ACP method {method!r} got no reply within {timeout:g}s")
        return result

    def notify(self, method: str, params: Optional[dict] = None) -> None:
        self._send({"method": method, "params": params or {}})

    def respond(self, request_id: Any, result: dict) -> None:
        self._send({"id": request_id, "result": result})

    def respond_error(self, request_id: Any, code: int, message: str) -> None:
        self._send({"id": request_id, "error": {"code": code, "message": message}})

    def take_notification(self, timeout: float = 0.0) -> Optional[dict]:
        return self._take(self._notifications, timeout)

    def take_agent_request(self, timeout: float = 0.0) -> Optional[dict]:
        return self._take(self._agent_requests, timeout)

    @staticmethod
    def _take(q: queue.Queue, timeout: float) -> Optional[dict]:
        try:
            return q.get_nowait() if timeout <= 0 else q.get(timeout=timeout)
        except queue.Empty:
            return None

    def stderr_tail(self, n: int = 20) -> list[str]:
        if self._proc.poll() is not None:
            self._stderr_reader.join(timeout=1.0)
        with self._stderr_lock:
            return list(self._stderr_lines[-n:])

    # -- teardown -----------------------------------------------------------------------------
    def terminate(self, grace: float = 2.0) -> bool:
        """Close stdin, SIGTERM the recorded parent, wait ``grace``, then reap the snapshotted
        descendants and SIGKILL survivors (parent-first). Returns True when a kill was needed."""
        if self._closed and self._proc.poll() is not None:
            return False
        self._closed = True
        self._fail_pending("ACP client is closing")
        descendants = snapshot_descendants(self._proc.pid)
        with contextlib.suppress(Exception):
            if self._proc.stdin and not self._proc.stdin.closed:
                self._proc.stdin.close()
        forced = False
        if self._proc.poll() is None:
            with contextlib.suppress(Exception):
                self._proc.send_signal(signal.SIGTERM)
            try:
                self._proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                forced = True
                kill_process_tree(self._proc.pid)  # SIGKILLs the owned group (taskkill /T on Windows)
                with contextlib.suppress(Exception):
                    self._proc.kill()
                with contextlib.suppress(Exception):
                    self._proc.wait(timeout=2.0)
        reap_snapshotted(descendants)
        release_process_group_once_empty(self._proc.pid, proc=self._proc)
        return forced

    # -- internals ----------------------------------------------------------------------------
    def _send(self, obj: dict) -> None:
        if self._closed or self._proc.stdin is None:
            raise AntigravityACPTransportError(code=TRANSPORT_LOST_CODE, message="ACP transport is closed")
        data = (json.dumps({"jsonrpc": "2.0", **obj}) + "\n").encode("utf-8")
        try:
            with self._write_lock:
                self._proc.stdin.write(data)
                self._proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise AntigravityACPTransportError(
                code=TRANSPORT_LOST_CODE, message=f"ACP transport lost: agy stdin closed ({exc})") from exc

    def _fail_pending(self, reason: str) -> None:
        with self._pending_lock:
            items = list(self._pending.values())
            self._pending.clear()
        for pending in items:
            pending.deliver({"error": {"code": TRANSPORT_LOST_CODE, "message": reason}, "transportLost": True})

    def _append_stderr(self, line: str) -> None:
        with self._stderr_lock:
            self._stderr_lines.append(line)
            if len(self._stderr_lines) > 500:
                self._stderr_lines = self._stderr_lines[-500:]

    def _read_stdout(self) -> None:
        if self._proc.stdout is None:
            return
        try:
            for raw in iter(self._proc.stdout.readline, b""):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    self._append_stderr(f"<non-json on stdout> {raw[:200]!r}")
                    continue
                if isinstance(msg, dict):
                    self._dispatch(msg)
        except (OSError, ValueError) as exc:  # pipe torn down under the reader
            self._append_stderr(f"<stdout reader error> {exc}")
        finally:
            self._fail_pending("ACP transport lost: agy closed its output")

    def _dispatch(self, msg: dict) -> None:
        if "method" not in msg and "id" in msg:
            with self._pending_lock:
                pending = self._pending.pop(msg["id"], None)
            if pending is not None:
                pending.deliver(msg)
        elif "method" in msg:
            (self._agent_requests if "id" in msg else self._notifications).put(msg)

    def _read_stderr(self) -> None:
        if self._proc.stderr is None:
            return
        with contextlib.suppress(Exception):
            for raw in iter(self._proc.stderr.readline, b""):
                self._append_stderr(raw.decode("utf-8", "replace").rstrip())


class AntigravityWorkerError(RuntimeError):
    """A worker failure with the lifecycle stage it happened in (``availability``, ``startup``,
    ``handshake``, ``auth``, ``model_selection``, ``effort_selection``, ``turn``, ``cancel``).
    Never retried on another route: the message names the cause and the fix."""

    def __init__(self, stage: str, message: str, *, status: str = "error") -> None:
        super().__init__(message)
        self.stage = stage
        self.status = status
