"""The only place the restart helper builds commands or touches live services.

Every argv here is assembled from ``HelperConfig`` and constants; no request field is ever an
argv element, and nothing runs through a shell. The daemon talks to this module through four
methods (``pid``, ``restart``, ``health``, ``checkout_state``), so tests substitute a fake.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from restart_helper_config import HelperConfig

HTTP_PROBE_TIMEOUT_SECONDS = 3.0
GIT_TIMEOUT_SECONDS = 15.0
LAUNCHCTL_PRINT_TIMEOUT_SECONDS = 10.0
OUTPUT_TAIL_CHARS = 4000
DEFAULT_DASHBOARD_PORT = 9119
_FIXED_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
_DASHBOARD_LOG_RE = re.compile(r"Dashboard binding to (\S+)")
_LAUNCHCTL_PID_RE = re.compile(r"^\s*pid = (\d+)\s*$", re.MULTILINE)


@dataclass
class CommandResult:
    argv: list[str]
    returncode: Optional[int]
    output: str = ""
    timed_out: bool = False
    duration_seconds: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "argv": self.argv,
            "returncode": self.returncode,
            "timed_out": self.timed_out,
            "duration_seconds": round(self.duration_seconds, 3),
            "output_tail": self.output[-OUTPUT_TAIL_CHARS:],
        }


@dataclass
class ProbeResult:
    ok: bool
    url: str
    status: Optional[int] = None
    error: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "url": self.url, "status": self.status, "error": self.error, **self.extra}


def http_status(url: str, *, timeout: float = HTTP_PROBE_TIMEOUT_SECONDS) -> tuple[Optional[int], Optional[str]]:
    """``(status, error)`` for a GET; proxies from the environment are ignored."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as response:
            return response.status, None
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, str(getattr(exc, "reason", exc))


def _format_host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _option_value(argv: list[str], name: str) -> Optional[str]:
    for index, token in enumerate(argv):
        if token == name and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith(name + "="):
            return token.split("=", 1)[1]
    return None


def _dashboard_from_plist(plist_path: Path) -> tuple[Optional[str], Optional[str]]:
    try:
        with open(plist_path, "rb") as handle:
            argv = plistlib.load(handle).get("ProgramArguments") or []
    except (OSError, ValueError, plistlib.InvalidFileException, AttributeError):
        return None, None
    argv = [str(token) for token in argv]
    return _option_value(argv, "--host"), _option_value(argv, "--port")


def _dashboard_host_from_log(log_path: Path, *, tail_bytes: int = 256 * 1024) -> Optional[str]:
    try:
        with open(log_path, "rb") as handle:
            handle.seek(max(0, os.fstat(handle.fileno()).st_size - tail_bytes))
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    matches = _DASHBOARD_LOG_RE.findall(text)
    return matches[-1] if matches else None


def discover_dashboard_base_url(
    config: HelperConfig, hermes_home: Path, launch_agents_dir: Path
) -> tuple[str, str]:
    """``(base_url, source)``: config, then the dashboard LaunchAgent's ``--host/--port``, then
    the last ``Dashboard binding to`` line in ``logs/gui.log``, then loopback."""
    if config.dashboard_url:
        return config.dashboard_url.rstrip("/"), "config"
    host, port = _dashboard_from_plist(launch_agents_dir / f"{config.dashboard_label}.plist")
    source = "launchagent_plist" if host else ""
    if not host:
        host = _dashboard_host_from_log(hermes_home / "logs" / "gui.log")
        source = "gui_log" if host else "default"
    host = host or "127.0.0.1"
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    port_number = int(port) if port and port.isdigit() else DEFAULT_DASHBOARD_PORT
    return f"http://{_format_host(host)}:{port_number}", source


def read_gateway_pid(hermes_home: Path) -> Optional[int]:
    """PID recorded in ``<HERMES_HOME>/gateway.pid`` (JSON record or bare integer), if alive."""
    try:
        text = (hermes_home / "gateway.pid").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        record = json.loads(text)
    except ValueError:
        return None
    raw = record.get("pid") if isinstance(record, dict) else record
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return None
    return raw if _pid_alive(raw) else None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)  # windows-footgun: ok — helper is macOS-only (launchd)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class LaunchdServices:
    """Restart/probe the production gateway and dashboard on macOS."""

    def __init__(
        self,
        config: HelperConfig,
        hermes_home: Path,
        *,
        uid: Optional[int] = None,
        home: Optional[Path] = None,
        runner: Runner = subprocess.run,
    ) -> None:
        self.config = config
        self.hermes_home = Path(hermes_home)
        self.uid = os.getuid() if uid is None else uid
        self.home = Path(home) if home else Path.home()
        self._run = runner

    # -- commands ---------------------------------------------------------------------------

    def restart_argv(self, target: str) -> list[str]:
        if target == "gateway":
            return [self.config.hermes_bin, "gateway", "restart"]
        if target == "dashboard":
            return [self.config.launchctl_bin, "kickstart", "-k", f"gui/{self.uid}/{self.config.dashboard_label}"]
        raise ValueError(f"no restart command for target {target!r}")

    def child_env(self) -> dict[str, str]:
        """A clean environment: no inherited gateway/supervisor markers or credentials."""
        return {
            "HOME": str(self.home),
            "HERMES_HOME": str(self.hermes_home),
            "PATH": f"{os.path.dirname(self.config.hermes_bin)}:{_FIXED_PATH}",
            "LANG": "en_US.UTF-8",
        }

    def restart(self, target: str, timeout: float) -> CommandResult:
        argv = self.restart_argv(target)
        started = time.monotonic()
        try:
            completed = self._run(
                argv, env=self.child_env(), cwd=str(self.hermes_home), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            output = exc.output.decode("utf-8", "replace") if isinstance(exc.output, bytes) else (exc.output or "")
            return CommandResult(argv, None, output, True, time.monotonic() - started)
        except OSError as exc:
            return CommandResult(argv, None, f"could not start: {exc}", False, time.monotonic() - started)
        return CommandResult(argv, completed.returncode, completed.stdout or "", False, time.monotonic() - started)

    def _capture(self, argv: list[str], timeout: float) -> Optional[str]:
        try:
            completed = self._run(
                argv, env=self.child_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, timeout=timeout, check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        return completed.stdout if completed.returncode == 0 else None

    # -- probes -----------------------------------------------------------------------------

    def pid(self, target: str) -> Optional[int]:
        if target == "gateway":
            return read_gateway_pid(self.hermes_home)
        argv = [self.config.launchctl_bin, "print", f"gui/{self.uid}/{self.config.dashboard_label}"]
        output = self._capture(argv, LAUNCHCTL_PRINT_TIMEOUT_SECONDS)
        match = _LAUNCHCTL_PID_RE.search(output or "")
        return int(match.group(1)) if match else None

    def health(self, target: str) -> ProbeResult:
        if target == "gateway":
            url = f"http://127.0.0.1:{self.config.gateway_port}/health"
            status, error = http_status(url)
            return ProbeResult(status == 200, url, status, error)
        base, source = discover_dashboard_base_url(
            self.config, self.hermes_home, self.home / "Library" / "LaunchAgents"
        )
        url = f"{base}/api/status"
        status, error = http_status(url)
        # Reachable is enough: the dashboard's auth gate may answer 401/403.
        return ProbeResult(status is not None and status < 500, url, status, error, {"url_source": source})

    def checkout_state(self) -> dict[str, Any]:
        git = [self.config.git_bin, "-C", self.config.checkout]
        head = self._capture(git + ["rev-parse", "HEAD"], GIT_TIMEOUT_SECONDS)
        if head is None:
            return {"error": "git rev-parse HEAD failed"}
        status = self._capture(git + ["status", "--porcelain", "--untracked-files=no"], GIT_TIMEOUT_SECONDS)
        branch = self._capture(git + ["symbolic-ref", "--quiet", "--short", "HEAD"], GIT_TIMEOUT_SECONDS)
        tags = self._capture(git + ["tag", "--points-at", "HEAD"], GIT_TIMEOUT_SECONDS) or ""
        return {
            "head": head.strip(),
            "branch": branch.strip() if branch else None,
            "tags": [line.strip() for line in tags.splitlines() if line.strip()],
            "dirty": None if status is None else bool(status.strip()),
        }
