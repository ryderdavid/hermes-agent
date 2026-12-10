"""Which model answered an Antigravity ACP turn (agent/transports/antigravity_served.py): agy's conversation
store per turn, its folder per child environment, mid-session option switches and capacity lines in agy's
own log. The session tests run the fake ``agy acp`` in ``served`` mode; nothing spawns the real agy."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from agent.transports import antigravity_served as served
from agent.transports.antigravity_acp_options import Requested
from tests.agent._antigravity_fixtures import make_agy, new_session, settings_for

SESSION = "00000000-0000-4000-8000-000000000001"


def _pb_varint(n):
    out = bytearray()
    while True:
        byte, n = n & 0x7F, n >> 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _pb(number, value):
    if isinstance(value, int):
        return _pb_varint(number << 3) + _pb_varint(value)
    data = value.encode() if isinstance(value, str) else value
    return _pb_varint(number << 3 | 2) + _pb_varint(len(data)) + data


def _store(path, steps, gens):
    """``steps``: [(step_type, gen pointer or None)]; ``gens``: [(base, label)]."""
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer, metadata blob)")
        conn.execute("CREATE TABLE gen_metadata (idx integer PRIMARY KEY, data blob)")
        for i, (kind, pointer) in enumerate(steps):
            conn.execute("INSERT INTO steps VALUES (?, ?, ?)",
                         (i, kind, _pb(20, _pb(3, pointer)) if pointer is not None else b""))
        for i, (base, label) in enumerate(gens):
            conn.execute("INSERT INTO gen_metadata VALUES (?, ?)", (i, _pb(1, _pb(19, base) + _pb(21, label))))
    return path


def test_a_turn_counts_only_the_replies_its_own_steps_point_at(tmp_path):
    db = _store(tmp_path / f"{SESSION}.db",
                [(14, None), (15, None), (14, None), (132, 1), (15, 1), (15, 2)],
                [("gemini-4-neon", "Gemini 4 Neon (High)"), ("gemini-4-carbon", "Gemini 4 Carbon (Medium)"),
                 ("gemini-4-carbon", "Gemini 4 Carbon (Medium)"), ("gemini-4-hydrogen", "never pointed at")])
    first, mark = served.read_turn(db, -1)
    assert first.served == ["gemini-4-neon", "gemini-4-carbon"] and mark == 5
    second, mark2 = served.read_turn(db, 1)
    # Step 2 (the user's) inherits turn one's row 0, which never counts again; row 3 is never pointed at.
    assert second.served == ["gemini-4-carbon"] and second.label == "Gemini 4 Carbon (Medium)"
    third, _ = served.read_turn(db, 2)
    assert third.served == ["gemini-4-carbon"] and mark2 == 5
    assert served.read_turn(db, 5)[0].served == []


def test_an_unreadable_store_reports_nothing(tmp_path):
    bad = tmp_path / "x.db"
    bad.write_bytes(b"not sqlite")
    turn, mark = served.read_turn(bad, 3)
    assert turn.served == [] and mark == 3
    assert served.find_store("../../etc/passwd", [tmp_path]) is None
    assert served.step_mark(None) == -1


def test_the_store_folder_follows_the_child_environment(tmp_path):
    env = {"HOME": "/h", "GEMINI_HOME": "/g", "ANTIGRAVITY_CLI_CONFIG_DIR": "/c"}
    assert served.conversation_dirs(env) == [Path("/c/conversations"),
                                             Path("/g/antigravity-cli/conversations"),
                                             Path("/g/antigravity-acp/conversations"),
                                             Path("/h/.gemini/antigravity-cli/conversations"),
                                             Path("/h/.gemini/antigravity-acp/conversations")]
    second = tmp_path / "acp" / "conversations"
    second.mkdir(parents=True)
    (second / f"{SESSION}.db").write_bytes(b"")
    assert served.find_store(SESSION, [tmp_path / "cli" / "conversations", second]) == second / f"{SESSION}.db"


@pytest.mark.parametrize("served_models, label, model, effort, expected", [
    (["gemini-4-carbon"], "Gemini 4 Carbon (Medium)", "gemini-4-carbon", "medium", False),
    (["gemini-4-hydrogen"], "Gemini 4 Hydrogen (Medium)", "gemini-4-carbon", "medium", True),
    (["gemini-4-carbon"], "Gemini 4 Carbon (Low)", "gemini-4-carbon", "medium", True),
    (["gemini-4-carbon"], "Gemini 4 Carbon (Low)", "gemini-4-carbon", None, False),
    ([], None, "gemini-4-carbon", "medium", None),
    (["gemini-4-carbon"], None, None, None, None),
])
def test_mismatch_compares_base_model_and_thinking_level(served_models, label, model, effort, expected):
    assert served.mismatch(served_models, label, model, effort) is expected


def test_capacity_lines_come_from_the_new_part_of_the_log(tmp_path):
    log = tmp_path / "agy.log"
    log.write_text("E1205 09:00:00.000000 77 a.go:1] No capacity available for model old\n")
    _, offset = served.scan_log(log, 0)
    with open(log, "a") as fh:
        fh.write("I1205 10:00:00.000000 77 a.go:2] fine\n"
                 "E1205 10:00:01.000000 77 model_client.go:311] No capacity available for model gemini-4-neon\n"
                 "E1205 10:00:02.000000 77 model_client.go:311] No capacity available for model gemini-4-neon\n"
                 "E1205 10:00:03.000000 77 errorreport.go:282] unrelated failure\n")
    found, _ = served.scan_log(log, offset)
    assert found == ["No capacity available for model gemini-4-neon"]
    assert served.scan_log(tmp_path / "missing.log", 9) == ([], 9)


# --- the live session against the fake agy ----------------------------------------------------------

def _served_session(tmp_path):
    store = tmp_path / "store"
    session, _log = new_session(tmp_path, "served", store=store)
    session.start()
    session._store_dirs = [store]  # the child's HOME is the test runner's; the fake writes here instead
    session.select(Requested("gemini-4-carbon"), Requested("medium"))
    return session


def test_each_turn_records_requested_and_served_and_the_log_lives_with_the_session(tmp_path):
    session = _served_session(tmp_path)
    try:
        assert session.prompt("hello").status == "completed"
        first = session.last_turn
        assert first["cli"] == "agy acp" and first["requested"] == "gemini-4-carbon"
        assert first["served"] == ["gemini-4-carbon"] and first["served_label"] == "Gemini 4 Carbon (Medium)"
        assert first["source"] == "conversation_db" and first["mismatch"] is False and first["ok"] is True
        assert "warnings" not in first and first["run_id"].endswith(":1")
        session.prompt("again")
        assert session.last_turn["served"] == ["gemini-4-carbon"] and session.last_turn["run_id"].endswith(":2")
        log = session.log_path
        assert log is not None and session.client.pid
        log.write_text("x")
    finally:
        session.close()
    assert not log.exists()


def test_a_mid_session_fallback_and_capacity_errors_become_warnings(tmp_path):
    session = _served_session(tmp_path)
    try:
        session.prompt("hello")
        session.prompt("capacity then fallback")
        turn = session.last_turn
        assert turn["served"] == ["gemini-4-hydrogen"] and turn["mismatch"] is True
        warnings = turn["warnings"]
        assert warnings[0].startswith("agy records Gemini 4 Hydrogen (Medium) for this turn, not gemini-4-carbon")
        assert "Antigravity switched the model from gemini-4-carbon to gemini-4-hydrogen" in warnings  # GR5 wording
        assert any("No capacity available for model gemini-4-neon" in w for w in warnings)
        session.prompt("quiet")
        assert "Antigravity switched" not in " ".join(session.last_turn.get("warnings", []))
    finally:
        session.close()


def test_agys_echo_of_the_selection_is_not_a_switch(tmp_path):
    """Live agy 1.5.25: after a selection it reports the model's default level, then the chosen one."""
    session = _served_session(tmp_path)
    try:
        session.prompt("echo hello")
        assert "warnings" not in session.last_turn and session.last_turn["mismatch"] is False
    finally:
        session.close()


def test_a_sealed_launch_gets_no_log_file(tmp_path):
    from agent.transports.antigravity_acp_session import Launch
    session, log = new_session(tmp_path, launch=Launch(wrap=lambda argv: argv, child_env=lambda env: env))
    session.start()
    try:
        from tests.agent._antigravity_fixtures import spawn_event
        assert "--log-file" not in spawn_event(log)["argv"] and session.log_path is None
    finally:
        session.close()


def test_the_runtime_puts_the_turn_on_the_result_and_the_live_thread_row(tmp_path, monkeypatch):
    from agent.antigravity_worker import AntigravityWorker, close_all_workers, task_prompt
    from run_agent import AIAgent
    from tools.delegate_tool_activity import attach_worker_activity
    store = tmp_path / "store"
    monkeypatch.setattr(served, "conversation_dirs", lambda env: [store])
    shim, _log = make_agy(tmp_path, "served", store=store)
    agent = AIAgent(model=None, provider="antigravity-acp", api_mode="antigravity_acp", api_key="no-key-required",
                    base_url=None, quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[])
    ws = tmp_path / "ws"
    ws.mkdir()
    agent._antigravity_worker = AntigravityWorker(
        settings=replace(settings_for(shim)), executable=str(shim), agent_version="1.5.21", cwd=str(ws),
        model=Requested("gemini-4-carbon"), effort=Requested("medium"), first_prompt=task_prompt("say ok", None),
        owner_home=os.environ.get("HERMES_HOME"), subagent_id="sa-served", goal="say ok")
    activity = attach_worker_activity(agent)
    try:
        result = agent.run_conversation("say ok")
        assert result["completed"] is True
        (run,) = result["model_runs"]
        assert run["cli"] == "agy acp" and run["served"] == ["gemini-4-carbon"] and run["mismatch"] is False
        assert activity.model_runs() == [run] and activity.live_fields(running=False)["model_runs"] == [run]
    finally:
        close_all_workers("test_teardown")
