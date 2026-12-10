"""Antigravity worker session lifecycle against the fake ``agy acp``: handshake failures before any
prompt, the scrubbed child environment, cancel/teardown with no surviving pids, and crash-orphan
records."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from agent.transports.antigravity_acp import AntigravityWorkerError
from agent.transports.antigravity_acp_options import Requested
from tests.agent._antigravity_fixtures import new_session, read_log, sent_methods, spawn_event

psutil = pytest.importorskip("psutil")
NONE = Requested(None)


def test_ok_handshake_is_a_plain_acp_client(tmp_path):
    session, log = new_session(tmp_path)
    session.start()
    try:
        frames = [e["frame"] for e in read_log(log) if e.get("event") == "recv"]
        init, new = frames[0], frames[1]
        assert init["method"] == "initialize"
        assert init["params"]["protocolVersion"] == 1 and init["params"]["clientCapabilities"] == {}
        assert new["params"] == {"cwd": str(tmp_path / "ws"), "mcpServers": []}
        assert session.state == "idle" and session.protocol_version == 1
        assert session.session_id and session.agent_version == "1.5.21"
        argv = spawn_event(log)["argv"]
        # agy's own log, per session (capacity and retry lines it keeps off the JSON-RPC stream).
        assert argv[:3] == ["acp", "--sandbox", "--log-file"] and argv[3] == str(session.log_path) and len(argv) == 4
    finally:
        session.close()
    assert session.state == "terminal"


@pytest.mark.parametrize("mode,stage,needle", [
    ("bad_protocol", "handshake", "protocol version 99"),
    ("hang_startup", "handshake", "no reply to initialize within the 1s startup timeout"),
    ("auth_required", "auth", "agy acp --login"),
])
def test_startup_failures_send_no_prompt(tmp_path, mode, stage, needle):
    # Only the hang case waits out the timeout; the others answer, so a loaded runner never turns them into a timeout.
    session, log = new_session(tmp_path, mode, settings={"startup_timeout_seconds": 1 if mode == "hang_startup" else 10})
    with pytest.raises(AntigravityWorkerError) as exc:
        session.start()
    assert exc.value.stage == stage and needle in str(exc.value)
    assert "session/prompt" not in sent_methods(log)
    assert session.state == "terminal" and not session.client.is_alive()


def test_child_env_is_scrubbed(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / ".env").write_text("SECONDARY_PROFILE_SECRET=from-dotenv\n", encoding="utf-8")
    for key, value in {"GEMINI_API_KEY": "g-key", "GOOGLE_API_KEY": "gg-key", "GOOGLE_GENAI_USE_VERTEXAI": "1",
                       "GOOGLE_APPLICATION_CREDENTIALS": "/x.json", "TELEGRAM_BOT_TOKEN": "123:abc",
                       "GITHUB_TOKEN": "ghp_x", "OPENAI_API_KEY": "sk-x"}.items():
        monkeypatch.setenv(key, value)
    session, log = new_session(tmp_path)
    session.start()
    session.close()
    spawned = spawn_event(log)
    env = spawned["env"]
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_APPLICATION_CREDENTIALS",
                "TELEGRAM_BOT_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "SECONDARY_PROFILE_SECRET"):
        assert key not in env, key
    assert env.get("HOME") and env.get("PATH")
    assert env.get("HERMES_DELEGATED_CHILD_CONTEXT")  # the fenced board root (scrub_kanban_env)
    assert spawned["cwd"] == os.path.realpath(tmp_path / "ws")


def _live_pids(session, log):
    pids = [session.client.pid] + [e["pid"] for e in read_log(log) if e.get("event") == "grandchild"]
    return [p for p in pids if psutil.pid_exists(p) and psutil.Process(p).status() != psutil.STATUS_ZOMBIE]


def test_slow_cancel_ends_interrupted_cleanly(tmp_path):
    session, log = new_session(tmp_path, "slow_cancel")
    session.start()
    calls = {"n": 0}

    def interrupted():
        calls["n"] += 1
        return calls["n"] > 5
    outcome = session.prompt("count", interrupted=interrupted)
    assert outcome.status == "interrupted" and outcome.stop_reason == "cancelled"
    assert not outcome.forced_termination and "session/cancel" in sent_methods(log)
    assert session.state == "terminal" and _live_pids(session, log) == []


def test_ignore_cancel_forces_termination(tmp_path):
    session, log = new_session(tmp_path, "ignore_cancel", settings={"cancel_timeout_seconds": 1})
    session.start()
    outcome = session.prompt("count", interrupted=lambda: True)
    assert outcome.status == "interrupted" and outcome.forced_termination
    assert "terminated" in outcome.error and session.provenance()["forced_termination"] is True
    assert _live_pids(session, log) == []


@pytest.mark.live_system_guard_bypass  # the grandchild is reparented out of the test subtree by design
def test_grandchild_reaped_on_close(tmp_path):
    session, log = new_session(tmp_path, "spawn_grandchild")
    session.start()
    grandchild = next(e["pid"] for e in read_log(log) if e.get("event") == "grandchild")
    assert psutil.pid_exists(grandchild)
    session.close("shutdown")
    psutil.wait_procs([psutil.Process(grandchild)], timeout=3) if psutil.pid_exists(grandchild) else None
    assert _live_pids(session, log) == []


def test_orphan_record_lifecycle(tmp_path):
    from agent.transports.antigravity_acp_session import _orphan_dir
    session, _ = new_session(tmp_path)
    session.start()
    records = list(_orphan_dir().glob("antigravity-*.json"))
    assert len(records) == 1 and json.loads(records[0].read_text())["pid"] == session.client.pid
    assert oct(_orphan_dir().stat().st_mode & 0o777) == "0o700"
    session.close()
    assert list(_orphan_dir().glob("antigravity-*.json")) == []


def test_reaper_matches_identity(tmp_path):
    from agent.transports.antigravity_acp_session import _orphan_dir, reap_orphan_records, write_orphan_record
    argv = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]
    live = subprocess.Popen(argv)
    recycled = subprocess.Popen(argv)
    try:
        write_orphan_record(live.pid, argv, None)
        path = write_orphan_record(recycled.pid, argv, None)
        record = json.loads(path.read_text())
        record["create_time"] -= 1000  # same pid, another process start: a recycled pid
        path.write_text(json.dumps(record))
        assert reap_orphan_records() == [live.pid]
        assert live.wait(timeout=5) is not None
        assert recycled.poll() is None  # left alone
        assert list(_orphan_dir().glob("antigravity-*.json")) == []
    finally:
        for proc in (live, recycled):
            proc.kill()
            proc.wait(timeout=5)


# -- model / effort selection ----------------------------------------------------------------------

def _started(tmp_path, mode="ok"):
    session, log = new_session(tmp_path, mode)
    session.start()
    return session, log


def test_defaults_send_no_set_call(tmp_path):
    session, log = _started(tmp_path)
    session.select(NONE, NONE)
    assert "session/set_config_option" not in sent_methods(log)
    assert session.model == {"requested": None, "value": "gemini-4-neon", "source": "antigravity_default",
                             "confirmed": False}
    assert session.effort == {"requested": None, "value": "high", "source": "antigravity_default",
                              "state": "antigravity_default"}
    session.close()


def test_explicit_values_set_and_confirm(tmp_path):
    session, log = _started(tmp_path)
    session.select(Requested("gemini-4-neon"), Requested("Medium"))
    assert session.model == {"requested": "gemini-4-neon", "value": "gemini-4-neon", "source": "explicit",
                             "confirmed": True}
    assert session.effort == {"requested": "Medium", "value": "medium", "source": "explicit",
                              "state": "acknowledged"}
    sets = [e["frame"]["params"] for e in read_log(log) if e.get("frame", {}).get("method") == "session/set_config_option"]
    assert [(p["configId"], p["value"]) for p in sets] == [("model", "gemini-4-neon"), ("thought_level", "medium")]
    session.close()


@pytest.mark.parametrize("requested", ["gemini-4-neon-low", "Gemini 4 Neon (Low)"])
def test_combined_model_uses_separate_advertised_options(tmp_path, requested):
    session, log = _started(tmp_path)
    try:
        session.select(Requested(requested), Requested("high", "route_default"))
        assert session.model is not None and session.effort is not None
        assert session.model["requested"] == requested
        assert session.model["value"] == "gemini-4-neon"
        assert session.effort["value"] == "low"
        sets = [e["frame"]["params"] for e in read_log(log)
                if e.get("frame", {}).get("method") == "session/set_config_option"]
        assert [(p["configId"], p["value"]) for p in sets] == [("model", "gemini-4-neon"), ("thought_level", "low")]
    finally:
        session.close()


@pytest.mark.parametrize("requested,effort,needle", [
    ("gemini-4-neon-low", Requested("high"), "Conflicting"),
    ("gemini-4-neon-nonsense", NONE, "is not advertised"),
])
def test_invalid_combined_model_fails_before_selection(tmp_path, requested, effort, needle):
    session, log = _started(tmp_path)
    with pytest.raises(AntigravityWorkerError, match=needle):
        session.select(Requested(requested), effort)
    assert "session/set_config_option" not in sent_methods(log)
    assert "session/prompt" not in sent_methods(log)


def test_route_default_source(tmp_path):
    session, _ = _started(tmp_path)
    session.select(Requested("Claude Opus 5.5", "route_default"), NONE)
    assert session.model["source"] == "route_default" and session.model["value"] == "claude-opus-5-5"
    session.close()


@pytest.mark.parametrize("mode,needle", [
    ("reject_set_option", "rejected thinking level 'low'"),
    ("echo_mismatch", "requested 'low', server reports 'high'"),
])
def test_unacknowledged_effort_fails_before_prompt(tmp_path, mode, needle):
    session, log = _started(tmp_path, mode)
    with pytest.raises(AntigravityWorkerError) as exc:
        session.select(NONE, Requested("low"))
    assert exc.value.stage == "effort_selection" and needle in str(exc.value)
    assert "session/prompt" not in sent_methods(log) and session.state == "terminal"


def test_no_effort_option(tmp_path):
    session, log = _started(tmp_path, "no_effort_option")
    with pytest.raises(AntigravityWorkerError, match="advertises no thinking level option"):
        session.select(NONE, Requested("medium"))
    assert "session/prompt" not in sent_methods(log)
    (tmp_path / "b").mkdir()
    session2, _ = _started(tmp_path / "b", "no_effort_option")
    session2.select(NONE, NONE)
    assert session2.effort["state"] == "unavailable"
    session2.close()


def test_reselect_after_first_prompt_refused(tmp_path):
    session, log = _started(tmp_path)
    session.select(NONE, NONE)
    assert session.prompt("hi").status == "completed"
    before = sent_methods(log).count("session/set_config_option")
    with pytest.raises(AntigravityWorkerError, match="fixed for the life"):
        session.select(Requested("gemini-4-carbon"), NONE)
    assert sent_methods(log).count("session/set_config_option") == before
    session.close()
