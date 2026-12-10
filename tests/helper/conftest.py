"""Fixtures for the out-of-tree restart helper (``helper/restart-helper/``).

The helper is stdlib-only and not a package (its directory name has a hyphen), so tests put
that directory on ``sys.path`` exactly as its own entry points do. ``FakeServices`` stands in
for ``LaunchdServices`` so no test ever touches launchd, the gateway or the dashboard.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Dict, List, Optional

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER_DIR = REPO_ROOT / "helper" / "restart-helper"
CLIENT_PATH = HELPER_DIR / "request-restart"
HEAD_SHA = "a" * 40

if str(HELPER_DIR) not in sys.path:
    sys.path.insert(0, str(HELPER_DIR))

from restart_helper_config import HelperConfig
from restart_helper_protocol import HelperPaths, build_request, submit_request
from restart_helper_services import CommandResult, ProbeResult


def load_client() -> ModuleType:
    """Import the extensionless ``request-restart`` client as a module."""
    loader = importlib.machinery.SourceFileLoader("restart_helper_client", str(CLIENT_PATH))
    spec = importlib.util.spec_from_loader("restart_helper_client", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class FakeClock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeServices:
    """Records restarts; by default each restart yields a new healthy PID."""

    def __init__(self) -> None:
        self.pids: dict[str, Optional[int]] = {"gateway": 100, "dashboard": 200}
        self.restarts: list[str] = []
        self.returncode = {"gateway": 0, "dashboard": 0}
        self.command_timed_out: set = set()
        self.healthy = {"gateway": True, "dashboard": True}
        self.replace_pid = True
        self.checkout = {"head": HEAD_SHA, "branch": "release", "tags": ["v1.0.0-you.1"], "dirty": False}

    def pid(self, target: str) -> Optional[int]:
        return self.pids[target]

    def restart(self, target: str, timeout: float) -> CommandResult:
        self.restarts.append(target)
        if self.replace_pid:
            self.pids[target] = (self.pids[target] or 0) + 1
        return CommandResult(["fake-restart", target], self.returncode[target], "fake output",
                             target in self.command_timed_out)

    def health(self, target: str) -> ProbeResult:
        ok = self.healthy[target]
        return ProbeResult(ok, f"http://127.0.0.1/fake/{target}", 200 if ok else 503)

    def checkout_state(self) -> dict:
        return dict(self.checkout)


@pytest.fixture
def helper_home(tmp_path: Path) -> Path:
    home = tmp_path / "hermes-home"
    home.mkdir()
    return home


@pytest.fixture
def helper_paths(helper_home: Path) -> HelperPaths:
    return HelperPaths.for_home(helper_home)


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def fake_services() -> FakeServices:
    return FakeServices()


def make_config(**overrides) -> HelperConfig:
    values = dict(hermes_bin="/usr/bin/true", checkout=str(REPO_ROOT), min_interval_seconds=30.0, max_per_hour=6,
                  max_request_age_seconds=300.0, poll_interval_seconds=1.0, gateway_timeout_seconds=60.0,
                  dashboard_timeout_seconds=30.0)
    values.update(overrides)
    return HelperConfig(**values)


@pytest.fixture
def make_helper(helper_paths, fake_services, fake_clock):
    from restart_helper_daemon import RestartHelper

    def _make(services=None, uid=None, **config_overrides):
        helper = RestartHelper(helper_paths, make_config(**config_overrides), services or fake_services,
                               clock=fake_clock, sleep=fake_clock.sleep, uid=uid)
        helper.prepare()
        return helper

    return _make


@pytest.fixture
def submit(helper_paths, fake_clock):
    def _submit(target: str = "gateway", **fields):
        request = build_request(target, created_at=fields.pop("created_at", fake_clock.now), **fields)
        submit_request(helper_paths, request)
        return request

    return _submit
