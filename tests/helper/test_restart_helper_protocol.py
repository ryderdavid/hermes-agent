"""Request schema, atomic spool submission and the client CLI of the restart helper.

hermes-agent-166.
"""

from __future__ import annotations

import json
import os
import stat

import pytest

from restart_helper_protocol import (
    InvalidRequest,
    atomic_write_json,
    build_request,
    read_result,
    submit_request,
    validate_request,
)
from tests.helper.conftest import load_client

pytestmark = pytest.mark.platforms("posix")


def _valid(**overrides):
    request = {"version": 1, "id": "abcdef0123", "target": "gateway", "created_at": 1.0}
    request.update(overrides)
    return request


def test_minimal_and_full_requests_validate():
    assert validate_request(_valid())["target"] == "gateway"
    full = _valid(target="both", reason="deploy", requested_by="agent", expected_sha="0" * 40, expected_ref="release")
    assert validate_request(full, file_stem="abcdef0123") is full


@pytest.mark.parametrize(
    "overrides",
    [
        {"target": "sshd"},
        {"target": ["gateway"]},
        {"version": 2},
        {"version": True},
        {"id": "short"},
        {"id": "../../etc/passwd"},
        {"created_at": "now"},
        {"created_at": True},
        {"reason": "x" * 501},
        {"requested_by": 7},
        {"expected_sha": "abc123"},
        {"expected_sha": "A" * 40},
        {"expected_ref": "-delete"},
        {"expected_ref": "a b"},
        {"command": "rm -rf ~"},
        {"argv": ["sh"]},
    ],
)
def test_schema_rejects_bad_values_and_unknown_keys(overrides):
    with pytest.raises(InvalidRequest):
        validate_request(_valid(**overrides))


def test_schema_rejects_missing_keys_and_non_objects():
    request = _valid()
    del request["target"]
    with pytest.raises(InvalidRequest):
        validate_request(request)
    with pytest.raises(InvalidRequest):
        validate_request(["gateway"])


def test_id_must_match_file_stem():
    with pytest.raises(InvalidRequest):
        validate_request(_valid(), file_stem="zzzzzzzz99")


def test_submit_publishes_one_private_file_and_no_temp(helper_paths):
    request = build_request("dashboard", created_at=1.0, reason="r")
    path = submit_request(helper_paths, request)

    assert sorted(os.listdir(helper_paths.requests)) == [f"{request['id']}.json"]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(helper_paths.requests).st_mode) == 0o700
    assert json.loads(path.read_text()) == request


def test_submit_never_clobbers_an_existing_request(helper_paths):
    request = build_request("gateway", created_at=1.0, request_id="fixedid0001")
    submit_request(helper_paths, request)
    with pytest.raises(FileExistsError):
        submit_request(helper_paths, dict(request, target="both"))

    assert json.loads((helper_paths.requests / "fixedid0001.json").read_text())["target"] == "gateway"
    assert sorted(os.listdir(helper_paths.requests)) == ["fixedid0001.json"]


def test_atomic_write_replaces_whole_document(tmp_path):
    target = tmp_path / "out" / "result.json"
    target.parent.mkdir()
    atomic_write_json(target, {"state": "accepted"})
    atomic_write_json(target, {"state": "succeeded"})

    assert json.loads(target.read_text()) == {"state": "succeeded"}
    assert os.listdir(target.parent) == ["result.json"]
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600


def test_client_submits_and_reports_id(helper_home, helper_paths, capsys):
    client = load_client()
    code = client.main(["--hermes-home", str(helper_home), "--target", "both", "--reason", "deploy; echo hi"])

    printed = json.loads(capsys.readouterr().out)
    assert code == 0
    assert printed["state"] == "submitted"
    stored = json.loads((helper_paths.requests / f"{printed['id']}.json").read_text())
    assert stored["target"] == "both" and stored["reason"] == "deploy; echo hi"


def test_client_rejects_bad_pin_without_writing(helper_home, helper_paths):
    client = load_client()
    assert client.main(["--hermes-home", str(helper_home), "--target", "gateway", "--expected-sha", "nope"]) == 2
    assert not helper_paths.requests.exists() or not os.listdir(helper_paths.requests)


def test_client_status_reads_terminal_result(helper_home, helper_paths, capsys):
    client = load_client()
    helper_paths.results.mkdir(parents=True)
    atomic_write_json(helper_paths.result_path("abcdef0123"), {"id": "abcdef0123", "state": "rejected"})

    assert client.main(["--hermes-home", str(helper_home), "--status", "abcdef0123"]) == 1
    assert json.loads(capsys.readouterr().out)["state"] == "rejected"
    assert read_result(helper_paths, "abcdef0123")["state"] == "rejected"


def test_client_wait_returns_success_once_result_is_terminal(helper_home, helper_paths, monkeypatch, capsys):
    client = load_client()
    helper_paths.results.mkdir(parents=True)

    def fake_submit(paths, request):  # the daemon answers instantly
        atomic_write_json(paths.result_path(request["id"]), {"id": request["id"], "state": "succeeded"})

    monkeypatch.setattr(client, "submit_request", fake_submit)
    assert client.main(["--hermes-home", str(helper_home), "--target", "gateway", "--wait", "--timeout", "5"]) == 0
    assert '"succeeded"' in capsys.readouterr().out


def test_client_wait_times_out_with_exit_3(helper_home, capsys):
    client = load_client()
    assert client.main(["--hermes-home", str(helper_home), "--target", "gateway", "--wait", "--timeout", "0"]) == 3
    assert "check again with --status" in capsys.readouterr().out
