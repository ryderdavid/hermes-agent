"""Audit log for dashboard-auth events.

Profile-aware location: ``$HERMES_HOME/logs/dashboard-auth.log``.
Format: one JSON object per line. Token-like kwargs are dropped before
serialisation so we never leak refresh tokens or JWTs to disk.
"""
from __future__ import annotations

import json
from pathlib import Path
import pytest

from hermes_cli.dashboard_auth.audit import audit_log, AuditEvent


@pytest.fixture
def profile_home(tmp_path, monkeypatch):
    """Redirect $HERMES_HOME and ~ to a tmp dir for the duration of the test."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    # Some code paths fall back to Path.home() — patch that too.
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    import hermes_cli.dashboard_auth.audit as audit_module
    audit_module._reset_for_tests()
    yield home
    audit_module._reset_for_tests()


@pytest.mark.parametrize("non_native", [False, True])
def test_audit_bounds_string_values(profile_home: Path, non_native: bool) -> None:
    oversized = 'value"\n' * 1000
    audit_log(
        AuditEvent.LOGIN_FAILURE, provider=oversized,
        details={"values": [oversized]}, extra=Path(oversized) if non_native else oversized,
        reason="invalid_credentials", attempts=3, allowed=False,
        access_token=oversized,
    )
    lines = (profile_home / "logs" / "dashboard-auth.log").read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    for value in (entry["provider"], entry["details"]["values"][0], entry["extra"]):
        assert len(value) <= 256
        assert value.endswith("...[truncated]")
    assert oversized.startswith(entry["provider"].removesuffix("...[truncated]"))
    assert entry["reason"] == "invalid_credentials"
    assert entry["attempts"] == 3
    assert entry["allowed"] is False
    assert "access_token" not in entry


def test_audit_writes_jsonlines(profile_home):
    audit_log(AuditEvent.LOGIN_START, provider="nous", ip="1.2.3.4")
    audit_log(
        AuditEvent.LOGIN_SUCCESS,
        provider="nous", user_id="u1",
        email="a@b.com", ip="1.2.3.4",
    )

    path = profile_home / "logs" / "dashboard-auth.log"
    assert path.exists(), f"audit log not created at {path}"
    lines = path.read_text().strip().splitlines()
    assert len(lines) == 2

    second = json.loads(lines[1])
    assert second["event"] == "login_success"
    assert second["provider"] == "nous"
    assert second["user_id"] == "u1"
    assert second["email"] == "a@b.com"
    assert "ts" in second  # ISO-8601 timestamp


def test_audit_rotates_when_over_max_bytes(profile_home, monkeypatch):
    """Rotation is bounded: at most ``_BACKUP_COUNT`` ``.N`` files, current log under the cap."""
    import hermes_cli.dashboard_auth.audit as audit_module

    monkeypatch.setattr(audit_module, "_MAX_BYTES", 2000)
    monkeypatch.setattr(audit_module, "_BACKUP_COUNT", 3)

    for i in range(500):
        audit_log(AuditEvent.LOGIN_START, provider="x" * 50, i=i)

    logs = profile_home / "logs"
    assert (logs / "dashboard-auth.log").exists()
    for i in (1, 2, 3):
        assert (logs / f"dashboard-auth.log.{i}").exists()
    assert not (logs / "dashboard-auth.log.4").exists()
    assert (logs / "dashboard-auth.log").stat().st_size < 2000


def test_audit_rotates_on_crossing_write(profile_home, monkeypatch):
    """A write that pushes the file to/past the cap must rotate BEFORE appending (the pending
    line's bytes count toward the threshold), not stay over the cap until the next event."""
    import hermes_cli.dashboard_auth.audit as audit_module

    monkeypatch.setattr(audit_module, "_MAX_BYTES", 200)
    monkeypatch.setattr(audit_module, "_BACKUP_COUNT", 3)

    logs = profile_home / "logs"
    logs.mkdir()
    prior = logs / "dashboard-auth.log"
    prior.write_bytes(b"x" * 190)

    audit_log(AuditEvent.LOGIN_START, provider="nous")

    assert (logs / "dashboard-auth.log.1").read_bytes() == b"x" * 190
    assert prior.stat().st_size < 200


def test_audit_redacts_token_like_fields(profile_home):
    audit_log(
        AuditEvent.LOGIN_SUCCESS,
        provider="nous", access_token="should-not-appear",
        refresh_token="also-not", code="not-this", state="nope",
    )
    raw = (profile_home / "logs" / "dashboard-auth.log").read_text()
    for forbidden in ("should-not-appear", "also-not", "not-this", "nope"):
        assert forbidden not in raw, f"token-like value leaked into audit log: {forbidden}"


# --- hermes-agent-m82.13: one open handle, coalesced bursts -------------------------------------

def _lines(profile_home):
    return [json.loads(line) for line in
            (profile_home / "logs" / "dashboard-auth.log").read_text().splitlines()]


def test_audit_keeps_one_handle_open_across_writes(profile_home, monkeypatch):
    import builtins
    import hermes_cli.dashboard_auth.audit as audit_module

    opens = []
    real_open = builtins.open
    monkeypatch.setattr(audit_module, "open",
                        lambda *a, **k: opens.append(a[0]) or real_open(*a, **k), raising=False)
    for i in range(50):
        audit_log(AuditEvent.LOGIN_START, provider="nous", i=i)
    assert len(opens) == 1
    assert len(_lines(profile_home)) == 50  # unbuffered: readable straight away


def test_audit_reopens_when_the_file_is_removed_or_rotated_away(profile_home):
    log = profile_home / "logs" / "dashboard-auth.log"
    audit_log(AuditEvent.LOGIN_START, i=1)
    log.unlink()
    audit_log(AuditEvent.LOGIN_START, i=2)
    assert [e["i"] for e in _lines(profile_home)] == [2]
    log.rename(log.with_name("dashboard-auth.log.old"))  # an outside logrotate
    audit_log(AuditEvent.LOGIN_START, i=3)
    assert [e["i"] for e in _lines(profile_home)] == [3]
    assert json.loads(log.with_name("dashboard-auth.log.old").read_text())["i"] == 2


def test_audit_follows_a_profile_change(profile_home, tmp_path, monkeypatch):
    import hermes_cli.dashboard_auth.audit as audit_module

    audit_log(AuditEvent.LOGIN_START, i=1)
    for _ in range(3):
        audit_log(AuditEvent.WS_TICKET_MINTED, ip="100.70.101.118")
    other = tmp_path / "other"
    monkeypatch.setenv("HERMES_HOME", str(other))
    audit_log(AuditEvent.LOGIN_START, i=2)
    audit_module.flush()
    assert [e.get("i", e.get("count")) for e in _lines(profile_home)] == [1, None, 2]
    assert [e["i"] for e in _lines(other)] == [2]


def test_audit_concurrent_writes_stay_whole_lines(profile_home):
    import threading

    def worker(n):
        for i in range(100):
            audit_log(AuditEvent.LOGIN_START, worker=n, i=i)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    entries = _lines(profile_home)
    assert len(entries) == 800
    assert len({(e["worker"], e["i"]) for e in entries}) == 800


def test_audit_coalesces_repeated_ticket_mints_per_peer(profile_home):
    import hermes_cli.dashboard_auth.audit as audit_module

    for _ in range(300):
        audit_log(AuditEvent.WS_TICKET_MINTED, provider="stub", user_id="u1", ip="100.70.101.118")
    audit_log(AuditEvent.WS_TICKET_MINTED, provider="stub", user_id="u1", ip="100.110.97.10")
    audit_log(AuditEvent.LOGIN_SUCCESS, provider="stub", user_id="u1", ip="100.70.101.118")
    entries = _lines(profile_home)
    assert [e["event"] for e in entries] == ["ws_ticket_minted", "ws_ticket_minted", "login_success"]
    assert "count" not in entries[0]  # a lone mint reads exactly as before
    audit_module.flush()
    tail = _lines(profile_home)[3:]
    assert len(tail) == 1
    assert tail[0]["event"] == "ws_ticket_minted" and tail[0]["ip"] == "100.70.101.118"
    assert tail[0]["count"] == 299
    assert tail[0]["coalesced_since"] <= tail[0]["ts"]


def test_audit_writes_the_count_when_the_window_ends(profile_home, monkeypatch):
    import hermes_cli.dashboard_auth.audit as audit_module

    now = [500.0]
    monkeypatch.setattr(audit_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(audit_module, "_schedule_flush_locked", lambda: None)
    for _ in range(10):
        audit_log(AuditEvent.WS_TICKET_MINTED, ip="100.70.101.118")
    now[0] += 1.0
    audit_log(AuditEvent.WS_TICKET_MINTED, ip="100.70.101.118")  # closes the window, opens the next
    entries = _lines(profile_home)
    assert [e.get("count") for e in entries] == [None, 9, None]


def test_audit_timer_writes_the_trailing_count(profile_home):
    import time as _time
    import hermes_cli.dashboard_auth.audit as audit_module

    for _ in range(5):
        audit_log(AuditEvent.WS_TICKET_MINTED, ip="100.70.101.118")
    deadline = _time.monotonic() + 5
    while len(_lines(profile_home)) < 2 and _time.monotonic() < deadline:
        _time.sleep(0.05)
    assert [e.get("count") for e in _lines(profile_home)] == [None, 4]
    assert not audit_module._pending


def test_audit_unique_events_are_never_coalesced(profile_home):
    for _ in range(3):
        audit_log(AuditEvent.LOGIN_FAILURE, provider="nous", ip="1.2.3.4", reason="invalid_credentials")
    assert len(_lines(profile_home)) == 3

