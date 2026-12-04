"""Daemon configuration: everything the helper executes comes from here, never from a request.

``install.sh`` writes ``<HERMES_HOME>/restart-helper/config.json`` (mode 0600) with absolute
paths. The daemon reads it once at startup and refuses to start when it is missing, malformed,
writable by group/others, or names a binary that is not an executable file.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import MISSING, dataclass, fields
from pathlib import Path
from typing import Any, Dict, Optional

from restart_helper_protocol import read_json

LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class ConfigError(ValueError):
    """The helper configuration is unusable; the daemon must not start."""


@dataclass(frozen=True)
class HelperConfig:
    hermes_bin: str
    checkout: str
    git_bin: str = "/usr/bin/git"
    launchctl_bin: str = "/bin/launchctl"
    dashboard_label: str = "ai.hermes.dashboard"
    gateway_port: int = 8642
    dashboard_url: Optional[str] = None
    min_interval_seconds: float = 30.0
    max_per_hour: int = 6
    max_request_age_seconds: float = 300.0
    poll_interval_seconds: float = 1.0
    gateway_timeout_seconds: float = 900.0
    dashboard_timeout_seconds: float = 90.0
    require_clean_tree: bool = True

    def timeout_for(self, target: str) -> float:
        return self.gateway_timeout_seconds if target == "gateway" else self.dashboard_timeout_seconds


_PATH_FIELDS = ("hermes_bin", "git_bin", "launchctl_bin")
_NUMBER_FIELDS = (
    "min_interval_seconds", "max_request_age_seconds", "poll_interval_seconds",
    "gateway_timeout_seconds", "dashboard_timeout_seconds",
)


def _require_executable(name: str, value: Any) -> None:
    if not isinstance(value, str) or not os.path.isabs(value):
        raise ConfigError(f"{name} must be an absolute path")
    if not (os.path.isfile(value) and os.access(value, os.X_OK)):
        raise ConfigError(f"{name} is not an executable file: {value}")


def _require_number(name: str, value: Any, *, minimum: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < minimum:
        raise ConfigError(f"{name} must be a number >= {minimum}")


def _validate(values: dict[str, Any]) -> None:
    for name in _PATH_FIELDS:
        _require_executable(name, values.get(name))
    checkout = values.get("checkout")
    # `.git` is a directory in a clone and a file in a linked worktree.
    if not (isinstance(checkout, str) and os.path.isabs(checkout) and os.path.exists(os.path.join(checkout, ".git"))):
        raise ConfigError("checkout must be the absolute path of a git checkout")
    if not isinstance(values.get("dashboard_label"), str) or not LABEL_RE.match(values["dashboard_label"]):
        raise ConfigError("dashboard_label must be a launchd label")
    port = values.get("gateway_port")
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise ConfigError("gateway_port must be a TCP port number")
    url = values.get("dashboard_url")
    if url is not None and not (isinstance(url, str) and re.match(r"^https?://[^\s/]+$", url)):
        raise ConfigError("dashboard_url must look like http://host:port (no path)")
    for name in _NUMBER_FIELDS:
        _require_number(name, values.get(name), minimum=0.0)
    _require_number("max_per_hour", values.get("max_per_hour"), minimum=1)
    if not isinstance(values.get("require_clean_tree"), bool):
        raise ConfigError("require_clean_tree must be true or false")


def config_from_mapping(raw: dict[str, Any]) -> HelperConfig:
    known = {f.name for f in fields(HelperConfig)}
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"unknown config keys: {sorted(unknown)}")
    defaults = {f.name: f.default for f in fields(HelperConfig) if f.default is not MISSING}
    values = {**defaults, **raw}
    _validate(values)
    return HelperConfig(**values)


def load_config(path: Path) -> HelperConfig:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror}") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise ConfigError(f"{path} must be a regular file owned by this user")
    if info.st_mode & 0o022:
        raise ConfigError(f"{path} must not be writable by group or others")
    raw = read_json(path)
    if raw is None:
        raise ConfigError(f"{path} is not a JSON object")
    return config_from_mapping(raw)
