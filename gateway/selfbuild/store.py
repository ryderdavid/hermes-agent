"""Durable self-build state under ``<hermes home>/selfbuild/``.

```
runs/<run id>.json          one run (public fields + private ``_`` fields)
runs/<run id>/              context.md, prompt files, run.log, deploy logs
channels.json               current / previous build per target and channel
builds/<build id>/          build.json and, for app builds, app.apk
events.jsonl                append-only: one line per run change (seq, run id, writer)
counters.json               per-channel build counters
pending/<run id>.json       a detached live deploy this run waits for
notices/<id>.json           a chat notice not delivered yet
```

Every write is a temp file plus ``os.replace`` under one advisory file lock, so two processes
(the gateway and the dashboard) can share the directory. Nothing here knows git or agents.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

try:  # POSIX; without it one process still serializes on the thread lock.
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

STATES = ("filing", "needs_input", "working", "checking", "building", "ready", "promoting",
          "promoted", "failed", "abandoned", "rolled_back")
#: States in which some process is doing work for the run right now.
ACTIVE = frozenset({"filing", "working", "checking", "building", "promoting"})
CLOSED = frozenset({"promoted", "failed", "abandoned", "rolled_back"})
CHANNELS = ("dev", "stable")
_TARGETS = ("app", "gateway")
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
#: This process, for "is the run's owner still alive": a pid alone can be reused.
PROCESS_TOKEN = secrets.token_hex(8)


class UnknownRun(KeyError):
    """No run with that id (JSON-RPC ``-32004``)."""


def new_run_id() -> str:
    """``sb_`` + a ULID-like id: 48 bits of milliseconds then 80 random bits, so ids sort by time."""
    value = (int(time.time() * 1000) << 80) | secrets.randbits(80)
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 31])
        value >>= 5
    return "sb_" + "".join(reversed(chars))


def empty_channels() -> dict:
    return {target: {channel: {"current": None, "previous": None} for channel in CHANNELS}
            for target in _TARGETS}


def public_run(run: dict) -> dict:
    """The wire run object: private ``_`` fields dropped."""
    return {key: copy.deepcopy(value) for key, value in run.items() if not key.startswith("_")}


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._handle = None

    # ── layout ────────────────────────────────────────────────────────────────────────────────

    def _ensure(self) -> None:
        for name in ("runs", "builds", "pending", "notices"):
            (self.root / name).mkdir(parents=True, exist_ok=True)

    def run_dir(self, run_id: str) -> Path:
        path = self.root / "runs" / run_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def build_dir(self, build_id: str) -> Path:
        if not build_id or "/" in build_id or "\\" in build_id or build_id in (".", ".."):
            raise ValueError(f"bad build id: {build_id!r}")
        return self.root / "builds" / build_id

    def log_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "run.log"

    # ── locking and atomic files ──────────────────────────────────────────────────────────────

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """One writer at a time across threads and processes; re-entrant within a thread."""
        with self._thread_lock:
            self._depth += 1
            try:
                if self._depth == 1:
                    self._ensure()
                    if fcntl is not None:
                        self._handle = open(self.root / ".lock", "a+", encoding="utf-8")
                        fcntl.flock(self._handle, fcntl.LOCK_EX)
                yield
            finally:
                self._depth -= 1
                if self._depth == 0 and self._handle is not None:
                    fcntl.flock(self._handle, fcntl.LOCK_UN)
                    self._handle.close()
                    self._handle = None

    @staticmethod
    def _write_json(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)

    @staticmethod
    def _read_json(path: Path, default: Any = None) -> Any:
        try:
            with open(path, encoding="utf-8-sig") as handle:
                return json.load(handle)
        except FileNotFoundError:
            return default
        except ValueError:
            return default

    # ── runs ──────────────────────────────────────────────────────────────────────────────────

    def create_run(self, fields: dict) -> dict:
        now = time.time()
        run = {
            "id": new_run_id(), "created_at": now, "updated_at": now, "state": "filing",
            "target": None, "kind": "bug", "title": "", "request": "", "bead_id": None,
            "origin": {"session_id": None, "session_title": None, "platform": None,
                       "project_name": None},
            "phase_text": "Capturing context", "attempt": 1, "build": None, "error": None,
            "question": None, "actions": [],
        }
        run.update(fields)
        with self.locked():
            self._write_json(self.root / "runs" / f"{run['id']}.json", run)
            self._append_event(run["id"])
        return run

    def get_run(self, run_id: str) -> dict:
        if not isinstance(run_id, str) or not run_id.startswith("sb_") or "/" in run_id:
            raise UnknownRun(run_id)
        run = self._read_json(self.root / "runs" / f"{run_id}.json")
        if not isinstance(run, dict):
            raise UnknownRun(run_id)
        return run

    def update_run(self, run_id: str, **changes: Any) -> dict:
        """Apply *changes* and append one event. A callable value gets the stored run."""
        with self.locked():
            run = self.get_run(run_id)
            for key, value in changes.items():
                run[key] = value(run) if callable(value) else value
            run["updated_at"] = max(time.time(), float(run.get("updated_at") or 0) + 1e-6)
            self._write_json(self.root / "runs" / f"{run_id}.json", run)
            self._append_event(run_id)
            return run

    def list_runs(self) -> list[dict]:
        """Every run, newest first."""
        runs = []
        for path in (self.root / "runs").glob("sb_*.json"):
            run = self._read_json(path)
            if isinstance(run, dict):
                runs.append(run)
        runs.sort(key=lambda run: (run.get("created_at") or 0, run.get("id") or ""), reverse=True)
        return runs

    def find_run(self, **match: Any) -> Optional[dict]:
        for run in self.list_runs():
            if all(run.get(key) == value for key, value in match.items()):
                return run
        return None

    # ── events ────────────────────────────────────────────────────────────────────────────────

    def _append_event(self, run_id: str) -> None:
        path = self.root / "events.jsonl"
        seq = self.last_seq() + 1
        line = json.dumps({"seq": seq, "ts": time.time(), "run_id": run_id,
                           "writer": f"{os.getpid()}:{PROCESS_TOKEN}"})
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()

    def last_seq(self) -> int:
        events = self.events_after(-1, tail_only=True)
        return events[-1]["seq"] if events else 0

    def events_after(self, seq: int, *, tail_only: bool = False) -> list[dict]:
        path = self.root / "events.jsonl"
        try:
            with open(path, "rb") as handle:
                if tail_only:
                    handle.seek(0, os.SEEK_END)
                    handle.seek(max(0, handle.tell() - 4096))
                raw = handle.read().decode("utf-8", "replace")
        except FileNotFoundError:
            return []
        out = []
        for line in raw.splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # a torn first line of a tail read
            if isinstance(entry, dict) and isinstance(entry.get("seq"), int) and entry["seq"] > seq:
                out.append(entry)
        return out[-1:] if tail_only else out

    # ── channels and builds ───────────────────────────────────────────────────────────────────

    def channels(self) -> dict:
        stored = self._read_json(self.root / "channels.json")
        channels = empty_channels()
        if isinstance(stored, dict):
            for target in _TARGETS:
                for channel in CHANNELS:
                    slot = (stored.get(target) or {}).get(channel) or {}
                    channels[target][channel] = {"current": slot.get("current"),
                                                 "previous": slot.get("previous")}
        return channels

    def channels_bytes(self) -> bytes:
        """The channels file as stored (tests compare it across a failed attempt)."""
        try:
            return (self.root / "channels.json").read_bytes()
        except FileNotFoundError:
            return b""

    def publish_build(self, build: dict) -> dict:
        """Make *build* its channel's current build; the old current becomes ``previous``."""
        with self.locked():
            channels = self.channels()
            slot = channels[build["target"]][build["channel"]]
            if slot["current"] is not None and slot["current"].get("id") != build["id"]:
                slot["previous"] = slot["current"]
            slot["current"] = copy.deepcopy(build)
            self._write_json(self.build_dir(build["id"]) / "build.json", build)
            self._write_json(self.root / "channels.json", channels)
            return channels

    def swap_channel(self, target: str, channel: str) -> dict:
        """Rollback: current and previous trade places. Raises ``LookupError`` with no previous."""
        with self.locked():
            channels = self.channels()
            slot = channels[target][channel]
            if slot["previous"] is None:
                raise LookupError(f"{target} {channel} has no previous build to return to")
            slot["current"], slot["previous"] = slot["previous"], slot["current"]
            self._write_json(self.root / "channels.json", channels)
            return channels

    def get_build(self, build_id: str) -> Optional[dict]:
        try:
            build = self._read_json(self.build_dir(build_id) / "build.json")
        except ValueError:
            return None
        return build if isinstance(build, dict) else None

    def apk_path(self, build_id: str) -> Optional[Path]:
        try:
            path = self.build_dir(build_id) / "app.apk"
        except ValueError:
            return None
        return path if path.is_file() else None

    def next_counter(self, name: str) -> int:
        with self.locked():
            counters = self._read_json(self.root / "counters.json", {}) or {}
            counters[name] = int(counters.get(name) or 0) + 1
            self._write_json(self.root / "counters.json", counters)
            return counters[name]

    # ── small keyed documents (pending deploys, chat notices) ─────────────────────────────────

    def put_doc(self, kind: str, key: str, data: dict) -> None:
        with self.locked():
            self._write_json(self.root / kind / f"{key}.json", data)

    def docs(self, kind: str) -> list[tuple[str, dict]]:
        out = []
        for path in sorted((self.root / kind).glob("*.json")):
            data = self._read_json(path)
            if isinstance(data, dict):
                out.append((path.stem, data))
        return out

    def take_doc(self, kind: str, key: str) -> Optional[dict]:
        """Read and remove one document; ``None`` when another process took it first."""
        with self.locked():
            path = self.root / kind / f"{key}.json"
            data = self._read_json(path)
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            return data if isinstance(data, dict) else None

    # ── log ───────────────────────────────────────────────────────────────────────────────────

    def log(self, run_id: str, text: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        with open(self.log_path(run_id), "a", encoding="utf-8") as handle:  # windows-footgun: ok — append
            handle.writelines(f"[{stamp}Z] {line}\n" for line in (text.splitlines() or [""]))

    def log_tail(self, run_id: str, lines: int = 200) -> str:
        self.get_run(run_id)
        try:
            path = self.log_path(run_id)
            with open(path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - 256 * 1024))
                text = handle.read().decode("utf-8", "replace")
        except FileNotFoundError:
            return ""
        return "\n".join(text.splitlines()[-max(1, int(lines)):])
