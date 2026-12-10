"""Shared helpers for the Antigravity ACP worker tests: an executable ``agy`` shim around the fake
ACP server (tests/fixtures/fake_agy_acp.py) and readers for its JSON-lines log. No test spawns the
real ``agy``."""

from __future__ import annotations

import json
import os
import stat
import sys
from dataclasses import replace
from pathlib import Path

FAKE = Path(__file__).resolve().parents[1] / "fixtures" / "fake_agy_acp.py"


def make_agy(tmp_path: Path, mode: str = "ok", version: str = "1.5.21", name: str = "agy",
             store: Path | None = None) -> tuple[Path, Path]:
    """An executable ``agy`` shim running the fake server in ``mode``; returns ``(shim, log)``. ``store``: the
    conversations folder the ``served`` mode writes agy's records to."""
    log = tmp_path / f"{name}-{mode}.log"
    shim = tmp_path / name
    extra = f' --fake-store "{store}"' if store else ""
    shim.write_text(
        "#!/bin/sh\n"
        f'exec "{sys.executable}" -I "{FAKE}" --fake-mode {mode} --fake-log "{log}" '
        f'--fake-version {version}{extra} "$@"\n', encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return shim, log


def read_log(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


def sent_methods(log: Path) -> list[str]:
    return [e["frame"].get("method") for e in read_log(log) if e.get("event") == "recv" and e["frame"].get("method")]


def spawn_event(log: Path) -> dict:
    return next(e for e in read_log(log) if e.get("event") == "spawn")


def settings_for(shim: Path, **overrides):
    from tools.external_worker_runtime import antigravity_settings
    base = antigravity_settings({"external_workers": {"antigravity": {
        "command": str(shim), "startup_timeout_seconds": 5, "cancel_timeout_seconds": 2}}})
    return replace(base, **overrides)


def new_session(tmp_path: Path, mode: str = "ok", *, cwd: Path | None = None, store: Path | None = None, **kwargs):
    """A started :class:`AntigravitySession` against the fake server in ``mode``; returns ``(session, log)``."""
    from agent.transports.antigravity_acp_session import AntigravitySession
    shim, log = make_agy(tmp_path, mode, store=store)
    workdir = cwd or tmp_path / "ws"
    workdir.mkdir(exist_ok=True)
    session = AntigravitySession(settings_for(shim, **kwargs.pop("settings", {})), str(shim), "1.5.21",
                                 cwd=str(workdir), owner_home=os.environ.get("HERMES_HOME"), **kwargs)
    return session, log
