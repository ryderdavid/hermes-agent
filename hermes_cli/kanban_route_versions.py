"""Installed versions of a worker route's adapter and vendor CLI (hermes-agent-dkt.28, task 6.2).

Design Decision 15 of ``beads-epic-runner`` ("Only qualified routes are offered"): a route's
qualification record names the Hermes adapter version and, where the route invokes one, the
``claude`` or ``agy`` version. Before admitting work the run compares what is installed now with
the record (:mod:`hermes_cli.kanban_epic_routes`), and a mismatch withdraws the route.

* **Adapter version.** A plugin adapter (``$HERMES_HOME/plugins/<adapter>/plugin.yaml``) is its
  manifest's ``version``; when Hermes confines the route's vendor CLI itself (``agy`` runs under
  Hermes's host seal, :data:`VENDOR_CLI_SEAL_SOURCES`), a digest of that seal's source is added, so
  a seal change withdraws the route like an adapter change (hermes-agent-dkt.71). A built-in adapter is a digest of its own source files, so it changes
  exactly when its code does. Any other adapter falls back to the Hermes version.
* **Vendor CLI version.** The first line of ``<cli> --version`` (``CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND``
  names a non-default ``claude``). A CLI that is missing or fails reports ``None``.

Probes are cached for :data:`CACHE_SECONDS`, because admission reads them on every claim.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

CACHE_SECONDS = 60.0
_REPO = Path(__file__).resolve().parents[1]

# Built-in adapters: the source files whose content is the adapter's version.
BUILTIN_ADAPTER_SOURCES: dict[str, tuple[str, ...]] = {
    "codex_responses": ("agent/codex_responses_adapter.py", "agent/transports/codex.py"),
    "chat_completions": ("agent/transports/chat_completions.py",),
    "anthropic_messages": ("agent/transports/anthropic.py",),
    # Antigravity through ``agy acp`` (the external-agent lane, hermes-agent-dkt.32).
    "antigravity_acp": ("agent/transports/antigravity_acp.py", "agent/transports/antigravity_acp_session.py",
                        "agent/transports/antigravity_acp_options.py", "agent/transports/antigravity_acp_seal.py",
                        "agent/transports/antigravity_acp_run_worker.py",
                        "agent/transports/antigravity_run_worker_mcp.py"),
}

# Hermes code that confines a vendor CLI a plugin adapter starts: part of that route's adapter version.
VENDOR_CLI_SEAL_SOURCES: dict[str, tuple[str, ...]] = {
    "agy": ("agent/transports/antigravity_host_seal.py", "agent/transports/antigravity_acp_seal.py"),
}

# Environment variables that name a vendor CLI's command, when not the plain executable.
VENDOR_CLI_COMMAND_ENV = {"claude": "CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND"}


@dataclass(frozen=True)
class InstalledVersions:
    adapter_version: str
    vendor_cli: Optional[str] = None
    vendor_cli_version: Optional[str] = None


def _plugin_version(adapter: str) -> Optional[str]:
    from hermes_constants import get_hermes_home
    manifest = Path(get_hermes_home()) / "plugins" / adapter / "plugin.yaml"
    if not manifest.is_file():
        return None
    import yaml
    try:
        data = yaml.safe_load(manifest.read_text(encoding="utf-8-sig")) or {}
    except (OSError, yaml.YAMLError):
        return f"{adapter} plugin (unreadable manifest)"
    version = data.get("version") if isinstance(data, dict) else None
    return f"{adapter} plugin {version or '(no version)'}"


def _source_digest(adapter: str, files: tuple[str, ...]) -> str:
    digest = hashlib.sha256()
    for rel in files:
        digest.update(rel.encode() + b"\0")
        try:
            digest.update((_REPO / rel).read_bytes())
        except OSError:
            digest.update(b"(missing)")
        digest.update(b"\0")
    return f"{adapter} src:{digest.hexdigest()[:12]}"


def adapter_version(adapter: str, vendor_cli: Optional[str] = None) -> str:
    """The installed version of a route's Hermes adapter (see the module docstring)."""
    plugin = _plugin_version(adapter)
    if plugin is not None:
        seal = VENDOR_CLI_SEAL_SOURCES.get(vendor_cli or "")
        return plugin if seal is None else f"{plugin} + {_source_digest(f'{vendor_cli} seal', seal)}"
    if adapter in BUILTIN_ADAPTER_SOURCES:
        return _source_digest(adapter, BUILTIN_ADAPTER_SOURCES[adapter])
    from hermes_cli.version_info import get_version_info
    return f"{adapter} hermes {get_version_info().display_version}"


def vendor_cli_command(cli: str) -> list[str]:
    env = VENDOR_CLI_COMMAND_ENV.get(cli)
    configured = os.environ.get(env, "").strip() if env else ""
    return shlex.split(configured) if configured else [cli]


def vendor_cli_version(cli: str, *, timeout: float = 20.0) -> Optional[str]:
    """First non-empty line of ``<cli> --version``, or None when the CLI is missing or fails."""
    argv = vendor_cli_command(cli)
    if shutil.which(argv[0]) is None:
        return None
    try:
        result = subprocess.run([*argv, "--version"], capture_output=True, text=True, timeout=timeout,
                                stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    line = next((ln.strip() for ln in (result.stdout or "").splitlines() if ln.strip()), "")
    return line or None


def probe(adapter: str, vendor_cli: Optional[str]) -> InstalledVersions:
    return InstalledVersions(adapter_version(adapter, vendor_cli), vendor_cli,
                             vendor_cli_version(vendor_cli) if vendor_cli else None)


VersionProbe = Callable[[str, Optional[str]], InstalledVersions]

_cache: dict[tuple[str, Optional[str]], tuple[float, InstalledVersions]] = {}
_lock = threading.Lock()


def _cached_probe(adapter: str, vendor_cli: Optional[str]) -> InstalledVersions:
    key = (adapter, vendor_cli)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < CACHE_SECONDS:
            return hit[1]
    found = probe(adapter, vendor_cli)
    with _lock:
        _cache[key] = (now, found)
    return found


_PROBE: VersionProbe = _cached_probe


def set_version_probe(fn: Optional[VersionProbe]) -> None:
    """Replace how installed versions are read (tests; None restores the real, cached probe)."""
    global _PROBE
    _PROBE = fn or _cached_probe
    clear_cache()


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def installed_versions(adapter: str, vendor_cli: Optional[str] = None) -> InstalledVersions:
    return _PROBE(adapter, vendor_cli)


__all__ = [
    "BUILTIN_ADAPTER_SOURCES", "CACHE_SECONDS", "VENDOR_CLI_SEAL_SOURCES", "InstalledVersions", "adapter_version", "clear_cache",
    "installed_versions", "probe", "set_version_probe", "vendor_cli_command", "vendor_cli_version",
]
