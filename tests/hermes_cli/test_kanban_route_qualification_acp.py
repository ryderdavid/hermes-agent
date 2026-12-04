"""The external-agent lane's qualification harness: Antigravity through ``agy acp`` (hermes-agent-dkt.32).

Spec: beads-epic-runner, design Decision 15 ("Antigravity through ACP", "Only qualified routes are
offered"); requirements "Antigravity through ACP runs with a private, signed-in home" and
"Qualification is per route and per version".

``agy`` is the fake ACP server in ``qualify`` mode on ``PATH``, so the whole suite runs through the
real adapter, the real seal and the real Hermes MCP server without spending quota.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pytest
import yaml

from agent.transports import antigravity_acp_seal as seal
from hermes_cli import kanban_epic_routes as registry
from hermes_cli import kanban_route_qualification as q
from tests.agent._antigravity_fixtures import FAKE
from tests.hermes_cli.test_kanban_epic_run_routes import conn, kanban_home
from tests.hermes_cli.test_kanban_route_qualification import fake_bin

pytestmark = [pytest.mark.usefixtures("epic_beads_healthy"),
              pytest.mark.skipif(seal.available() is not None, reason="the agy acp seal needs macOS sandbox-exec")]

ROUTE = {"provider": "antigravity-acp", "lane": "external-agent", "adapter": "antigravity_acp", "approved": True,
         "endpoint": "acp://agy", "credential_sources": ["agy"], "vendor_cli": "agy", "plan_models": ["gemini-4-neon"]}


@pytest.fixture
def agy(fake_bin, tmp_path):
    """A signed-in private agy home and the fake ``agy`` on ``PATH``."""
    home = tmp_path / "agy-home"
    home.mkdir()
    (home / ".fake-signed-in").write_text("")
    shim = fake_bin / "agy"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{FAKE}" --fake-mode qualify '
                    f'--fake-log "{home}/fake.log" "$@"\n')
    shim.chmod(0o755)
    return home


def _write_config(kanban_home, tmp_path, home):
    config = {"kanban": {"run_routes": {"agy-acp": ROUTE},
                         "run_worker": {"run_artifacts_root": str(tmp_path / "artifacts"), "acp_home": str(home)}},
              "delegation": {"external_workers": {"antigravity": {
                  "command": "agy", "startup_timeout_seconds": 30, "cancel_timeout_seconds": 3}}}}
    (kanban_home / "config.yaml").write_text(yaml.safe_dump(config))
    return config


def _qualify_cli(*argv):
    from hermes_cli import kanban
    from hermes_cli.kanban_parser import build_parser
    parser = argparse.ArgumentParser()
    build_parser(parser.add_subparsers(dest="cmd"))
    return kanban.kanban_command(parser.parse_args(["kanban", "qualify-route", *argv]))


@pytest.mark.live_system_guard_bypass  # the cancel check's processes are reparented out of the test subtree
def test_qualify_route_runs_the_external_agent_suite_through_agy_acp(conn, kanban_home, tmp_path, agy, capsys):
    _write_config(kanban_home, tmp_path, agy)
    code = _qualify_cli("agy-acp", "--json")
    payload = json.loads(capsys.readouterr().out)
    checks = {c["name"]: c for c in payload["checks"]}
    assert code == 0 and payload["passed"] is True, json.dumps(checks, indent=1)
    assert set(checks) == set(q.CHECKS)
    assert payload["lane"] == "external-agent" and payload["vendor_cli_version"] == "1.5.21"
    assert payload["adapter_version"].startswith("antigravity_acp src:")
    assert "Keychains folder" in checks["fixed_denies"]["detail"]
    assert "known gap" in checks["fixed_denies"]["detail"]  # the private home's sign-in, stated plainly
    assert "sign_in (recognised)" in checks["outage_classification"]["detail"]
    record = conn.execute("SELECT * FROM epic_run_route_qualifications WHERE provider = ? ORDER BY id DESC",
                          ("antigravity-acp",)).fetchone()
    assert record["result"] == "passed" and record["lane"] == "external-agent"
    assert not list((tmp_path / "artifacts").iterdir())  # the throwaway world is gone


def test_an_unsigned_private_home_fails_the_suite(conn, kanban_home, tmp_path, agy, capsys):
    (agy / ".fake-signed-in").unlink()
    _write_config(kanban_home, tmp_path, agy)
    assert _qualify_cli("agy-acp") == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and "not signed in" in out


def test_the_external_agent_lane_qualifies_only_the_antigravity_acp_adapter(tmp_path):
    factory = q.harness_for(registry.parse_route("agy-acp", ROUTE), {})
    assert factory.driver == "agy-acp"
    other = registry.parse_route("gemini", {**ROUTE, "adapter": "gemini_acp"})
    with pytest.raises(q.QualificationError, match="only the antigravity_acp adapter"):
        factory(other, "gemini-4-neon")
