"""The project board's four reads over the real gateway handlers (hermes-agent-7wa.5).

Each reply must satisfy its contract exactly (results forbid unknown fields), and each failure maps to
its error code: no such project 5062, bad argument 5063, read failure 5064, no such issue or run 5065.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from hermes_cli import project_beads as pb
from tui_gateway import server
from tui_gateway.contracts import project_board as contract
from tests.hermes_cli.test_project_beads import FakeBd


def _call(method, params):
    return server._methods[method](1, params)


def _ok(method, params):
    resp = _call(method, params)
    assert "error" not in resp, resp.get("error")
    return resp["result"]


@pytest.fixture
def project_id(tmp_path, monkeypatch):
    folder = tmp_path / "repo"
    (folder / ".beads").mkdir(parents=True)
    monkeypatch.setattr(pb, "_bd_path", lambda: "/opt/fake/bd")
    monkeypatch.setattr(pb, "_run", FakeBd())
    return _ok("projects.create", {"name": "Board demo", "folders": [str(folder)]})["project"]["id"]


def test_the_board_read_matches_its_contract(project_id):
    result = _ok("projects.beads", {"id": project_id})
    contract.ProjectBeadsResult.model_validate(result)
    assert result["project_id"] == project_id and {i["id"] for i in result["issues"]} == {"hp-1", "hp-2", "hp-3", "hp-4"}


def test_one_issue_matches_its_contract(project_id):
    result = _ok("projects.beads.issue", {"id": project_id, "issue_id": "hp-2"})
    contract.ProjectBeadsIssueResult.model_validate(result)


def test_live_runs_match_their_contract_when_there_are_none(project_id):
    result = _ok("epic_runs.live", {"id": project_id})
    contract.EpicRunsLiveResult.model_validate(result)
    assert result["runs"] == [] and result["cards"] == []


@pytest.mark.parametrize("method, params, code", [
    ("projects.beads", {"id": "nope"}, 5062),
    ("projects.beads.issue", {"id": "nope", "issue_id": "hp-1"}, 5062),
    ("epic_runs.live", {"id": "nope"}, 5062),
    ("epic_runs.card", {"id": "nope", "run_id": "er_x", "issue_id": "hp-1"}, 5062),
])
def test_an_unknown_project_is_5062(method, params, code):
    assert _call(method, params)["error"]["code"] == code


def test_a_bad_issue_id_is_5063_and_an_unknown_one_5065(project_id):
    assert _call("projects.beads.issue", {"id": project_id, "issue_id": "--json"})["error"]["code"] == 5063
    assert _call("projects.beads.issue", {"id": project_id, "issue_id": "hp-99"})["error"]["code"] == 5065


def test_an_unknown_run_is_5065(project_id):
    assert _call("epic_runs.card", {"id": project_id, "run_id": "er_none", "issue_id": "hp-1"})["error"]["code"] == 5065


def test_a_failed_bd_read_is_5064_without_host_details(project_id, monkeypatch):
    monkeypatch.setattr(pb, "_run", FakeBd(fail=subprocess.TimeoutExpired("bd", 20)))
    error = _call("projects.beads", {"id": project_id})["error"]
    assert error["code"] == 5064 and "timed out" in error["message"]


def test_the_four_reads_are_registered_long_running():
    assert {"projects.beads", "projects.beads.issue", "epic_runs.live", "epic_runs.card"} <= server._LONG_HANDLERS
