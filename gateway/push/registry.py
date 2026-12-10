"""The devices of one Hermes home, in ``<home>/push/devices.json``.

Small and rewritten whole under a file lock: the gateway and the dashboard are separate processes
and both read and write it. Tokens are secrets of a sort (they address one install), so the file
is owner-only and a token never leaves through :func:`public`.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

PROVIDERS = ("fcm",)
_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_MAX_SENT = 200


class BadDevice(ValueError):
    """The request names no usable device (HTTP 400)."""


def public(device: dict) -> dict:
    return {key: device.get(key) for key in ("id", "provider", "app", "name", "updated_at")}


class Registry:
    def __init__(self, home: Path):
        self.dir = Path(home) / "push"
        self.path = self.dir / "devices.json"

    @contextmanager
    def _locked(self) -> Iterator[dict]:
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(self.dir / ".lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self._read()
            before = json.dumps(state, sort_keys=True)
            yield state
            if json.dumps(state, sort_keys=True) != before:
                tmp = self.path.with_suffix(".tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w") as handle:
                    json.dump(state, handle, indent=1)
                os.replace(tmp, self.path)

    def _read(self) -> dict:
        try:
            state = json.loads(self.path.read_text())
        except (OSError, ValueError):
            state = {}
        if not isinstance(state, dict):
            state = {}
        state.setdefault("devices", {})
        state.setdefault("sent", {})
        return state

    def devices(self) -> list[dict]:
        return sorted(self._read()["devices"].values(), key=lambda d: d.get("updated_at") or 0, reverse=True)

    def put(self, device_id: str, provider: str, token: str, app: str = "", name: str = "") -> dict:
        if not _ID.match(device_id or ""):
            raise BadDevice("The device id must be 8 to 64 letters, digits, - or _")
        if provider not in PROVIDERS:
            raise BadDevice(f"Unknown push provider: {provider}")
        token = (token or "").strip()
        if not token or len(token) > 4096:
            raise BadDevice("The registration token is missing")
        device = {"id": device_id, "provider": provider, "token": token, "app": str(app or "")[:200],
                  "name": str(name or "")[:80], "updated_at": time.time()}
        with self._locked() as state:
            # One install has one token: a token that moved to a new id replaces the old row.
            for other, row in list(state["devices"].items()):
                if row.get("token") == token and other != device_id:
                    del state["devices"][other]
            state["devices"][device_id] = device
        return device

    def delete(self, device_id: str) -> None:
        with self._locked() as state:
            state["devices"].pop(device_id, None)

    def drop_token(self, token: str) -> None:
        with self._locked() as state:
            for device_id, row in list(state["devices"].items()):
                if row.get("token") == token:
                    del state["devices"][device_id]

    def claim(self, run_id: str, signature: str) -> bool:
        """True once per (run, signature) across every process of this home."""
        with self._locked() as state:
            sent = state["sent"]
            if sent.get(run_id) == signature:
                return False
            sent.pop(run_id, None)
            sent[run_id] = signature
            for old in list(sent)[:-_MAX_SENT]:
                del sent[old]
            return True

    def forget(self, run_id: str) -> None:
        """The run moved on (promoting, working again): its next outcome is news again."""
        if run_id in self._read()["sent"]:
            with self._locked() as state:
                state["sent"].pop(run_id, None)


def signature_for(run: dict) -> Optional[str]:
    """What to tell the owner about, or None for a state that does not wait on or report to them."""
    state = run.get("state")
    if state == "ready":
        return "ready!" if run.get("error") else "ready"
    if state in ("needs_input", "failed", "promoted", "rolled_back"):
        return str(state)
    return None
