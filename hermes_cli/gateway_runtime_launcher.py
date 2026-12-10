"""Which code an on-demand gateway start runs, and whether it may happen (hermes-agent-dkt.69).

A client that finds its profile's gateway absent starts one (``ensure_gateway_runtime``). By
default that daemon runs the CLIENT's interpreter and checkout with the client's environment, so a
CLI call from another worktree, or with another ``PYTHONPATH``, starts the profile's gateway from
different code. A profile can pin that in its own config.yaml (read from the TARGET profile's file,
never the caller's):

  gateway:
    on_demand_start: false     # clients never start it: they get ``on_demand_start_refused``
    launcher: /abs/path/to/it  # an on-demand start runs ``<launcher> gateway run ...``, clean env

A launcher start carries only the variables a login session has (``CLEAN_ENV_KEYS``) plus the
target's ``HERMES_HOME``: the launcher itself sets anything else its gateway needs.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

REFUSED = "on_demand_start_refused"
REFUSED_DETAIL = ("this profile's gateway is never started on demand (gateway.on_demand_start: false); "
                  "start it with its own launcher")
# What a launchd job or login shell would have; nothing that selects code (PYTHONPATH, VIRTUAL_ENV,
# PYTHONHOME) and nothing Hermes-specific from the caller.
CLEAN_ENV_KEYS = ("HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE")


@dataclass(frozen=True)
class OnDemandPolicy:
    allowed: bool = True
    launcher: Optional[Path] = None


def on_demand_policy(profile_home: Path) -> OnDemandPolicy:
    """The target profile's own ``gateway.on_demand_start`` / ``gateway.launcher``. An unreadable
    file keeps the default (allowed, the caller's code), as ``profile_is_standalone`` does."""
    from hermes_cli.config import read_user_config_raw
    try:
        gateway = (read_user_config_raw(Path(profile_home) / "config.yaml") or {}).get("gateway")
    except Exception:  # a broken file is the gateway's own startup error to report
        return OnDemandPolicy()
    if not isinstance(gateway, dict):
        return OnDemandPolicy()
    launcher = gateway.get("launcher")
    path = Path(os.path.expanduser(launcher)) if isinstance(launcher, str) and launcher.strip() else None
    return OnDemandPolicy(allowed=gateway.get("on_demand_start", True) is not False, launcher=path)


def launcher_spec(profile_home: Path, launcher: Path, args: list[str]) -> tuple[list[str], dict[str, str]]:
    """``launcher`` with ``args`` (``gateway run ...``) and a clean environment for ``profile_home``."""
    if not launcher.is_absolute() or not os.access(launcher, os.X_OK) or not launcher.is_file():
        from hermes_cli.gateway_runtime_service import RuntimeStartError
        raise RuntimeStartError("launcher_unavailable")
    env = {k: os.environ[k] for k in CLEAN_ENV_KEYS if k in os.environ}
    env.update(HERMES_HOME=str(profile_home), HERMES_GATEWAY_DETACHED="1", PYTHONIOENCODING="utf-8")
    return [str(launcher), *args], env
