"""Antigravity availability probe and settings: each unavailable cause carries its fix, and the probe
only ever runs ``agy --version`` (no session, no network)."""

from __future__ import annotations

import pytest

from tests.agent._antigravity_fixtures import make_agy, read_log
from tools.external_worker_runtime import (
    ANTIGRAVITY_TESTED_MIN_VERSION, antigravity_settings, parse_agy_version, probe_antigravity,
)


def _cfg(**block):
    return {"external_workers": {"antigravity": block}}


def test_defaults():
    s = antigravity_settings({})
    assert (s.enabled, s.command, s.sandbox, s.max_workers) == ("auto", "agy", True, 2)
    assert (s.startup_timeout_seconds, s.idle_timeout_seconds, s.cancel_timeout_seconds) == (30, 600, 10)
    assert s.turn_timeout_seconds is None
    assert antigravity_settings({"child_timeout_seconds": 90}).turn_timeout_seconds == 90
    assert ANTIGRAVITY_TESTED_MIN_VERSION == (1, 5, 21)


def test_disabled_never_probes(tmp_path):
    shim, log = make_agy(tmp_path)
    result = probe_antigravity(antigravity_settings(_cfg(enabled=False, command=str(shim))))
    assert not result.ok and "enabled: false" in result.error
    assert read_log(log) == []


def test_missing_binary(tmp_path):
    result = probe_antigravity(antigravity_settings(_cfg(command=str(tmp_path / "nope" / "agy"))))
    assert not result.ok
    assert "Antigravity CLI is not installed" in result.error
    assert "delegation.external_workers.antigravity.command" in result.error


@pytest.mark.parametrize("version,needle", [
    ("1.4.9", "older than the tested minimum 1.5.21"),
    ("garbage", "Could not parse the Antigravity CLI version"),
])
def test_bad_versions(tmp_path, version, needle):
    shim, log = make_agy(tmp_path, version=version)
    result = probe_antigravity(antigravity_settings(_cfg(command=str(shim))))
    assert not result.ok and needle in result.error
    assert read_log(log) == []  # --version only: the ACP server was never started


def test_available(tmp_path):
    shim, _ = make_agy(tmp_path)
    result = probe_antigravity(antigravity_settings(_cfg(command=str(shim))))
    assert result.ok and result.version == "1.5.21" and result.path == str(shim)


def test_parse_version():
    assert parse_agy_version("1.5.21\n") == (1, 5, 21)
    assert parse_agy_version("agy") is None
