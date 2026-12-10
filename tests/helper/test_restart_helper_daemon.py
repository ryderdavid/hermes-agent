"""Restart helper daemon: intake checks, admission rules, execution and result recording.

Every test drives the real ``RestartHelper`` against a temp HERMES_HOME with ``FakeServices``
(no launchd, gateway or dashboard is touched). hermes-agent-166.
"""

from __future__ import annotations

import json
import os
import threading
import time

import pytest

from restart_helper_daemon import RestartHelper, acquire_single_instance_lock, main
from restart_helper_protocol import HelperPaths, atomic_write_json, build_request, read_result, submit_request
from tests.helper.conftest import HEAD_SHA, FakeServices, load_client, make_config
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("posix")


def _audit(paths):
    if not paths.audit_log.exists():
        return []
    return [json.loads(line) for line in paths.audit_log.read_text().splitlines()]


def _write_raw(paths, name, payload, mode=0o600):
    paths.requests.mkdir(parents=True, exist_ok=True)
    path = paths.requests / name
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    os.chmod(path, mode)
    return path


# -- intake ---------------------------------------------------------------------------------


def test_group_writable_request_is_rejected_unread(make_helper, helper_paths, fake_services, fake_clock):
    helper = make_helper()
    request = build_request("gateway", created_at=fake_clock.now)
    _write_raw(helper_paths, f"{request['id']}.json", request, mode=0o664)

    helper.poll_once()

    result = read_result(helper_paths, request["id"])
    assert result["state"] == "rejected" and result["reason"] == "bad_permissions"
    assert fake_services.restarts == []
    assert os.listdir(helper_paths.requests) == []


def test_request_owned_by_another_uid_is_rejected(make_helper, helper_paths, fake_services, submit):
    helper = make_helper(uid=os.getuid() + 1)
    request = submit()

    helper.poll_once()

    assert read_result(helper_paths, request["id"])["reason"] == "bad_owner"
    assert fake_services.restarts == []


def test_symlinked_request_is_rejected_without_reading_target(make_helper, helper_paths, fake_services, tmp_path, fake_clock):
    helper = make_helper()
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(build_request("gateway", created_at=fake_clock.now, request_id="linkedid01")))
    helper_paths.requests.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, helper_paths.requests / "linkedid01.json")

    helper.poll_once()

    assert read_result(helper_paths, "linkedid01")["reason"] == "not_regular_file"
    assert outside.exists() and fake_services.restarts == []
    assert os.listdir(helper_paths.requests) == []


def test_directory_entry_is_quarantined(make_helper, helper_paths, fake_services):
    helper = make_helper()
    (helper_paths.requests / "dirdirdir1.json").mkdir()

    helper.poll_once()

    assert read_result(helper_paths, "dirdirdir1")["reason"] == "not_regular_file"
    assert os.listdir(helper_paths.requests) == [] and len(os.listdir(helper_paths.quarantine)) == 1


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ("{not json", "invalid_request"),
        ({"version": 1, "id": "badtarget1", "target": "sshd", "created_at": 1.0}, "invalid_request"),
        ({"version": 1, "id": "otherid999", "target": "gateway", "created_at": 1.0}, "invalid_request"),
        ("x" * 5000, "too_large"),
    ],
)
def test_malformed_requests_are_rejected(make_helper, helper_paths, fake_services, payload, reason):
    helper = make_helper()
    name = "badtarget1.json" if isinstance(payload, dict) and payload["id"] == "badtarget1" else "fileid0001.json"
    _write_raw(helper_paths, name, payload)

    helper.poll_once()

    assert read_result(helper_paths, name[:-5])["reason"] == reason
    assert fake_services.restarts == []


def test_temp_files_are_left_for_the_writer(make_helper, helper_paths, fake_services):
    helper = make_helper()
    _write_raw(helper_paths, ".abcdef0123.tmp", "{partial")

    assert helper.poll_once() == []
    assert os.listdir(helper_paths.requests) == [".abcdef0123.tmp"]
    assert _audit(helper_paths) == []


# -- admission ------------------------------------------------------------------------------


def test_duplicate_id_keeps_original_result(make_helper, helper_paths, fake_services, submit, fake_clock):
    helper = make_helper(min_interval_seconds=0)
    request = submit()
    helper.poll_once()
    original = read_result(helper_paths, request["id"])

    submit_request(helper_paths, dict(request, created_at=fake_clock.now))
    helper.poll_once()

    assert read_result(helper_paths, request["id"]) == original
    assert fake_services.restarts == ["gateway"]
    assert _audit(helper_paths)[-1]["reason"] == "duplicate"


@pytest.mark.parametrize(("offset", "reason"), [(-301.0, "stale"), (120.0, "clock_skew")])
def test_requests_outside_the_freshness_window_are_rejected(make_helper, helper_paths, fake_services, submit, fake_clock, offset, reason):
    helper = make_helper()
    request = submit(created_at=fake_clock.now + offset)

    helper.poll_once()

    assert read_result(helper_paths, request["id"])["reason"] == reason
    assert fake_services.restarts == []


def test_cooldown_rejects_back_to_back_requests(make_helper, helper_paths, fake_services, submit, fake_clock):
    helper = make_helper()
    first = submit()
    helper.poll_once()
    fake_clock.now += 5
    second = submit()
    helper.poll_once()

    assert read_result(helper_paths, first["id"])["state"] == "succeeded"
    rejected = read_result(helper_paths, second["id"])
    assert rejected["reason"] == "cooldown" and 0 < rejected["retry_after_seconds"] <= 30
    assert fake_services.restarts == ["gateway"]


def test_hourly_cap_survives_a_helper_restart(make_helper, helper_paths, fake_services, submit, fake_clock):
    helper = make_helper(min_interval_seconds=0, max_per_hour=2)
    for _ in range(2):
        submit()
        helper.poll_once()
        fake_clock.now += 60

    replacement = make_helper(min_interval_seconds=0, max_per_hour=2)
    blocked = submit()
    replacement.poll_once()

    assert read_result(helper_paths, blocked["id"])["reason"] == "rate_limited"
    assert fake_services.restarts == ["gateway", "gateway"]
    fake_clock.now += 3600
    allowed = submit()
    replacement.poll_once()
    assert read_result(helper_paths, allowed["id"])["state"] == "succeeded"


def test_rejected_requests_do_not_consume_the_rate_limit(make_helper, helper_paths, fake_services, submit, fake_clock):
    helper = make_helper(max_per_hour=1)
    for _ in range(5):
        submit(created_at=fake_clock.now - 1000)  # stale
    helper.poll_once()
    good = submit()
    helper.poll_once()

    assert read_result(helper_paths, good["id"])["state"] == "succeeded"


@pytest.mark.parametrize(
    ("checkout", "fields", "reason"),
    [
        ({"dirty": True}, {}, "dirty_tree"),
        ({"dirty": None}, {}, "checkout_unavailable"),
        ({"error": "git failed"}, {}, "checkout_unavailable"),
        ({}, {"expected_sha": "b" * 40}, "sha_mismatch"),
        ({}, {"expected_ref": "main"}, "ref_mismatch"),
    ],
)
def test_checkout_guard_refuses(make_helper, helper_paths, fake_services, submit, checkout, fields, reason):
    fake_services.checkout.update(checkout)
    helper = make_helper()
    request = submit(**fields)

    helper.poll_once()

    result = read_result(helper_paths, request["id"])
    assert result["state"] == "rejected" and result["reason"] == reason
    assert fake_services.restarts == []


@pytest.mark.parametrize("fields", [{"expected_sha": HEAD_SHA}, {"expected_ref": "release"}, {"expected_ref": "v1.0.0-you.1"}])
def test_matching_pins_are_accepted(make_helper, helper_paths, fake_services, submit, fields):
    helper = make_helper()
    request = submit(**fields)

    helper.poll_once()

    assert read_result(helper_paths, request["id"])["state"] == "succeeded"


def test_dirty_tree_allowed_when_configured(make_helper, helper_paths, fake_services, submit):
    fake_services.checkout["dirty"] = True
    helper = make_helper(require_clean_tree=False)
    request = submit()

    helper.poll_once()

    assert read_result(helper_paths, request["id"])["state"] == "succeeded"


# -- execution ------------------------------------------------------------------------------


def test_success_records_every_transition_and_pids(make_helper, helper_paths, fake_services, submit):
    helper = make_helper()
    request = submit(reason="deploy v1; rm -rf ~", requested_by="agent:test")

    helper.poll_once()

    result = read_result(helper_paths, request["id"])
    assert [h["state"] for h in result["history"]] == ["accepted", "running", "succeeded"]
    step = result["steps"][0]
    assert (step["target"], step["old_pid"], step["new_pid"], step["state"]) == ("gateway", 100, 101, "succeeded")
    assert result["request_reason"] == "deploy v1; rm -rf ~" and result["checkout"]["head"] == HEAD_SHA
    assert [e["state"] for e in _audit(helper_paths)] == ["accepted", "running", "succeeded"]
    assert all(e["id"] == request["id"] for e in _audit(helper_paths))
    assert os.listdir(helper_paths.requests) == []


def test_both_restarts_gateway_then_dashboard(make_helper, helper_paths, fake_services, submit):
    helper = make_helper()
    request = submit("both")

    helper.poll_once()

    assert fake_services.restarts == ["gateway", "dashboard"]
    assert [s["target"] for s in read_result(helper_paths, request["id"])["steps"]] == ["gateway", "dashboard"]


def test_gateway_failure_skips_dashboard(make_helper, helper_paths, fake_services, submit):
    fake_services.returncode["gateway"] = 1
    helper = make_helper()
    request = submit("both")

    helper.poll_once()

    result = read_result(helper_paths, request["id"])
    assert result["state"] == "failed"
    assert [s["state"] for s in result["steps"]] == ["failed", "skipped"]
    assert fake_services.restarts == ["gateway"]


def test_unhealthy_gateway_times_out(make_helper, helper_paths, fake_services, submit):
    fake_services.healthy["gateway"] = False
    helper = make_helper(gateway_timeout_seconds=10)
    request = submit()

    helper.poll_once()

    result = read_result(helper_paths, request["id"])
    assert result["state"] == "timed_out" and result["steps"][0]["health"]["ok"] is False


def test_same_pid_after_restart_is_not_success(make_helper, helper_paths, fake_services, submit):
    fake_services.replace_pid = False
    helper = make_helper(dashboard_timeout_seconds=5)
    request = submit("dashboard")

    helper.poll_once()

    assert read_result(helper_paths, request["id"])["state"] == "timed_out"


def test_command_timeout_is_timed_out(make_helper, helper_paths, fake_services, submit):
    fake_services.command_timed_out.add("gateway")
    helper = make_helper()
    request = submit()

    helper.poll_once()

    assert read_result(helper_paths, request["id"])["state"] == "timed_out"


def test_startup_finalizes_interrupted_requests(make_helper, helper_paths):
    helper_paths.results.mkdir(parents=True)
    atomic_write_json(helper_paths.result_path("inflight01"), {"id": "inflight01", "state": "running", "history": []})

    make_helper()

    result = read_result(helper_paths, "inflight01")
    assert result["state"] == "failed" and result["reason"] == "helper_interrupted"
    assert _audit(helper_paths)[-1]["reason"] == "helper_interrupted"


def test_single_instance_lock(helper_paths):
    helper_paths.root.mkdir(parents=True)
    first = acquire_single_instance_lock(helper_paths.lock_file)
    try:
        assert first is not None
        assert acquire_single_instance_lock(helper_paths.lock_file) is None
    finally:
        os.close(first)
    second = acquire_single_instance_lock(helper_paths.lock_file)
    assert second is not None
    os.close(second)


# -- end to end -----------------------------------------------------------------------------


def _write_config(paths, **overrides):
    paths.root.mkdir(parents=True, exist_ok=True)
    config = {"hermes_bin": "/usr/bin/true", "checkout": make_config().checkout, "git_bin": "/usr/bin/true",
              "launchctl_bin": "/usr/bin/true", "poll_interval_seconds": 0.01}
    config.update(overrides)
    atomic_write_json(paths.config_file, config)


def test_main_once_uses_config_and_injected_services(helper_home, helper_paths):
    _write_config(helper_paths)
    services = FakeServices()
    request = build_request("dashboard", created_at=time.time())
    submit_request(helper_paths, request)

    code = main(["--hermes-home", str(helper_home), "--once"], services_factory=lambda cfg, home: services)

    assert code == 0 and services.restarts == ["dashboard"]
    assert read_result(helper_paths, request["id"])["state"] == "succeeded"


def test_main_refuses_world_writable_config(helper_home, helper_paths):
    _write_config(helper_paths)
    os.chmod(helper_paths.config_file, 0o666)

    assert main(["--hermes-home", str(helper_home), "--once"], services_factory=lambda c, h: FakeServices()) == 78


def test_daemon_loop_serves_client_end_to_end(helper_home, monkeypatch):
    """The real loop in a thread, a request from the real client, a terminal result back."""
    import restart_helper_protocol
    from restart_helper_config import load_config

    request_id = "e2erequest01"
    monkeypatch.setattr(restart_helper_protocol, "new_request_id", lambda: request_id)
    paths = HelperPaths.for_home(helper_home)
    _write_config(paths)
    services = FakeServices()
    helper = RestartHelper(paths, load_config(paths.config_file), services)
    helper.prepare()
    loop = threading.Thread(target=helper.run, daemon=True)
    loop.start()
    try:
        client = load_client()
        assert client.main(["--hermes-home", str(helper_home), "--target", "both", "--reason", "e2e"]) == 0
        result = wait_until(
            lambda: (read_result(paths, request_id) or {}).get("state") in ("succeeded", "failed", "rejected", "timed_out")
            and read_result(paths, request_id),
            what="terminal result",
        )
    finally:
        helper.stop_requested = True
        loop.join(timeout=10)
    assert result["state"] == "succeeded"
    assert services.restarts == ["gateway", "dashboard"]
    assert [e["state"] for e in _audit(paths)] == ["accepted", "running", "succeeded"]
