"""The Android project board reads a project's Beads honestly (hermes-agent-7wa.1, .2).

A fake ``bd`` answers with the JSON shapes ``bd`` 1.2.2 prints (captured from a real project on
2026-12-04). Ready and blocked come from ``bd ready`` / ``bd blocked``; what an issue unlocks comes
from the list's ``blocks`` links, since ``bd show`` lists no dependents. Every failure is an error,
never a partial board, and nothing from the caller reaches the command line.
"""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from hermes_cli import project_beads as pb

LIST = [
    {"id": "hp-1", "title": "Live tiles", "status": "in_progress", "priority": 1, "issue_type": "feature",
     "labels": ["ui"], "assignee": "Ryder", "updated_at": "2026-12-04T08:00:00Z", "dependencies": []},
    {"id": "hp-2", "title": "Issue sheet", "status": "open", "priority": 2, "issue_type": "task",
     "updated_at": "2026-12-04T07:00:00Z",
     "dependencies": [{"issue_id": "hp-2", "depends_on_id": "hp-1", "type": "blocks"}]},
    {"id": "hp-3", "title": "Copy pass", "status": "open", "priority": 3, "issue_type": "task",
     "dependencies": [{"issue_id": "hp-3", "depends_on_id": "hp-1", "type": "related"}]},
    {"id": "hp-4", "title": "Old spike", "status": "closed", "priority": 2, "issue_type": "task",
     "closed_at": "2026-12-01T00:00:00Z", "close_reason": "done in you.60", "dependencies": []},
]
READY = [{"id": "hp-3", "title": "Copy pass", "status": "open"}]
BLOCKED = [{"id": "hp-2", "title": "Issue sheet", "status": "open", "blocked_by_count": 1, "blocked_by": ["hp-1"]}]
SHOW = {"hp-2": [{"id": "hp-2", "title": "Issue sheet", "status": "open", "priority": 2, "issue_type": "task",
                  "description": "The sheet.", "acceptance_criteria": "- Now panel while live\n- [x] Evidence ticks",
                  "comment_count": 2, "created_at": "2026-12-03T00:00:00Z",
                  "dependencies": [{"id": "hp-1", "title": "Live tiles", "status": "in_progress",
                                    "dependency_type": "blocks"},
                                   {"id": "hp-0", "title": "Epic", "status": "open", "dependency_type": "parent-child"}]}]}


class FakeBd:
    def __init__(self, *, fail=None, outputs=None):
        self.calls, self.fail, self.outputs = [], fail, outputs or {}

    def __call__(self, argv, cwd, env):
        self.calls.append((argv, cwd, dict(env)))
        if self.fail is not None:
            raise self.fail
        verb = argv[3]
        data = self.outputs.get(verb) or {"list": LIST, "ready": READY, "blocked": BLOCKED}.get(verb)
        if verb == "show":
            data = SHOW.get(argv[4], [])
        return subprocess.CompletedProcess(argv, 0, stdout=data if isinstance(data, str) else json.dumps(data), stderr="")


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / ".beads").mkdir()
    monkeypatch.setattr(pb, "_bd_path", lambda: "/opt/fake/bd")
    return SimpleNamespace(id="proj-1", primary_path=str(tmp_path), folders=[])


def board(project, **kw):
    return pb.read_board(project, runner=kw.pop("runner", FakeBd()), now=lambda: 1_000, **kw)


def test_issues_are_grouped_as_beads_reports_them(project):
    result = board(project)
    assert result["beads_present"] and result["done_total"] == 1 and not result["truncated"]
    by_id = {i["id"]: i for i in result["issues"]}
    assert by_id["hp-1"]["board_status"] == "in_progress"
    assert by_id["hp-2"]["board_status"] == "blocked" and by_id["hp-2"]["waiting_on"] == 1
    assert by_id["hp-3"]["board_status"] == "ready"
    assert by_id["hp-4"]["board_status"] == "done"
    # A blocks link unlocks; a related link does not.
    assert by_id["hp-1"]["unlocks"] == 1 and by_id["hp-3"]["unlocks"] == 0


def test_bd_runs_read_only_in_the_project_folder_with_a_clean_environment(project, monkeypatch):
    monkeypatch.setenv("BEADS_DIR", "/somewhere/else")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    fake = FakeBd()
    board(project, runner=fake, child_env={"PATH": "/usr/bin", "BEADS_DB": "x", "OPENAI_API_KEY": "sk", "LC_ALL": "C"})
    for argv, cwd, env in fake.calls:
        assert argv[:3] == ["/opt/fake/bd", "--readonly", "--sandbox"] and argv[-1] == "--json"
        assert cwd == project.primary_path
        assert env == {"PATH": "/usr/bin", "LC_ALL": "C"}


def test_a_project_without_beads_is_an_empty_state_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(pb, "_bd_path", lambda: "/opt/fake/bd")
    project = SimpleNamespace(id="p", primary_path=str(tmp_path), folders=[])
    fake = FakeBd()
    assert board(project, runner=fake) == {"project_id": "p", "read_at": 1_000, "beads_present": False,
                                           "issues": [], "done_total": 0, "truncated": False}
    assert fake.calls == []


@pytest.mark.parametrize("fail, message", [
    (subprocess.TimeoutExpired("bd", 20), "timed out"),
    (FileNotFoundError(), "not installed"),
    (OSError(), "failed"),
])
def test_a_failed_read_is_an_error(project, fail, message):
    with pytest.raises(pb.BeadsReadError, match=message):
        board(project, runner=FakeBd(fail=fail))


@pytest.mark.parametrize("output", ["not json", json.dumps({"id": "x"}), json.dumps([{"id": "a", "title": "", "status": "open"}]),
                                    json.dumps([{"id": "a", "title": "t", "status": "open"}] * 2)])
def test_malformed_output_is_an_error_never_a_partial_board(project, output):
    with pytest.raises(pb.BeadsReadError):
        board(project, runner=FakeBd(outputs={"list": output}))


def test_a_nonzero_exit_is_an_error(project):
    class Failing(FakeBd):
        def __call__(self, argv, cwd, env):
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="db locked: /secret/path")
    with pytest.raises(pb.BeadsReadError) as error:
        board(project, runner=Failing())
    assert "/secret" not in str(error.value)


def test_too_many_open_issues_says_truncated(project, monkeypatch):
    monkeypatch.setattr(pb, "MAX_ROWS", 2)
    result = board(project)
    assert result["truncated"] is True and len([i for i in result["issues"] if i["board_status"] != "done"]) == 2


def test_one_issue_in_full_with_what_it_waits_on_and_unlocks(project):
    issue = pb.read_issue(project, "hp-2", runner=FakeBd())["issue"]
    assert issue["board_status"] == "blocked" and issue["waiting_on"] == 1
    assert issue["waiting_on_issues"] == [{"id": "hp-1", "title": "Live tiles", "status": "in_progress"}]
    assert issue["unlocks_issues"] == []
    assert issue["parent"] == {"id": "hp-0", "title": None, "status": None}
    assert issue["acceptance_items"] == ["Now panel while live", "Evidence ticks"]
    assert issue["description"] == "The sheet." and issue["comment_count"] == 2


@pytest.mark.parametrize("bad", ["", "--json", "-x", "a b", "../etc", "x" * 200])
def test_an_issue_id_must_look_like_a_beads_id(project, bad):
    fake = FakeBd()
    with pytest.raises(ValueError):
        pb.read_issue(project, bad, runner=fake)
    assert fake.calls == []


def test_an_unknown_issue_is_not_found(project):
    with pytest.raises(LookupError):
        pb.read_issue(project, "hp-99", runner=FakeBd())


@pytest.mark.parametrize("text, items", [
    ("1. One\n2) Two", ["One", "Two"]),
    ("Works offline.\nAnd fast.", ["Works offline.\nAnd fast."]),
    ("- One\nnot a list line", ["- One\nnot a list line"]),
    ("", []),
    (None, []),
])
def test_acceptance_items_split_only_a_whole_list(text, items):
    assert pb.acceptance_items(text) == items
