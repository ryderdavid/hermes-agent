"""Availability probe and settings for external worker runtimes (``delegation.external_workers``).

A library, not a registered tool. The only runtime today is Antigravity over ACP: an explicitly
requested ``delegate_task`` task runs the user's installed, unmodified ``agy acp`` as its own agent
loop (agent/antigravity_runtime.py). Nothing here starts a session or touches the network: the
probe runs ``agy --version`` only, cached per binary path and mtime.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
from dataclasses import dataclass
from typing import Any, Mapping, Optional

#: The version proven by the recorded handshake (tests/fixtures/antigravity_acp/handshake_1_5_21.json).
#: Raise it only to a version that passed the live release smoke (docs/releases).
ANTIGRAVITY_TESTED_MIN_VERSION = (1, 5, 21)
ANTIGRAVITY_INSTALL_HINT = (
    "Install Antigravity CLI (https://antigravity.google/docs/cli/) or set "
    "delegation.external_workers.antigravity.command to the agy path."
)
CONFIG_PATH = "delegation.external_workers.antigravity"

_DEFAULTS: dict[str, Any] = {
    "enabled": "auto",
    "command": "agy",
    "sandbox": True,
    "add_dirs": [],
    "agent": None,
    "default_model": None,
    "default_effort": None,
    "startup_timeout_seconds": 30,
    "turn_timeout_seconds": None,
    "idle_timeout_seconds": 600,
    "cancel_timeout_seconds": 10,
    "max_workers": 2,
}


@dataclass(frozen=True)
class AntigravitySettings:
    """``delegation.external_workers.antigravity`` with code defaults filled in."""

    enabled: str = "auto"
    command: str = "agy"
    sandbox: bool = True
    add_dirs: tuple[str, ...] = ()
    agent: Optional[str] = None
    default_model: Optional[str] = None
    default_effort: Optional[str] = None
    startup_timeout_seconds: float = 30.0
    turn_timeout_seconds: Optional[float] = None
    idle_timeout_seconds: float = 600.0
    cancel_timeout_seconds: float = 10.0
    max_workers: int = 2


@dataclass(frozen=True)
class Availability:
    ok: bool
    path: Optional[str] = None
    version: Optional[str] = None
    error: Optional[str] = None


def _enabled_value(raw: Any) -> str:
    if raw is True:
        return "true"
    if raw is False:
        return "false"
    text = str(raw or "auto").strip().lower()
    return text if text in ("auto", "true", "false") else "auto"


def _num(raw: Any, default: float) -> float:
    value = _opt_num(raw)
    return default if value is None else value


def _opt_num(raw: Any) -> Optional[float]:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def antigravity_settings(delegation_cfg: Optional[Mapping[str, Any]]) -> AntigravitySettings:
    """Parse the Antigravity block of a ``delegation`` config section (malformed values → defaults)."""
    section = (delegation_cfg or {}).get("external_workers") if isinstance(delegation_cfg, Mapping) else None
    raw = section.get("antigravity") if isinstance(section, Mapping) else None
    raw = raw if isinstance(raw, Mapping) else {}
    merged = {**_DEFAULTS, **{k: v for k, v in raw.items() if v is not None}}
    child_timeout = _opt_num((delegation_cfg or {}).get("child_timeout_seconds"))
    add_dirs = merged.get("add_dirs")
    try:
        max_workers = max(1, int(merged.get("max_workers") or 2))
    except (TypeError, ValueError):
        max_workers = 2
    return AntigravitySettings(
        enabled=_enabled_value(merged.get("enabled")),
        command=str(merged.get("command") or "agy"),
        sandbox=merged.get("sandbox") is not False,
        add_dirs=tuple(str(d) for d in add_dirs) if isinstance(add_dirs, (list, tuple)) else (),
        agent=str(merged["agent"]) if merged.get("agent") else None,
        default_model=str(merged["default_model"]).strip() or None if merged.get("default_model") else None,
        default_effort=str(merged["default_effort"]).strip() or None if merged.get("default_effort") else None,
        startup_timeout_seconds=_num(merged.get("startup_timeout_seconds"), 30.0),
        turn_timeout_seconds=_opt_num(merged.get("turn_timeout_seconds")) or child_timeout,
        idle_timeout_seconds=_num(merged.get("idle_timeout_seconds"), 600.0),
        cancel_timeout_seconds=_num(merged.get("cancel_timeout_seconds"), 10.0),
        max_workers=max_workers,
    )


def parse_agy_version(output: str) -> Optional[tuple[int, int, int]]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", output or "")
    return tuple(int(g) for g in match.groups()) if match else None  # type: ignore[return-value]


def _resolve_command(command: str) -> Optional[str]:
    from hermes_platform.resolver import locate_command
    resolution = locate_command(command)
    return resolution.command[0] if resolution.found and resolution.command else None


_probe_cache: dict[tuple[str, float], tuple[Optional[str], Optional[str]]] = {}
_probe_lock = threading.Lock()


def _version_of(path: str) -> tuple[Optional[str], Optional[str]]:
    """``(version text, error)`` from ``<path> --version`` (5 s), cached per path and mtime."""
    try:
        key = (path, os.stat(path).st_mtime)
    except OSError as exc:
        return None, f"cannot stat {path}: {exc}"
    with _probe_lock:
        if key in _probe_cache:
            return _probe_cache[key]
    try:
        proc = subprocess.run([path, "--version"], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=5, stdin=subprocess.DEVNULL, check=False)
        result: tuple[Optional[str], Optional[str]] = (
            (proc.stdout.strip() or proc.stderr.strip(), None) if proc.returncode == 0
            else (None, f"`{path} --version` exited {proc.returncode}"))
    except subprocess.TimeoutExpired:
        result = (None, f"`{path} --version` timed out after 5s")
    except OSError as exc:
        result = (None, f"`{path} --version` failed: {exc}")
    with _probe_lock:
        _probe_cache[key] = result
    return result


def probe_antigravity(settings: AntigravitySettings) -> Availability:
    """Whether the Antigravity runtime can be offered: enabled, ``agy`` resolvable, version at or
    above the tested minimum. Each failure carries the cause and the fix."""
    if settings.enabled == "false":
        return Availability(False, error=(
            f"The Antigravity worker runtime is disabled ({CONFIG_PATH}.enabled: false). "
            f"Set it to auto or true to allow Antigravity workers."))
    path = _resolve_command(settings.command)
    if path is None:
        return Availability(False, error=(
            f"Antigravity CLI is not installed: no executable {settings.command!r} was found. "
            f"{ANTIGRAVITY_INSTALL_HINT}"))
    text, err = _version_of(path)
    if err:
        return Availability(False, path=path, error=f"Antigravity CLI at {path} is not usable: {err}.")
    version = parse_agy_version(text or "")
    need = ".".join(map(str, ANTIGRAVITY_TESTED_MIN_VERSION))
    if version is None:
        return Availability(False, path=path, error=(
            f"Could not parse the Antigravity CLI version from {(text or '')[:80]!r} ({path}). "
            f"Hermes requires agy {need} or newer."))
    have = ".".join(map(str, version))
    if version < ANTIGRAVITY_TESTED_MIN_VERSION:
        return Availability(False, path=path, version=have, error=(
            f"Antigravity CLI {have} is older than the tested minimum {need}. Update agy, then retry."))
    return Availability(True, path=path, version=have)


def antigravity_offered(delegation_cfg: Optional[Mapping[str, Any]]) -> bool:
    """Whether ``delegate_task`` offers ``worker_runtime`` this session (enabled and available)."""
    return probe_antigravity(antigravity_settings(delegation_cfg)).ok
