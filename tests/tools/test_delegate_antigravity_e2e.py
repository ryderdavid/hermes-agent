"""An Antigravity task through the real ``delegate_task`` → real child AIAgent → fake ``agy acp``: the
result entry carries runtime provenance, the roster row follows the worker's observed state and stays
listed while idle, a follow-up reaches the same ACP session, and Stop on an idle worker closes it."""

from __future__ import annotations

import json
import threading
from unittest.mock import MagicMock, patch

import pytest

from agent.antigravity_worker import close_all_workers, idle_worker
from tests.agent._antigravity_fixtures import make_agy, read_log


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    close_all_workers("test_teardown")


def _parent(tmp_path):
    parent = MagicMock()
    parent.base_url, parent.api_key, parent.provider = "https://api.anthropic.com", "parent-key", "anthropic"
    parent.api_mode, parent.model, parent.platform = "anthropic_messages", "claude-opus-5-5", "cli"
    parent.request_overrides, parent.reasoning_config = {}, {"enabled": True, "effort": "high"}
    parent.providers_allowed = parent.providers_ignored = parent.providers_order = parent.provider_sort = None
    parent._session_db, parent._delegate_depth, parent._active_children = None, 0, []
    parent._active_children_lock = threading.Lock()
    parent._print_fn = parent.tool_progress_callback = parent.thinking_callback = None
    parent.terminal_cwd = str(tmp_path / "ws")
    parent.session_id = "parent-session"
    parent.enabled_toolsets, parent.disabled_toolsets = [], []
    parent.valid_tool_names = set()
    return parent


def _run(tmp_path, tasks, mode="ok"):
    (tmp_path / "ws").mkdir(exist_ok=True)
    shim, log = make_agy(tmp_path, mode)
    cfg = {"external_workers": {"antigravity": {"command": str(shim), "startup_timeout_seconds": 5,
                                                "cancel_timeout_seconds": 2}}}
    rows = []

    def snapshot(*_a, **_k):
        from tools.delegate_tool_registry import list_active_subagents
        rows.extend(list_active_subagents())
    with patch("tools.delegate_tool._load_config", return_value=cfg):
        from tools.delegate_tool import delegate_task
        parent = _parent(tmp_path)
        parent.tool_progress_callback = snapshot
        result = json.loads(delegate_task(tasks=tasks, parent_agent=parent, background=False))
    return result, log, rows


def _simulate_restart():
    """Drop every piece of this process's in-memory Antigravity state, as a real Hermes restart does: the idle
    map, the ended reasons, the parked workers' roster rows and the live-worker cap. The ACP sessions are
    closed directly (no ``close_worker``, so no ended reason is recorded). A new process starts with none of
    this; leaving the cap or a roster row behind leaks into the next test in this process (a refused slot, or
    another test's ``subagent_id`` read back from ``list_active_subagents``)."""
    import agent.antigravity_worker as aw
    from tools.delegate_tool_registry import drop_idle_record
    with aw._idle_lock:
        idle = list(aw._idle.values())
        aw._idle.clear()
        aw._ended.clear()
    for entry in idle:
        entry.worker.session.close("simulated_restart")
        drop_idle_record(entry.worker.subagent_id, entry.worker.child)
    with aw._live_lock:
        aw._live.clear()


def test_antigravity_task_end_to_end(tmp_path):
    result, log, rows = _run(tmp_path, [{"goal": "Reply with exactly: ok", "worker_runtime": "antigravity",
                                         "worker_model": "Gemini 4 Neon", "reasoning_effort": "medium"}])
    entry = result["results"][0]
    assert entry["status"] == "completed" and entry["summary"] == "ok"
    runtime = entry["runtime"]
    assert runtime["agent"] == "antigravity" and runtime["agent_version"] == "1.5.21"
    assert runtime["model"] == {"requested": "Gemini 4 Neon", "value": "gemini-4-neon", "source": "explicit",
                                "confirmed": True}
    assert runtime["effort"]["state"] == "acknowledged" and runtime["effort"]["value"] == "medium"
    assert entry["model"] == "gemini-4-neon"
    states = [r.get("worker_state") for r in rows if r.get("worker_state")]
    assert "active" in states
    spawn = next(e for e in read_log(log) if e.get("event") == "spawn")
    assert spawn["cwd"].endswith("/ws")
    # Parked idle: still listed as completed + idle, steer refused, Stop closes the session.
    from tools.delegate_tool_registry import interrupt_subagent, list_active_subagents
    sid = next(r["subagent_id"] for r in rows if r.get("worker_state"))
    row = next(r for r in list_active_subagents() if r["subagent_id"] == sid)
    assert row["status"] == "completed" and row["worker_state"] == "idle"
    assert idle_worker(sid) is not None
    assert interrupt_subagent(sid) is True
    assert idle_worker(sid) is None and all(r["subagent_id"] != sid for r in list_active_subagents())
    assert "session/close" in [e["frame"].get("method") for e in read_log(log) if e.get("event") == "recv"]


def test_unknown_effort_refused_before_prompt(tmp_path):
    result, log, _ = _run(tmp_path, [{"goal": "Reply with exactly: ok", "worker_runtime": "antigravity",
                                      "reasoning_effort": "max"}])
    entry = result["results"][0]
    assert entry["status"] == "failed" and "thinking level 'max' is not advertised" in entry["error"]
    assert "session/prompt" not in [e["frame"].get("method") for e in read_log(log) if e.get("event") == "recv"]
    assert entry["runtime"]["acp_session_id"]


def _session_prompts(log):
    return [(e["frame"]["params"]["sessionId"], e["frame"]["params"]["prompt"][0]["text"]) for e in read_log(log)
            if e.get("event") == "recv" and e["frame"].get("method") == "session/prompt"]


def test_follow_up_reaches_the_same_acp_session(tmp_path):
    from tests.waiting import wait_until
    from tools.delegate_tool_continue import continue_subagent
    result, log, rows = _run(tmp_path, [{"goal": "Reply with exactly: ok", "worker_runtime": "antigravity"}])
    sid = next(r["subagent_id"] for r in rows if r.get("worker_state"))
    acp_session = result["results"][0]["runtime"]["acp_session_id"]
    shim = tmp_path / "agy"
    cfg = {"external_workers": {"antigravity": {"command": str(shim)}}}
    with patch("tools.delegate_tool._load_config", return_value=cfg):
        out = continue_subagent(_parent(tmp_path), sid, "Reply with exactly: ok again.", ui_session_id="",
                                owner_transport=None, owner_session_record=None)
        assert out["status"] == "dispatched" and out["subagent_id"] == sid
        assert wait_until(lambda: len(_session_prompts(log)) == 2, timeout=15)
    assert _session_prompts(log) == [(acp_session, "Reply with exactly: ok"),
                                     (acp_session, "Reply with exactly: ok again.")]
    assert sum(1 for e in read_log(log) if e.get("event") == "spawn") == 1
    assert wait_until(lambda: idle_worker(sid) is not None, timeout=15)
    # Stop, then a follow-up is refused: no new session, no replay.
    from tools.delegate_tool_registry import interrupt_subagent
    assert interrupt_subagent(sid)
    with patch("tools.delegate_tool._load_config", return_value=cfg):
        again = continue_subagent(_parent(tmp_path), sid, "more", ui_session_id="", owner_transport=None,
                                  owner_session_record=None)
    assert again["status"] == "rejected" and "worker session ended" in again["error"]
    assert sum(1 for e in read_log(log) if e.get("event") == "spawn") == 1


def test_follow_up_after_idle_expiry_rejected(tmp_path):
    from agent.antigravity_worker import expire_idle
    from tools.delegate_tool_continue import continue_subagent
    _, _log, rows = _run(tmp_path, [{"goal": "Reply with exactly: ok", "worker_runtime": "antigravity"}])
    sid = next(r["subagent_id"] for r in rows if r.get("worker_state"))
    assert sid in expire_idle(now=float("inf"))
    out = continue_subagent(_parent(tmp_path), sid, "more", ui_session_id="", owner_transport=None,
                            owner_session_record=None)
    assert out["status"] == "rejected" and "idle_expired" in out["error"]


def test_restart_rejects_follow_up_and_reaps_orphans(tmp_path):
    """Simulated restart: the in-memory idle map is gone (new process), the thread marker and an orphan
    record remain. The worker is not listed, a follow-up is refused, and the recorded process is reaped."""
    import subprocess
    import sys

    import agent.antigravity_worker as aw
    from agent.transports.antigravity_acp_session import write_orphan_record
    from tools.delegate_tool_continue import continue_subagent
    from tools.delegate_tool_registry import list_active_subagents
    _, _, rows = _run(tmp_path, [{"goal": "Reply with exactly: ok", "worker_runtime": "antigravity"}])
    sid = next(r["subagent_id"] for r in rows if r.get("worker_state"))
    argv = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]
    orphan = subprocess.Popen(argv)
    write_orphan_record(orphan.pid, argv, None)
    # "restart": drop this process's in-memory worker state
    _simulate_restart()
    aw._orphans_reaped = False
    assert all(r["subagent_id"] != sid for r in list_active_subagents())
    out = continue_subagent(_parent(tmp_path), sid, "more", ui_session_id="", owner_transport=None,
                            owner_session_record=None)
    assert out["status"] == "rejected" and "Hermes restarted" in out["error"]
    aw.reap_orphans_once()
    assert orphan.wait(timeout=5) is not None


def test_follow_up_after_restart_and_cache_removal_never_replays(tmp_path):
    """The thread's stored session row names its runtime: with the in-memory state and the cache marker
    both gone, a follow-up is still refused and native history replay is never reached."""
    import shutil

    import agent.antigravity_worker as aw
    from tools import delegate_tool_workers as dtw
    from tools.delegate_tool_continue import continue_subagent
    from tools.delegate_tool_sessions import EXTERNAL_RUNTIME_KEY
    children = []
    real_attach = dtw.attach_external_worker

    def attach(child, *a, **k):
        children.append(child)
        return real_attach(child, *a, **k)
    with patch.object(dtw, "attach_external_worker", attach):
        _, _, rows = _run(tmp_path, [{"goal": "Reply with exactly: ok", "worker_runtime": "antigravity"}])
    sid = next(r["subagent_id"] for r in rows if r.get("worker_state"))
    model_config = dict(children[0]._session_init_model_config)
    assert model_config[EXTERNAL_RUNTIME_KEY] == "antigravity"
    _simulate_restart()
    shutil.rmtree(aw._thread_marker(sid).parent, ignore_errors=True)  # ordinary cache removal
    assert aw.ended_reason(sid) is None
    parent = _parent(tmp_path)
    parent._session_db = MagicMock()
    parent._session_db.get_session.return_value = {"model_config": json.dumps(model_config)}
    with patch("gateway.session_ancillary._compression_lineage", return_value=["parent-session"]), \
         patch("tools.delegate_tool_sessions.stored_child_session", return_value="child-row"), \
         patch("tools.delegate_tool_continue._stored_thread") as replay:
        out = continue_subagent(parent, sid, "more", ui_session_id="", owner_transport=None,
                                owner_session_record=None)
    assert out["status"] == "rejected" and "Hermes restarted" in out["error"]
    replay.assert_not_called()


def test_restart_with_real_session_db_never_replays(tmp_path):
    """Real SQLite: the reserved child row gets the runtime marker from its first-turn merge; after the
    in-memory worker state, the cache marker and every DB handle are gone, a reopened DB still finds the
    child under its owning parent and the follow-up is refused without reaching native replay."""
    import shutil

    import agent.antigravity_worker as aw
    from hermes_state import SessionDB
    from hermes_state_registry import release_or_close
    from hermes_state_sessions import _parse_model_config
    from tools.delegate_tool_continue import continue_subagent
    from tools.delegate_tool_sessions import EXTERNAL_RUNTIME_KEY, SUBAGENT_ID_KEY, stored_child_session
    from gateway.session_ancillary import _compression_lineage
    db_path = tmp_path / "state.db"
    db = SessionDB(db_path=db_path)
    db.create_session(session_id="parent-session", source="cli")
    (tmp_path / "ws").mkdir(exist_ok=True)
    shim, _ = make_agy(tmp_path, "ok")
    cfg = {"external_workers": {"antigravity": {"command": str(shim), "startup_timeout_seconds": 5,
                                                "cancel_timeout_seconds": 2}}}
    rows = []

    def snapshot(*_a, **_k):
        from tools.delegate_tool_registry import list_active_subagents
        rows.extend(list_active_subagents())
    with patch("tools.delegate_tool._load_config", return_value=cfg):
        from tools.delegate_tool import delegate_task
        parent = _parent(tmp_path)
        parent._session_db, parent.tool_progress_callback = db, snapshot
        result = json.loads(delegate_task(tasks=[{"goal": "Reply with exactly: ok",
                                                  "worker_runtime": "antigravity"}],
                                          parent_agent=parent, background=False))
    assert result["results"][0]["status"] == "completed"
    sid = next(r["subagent_id"] for r in rows if r.get("worker_state"))
    # "restart": drop in-memory workers, the disposable cache marker and every DB handle.
    _simulate_restart()
    shutil.rmtree(aw._thread_marker(sid).parent, ignore_errors=True)
    assert aw.ended_reason(sid) is None
    release_or_close(db)
    reopened = SessionDB(db_path=db_path)
    try:
        child_sid = stored_child_session(reopened, sid, _compression_lineage(reopened, "parent-session"))
        assert child_sid
        row = reopened.get_session(child_sid)
        stored = _parse_model_config(row["model_config"])
        assert row["parent_session_id"] == "parent-session"
        assert stored[EXTERNAL_RUNTIME_KEY] == "antigravity" and stored[SUBAGENT_ID_KEY] == sid
        assert stored["_delegate_from"] == "parent-session"
        assert stored_child_session(reopened, sid, ["other-parent"]) is None
        fresh = _parent(tmp_path)
        fresh._session_db = reopened
        with patch("tools.delegate_tool_continue._stored_thread") as replay:
            out = continue_subagent(fresh, sid, "more", ui_session_id="", owner_transport=None,
                                    owner_session_record=None)
        assert out["status"] == "rejected" and "Hermes restarted" in out["error"]
        replay.assert_not_called()
    finally:
        reopened.close()
