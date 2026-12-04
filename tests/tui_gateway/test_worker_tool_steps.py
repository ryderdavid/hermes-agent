"""hermes-agent-1ag.13: a worker's tool rows store their step like a main session's, and its interim
sentence names the step.

The child gets the stable-id tool hooks, the row metadata the executor stores is ``{"tool_step": ...}``,
and the history projection of such rows carries ``purpose``, ``purpose_done`` and ``step``.
"""

from types import SimpleNamespace

from agent import step_narration


def test_worker_rows_store_their_step_and_project_like_a_main_session():
    from agent.stream_delivery import StreamDeliveryMixin
    from tools.delegate_tool_activity import activity_of, attach_worker_activity
    from tui_gateway import server
    # A delegate child as ``_build_child_agent`` leaves it: no interim callback, no tool hooks, a subagent id.
    child = SimpleNamespace(interim_assistant_callback=None, _hold_stream=False, _subagent_id="sa-0-abc",
                            tool_start_callback=None, tool_complete_callback=None,
                            tool_result_metadata_callback=None)
    attach_worker_activity(child)
    activity = activity_of(child)
    assert activity is not None
    step_narration.begin_turn(child)
    # The worker's interim sentence (it has no interim callback) opens the step.
    StreamDeliveryMixin._deliver_interim(child, "Reading the chat bubble code first. Then the menu.",
                                         already_streamed=False, record=[])
    step_narration.begin_batch(child, 2)
    args = {"path": "/repo/lib/chat_bubble.dart"}
    child.tool_start_callback("c1", "read_file", args)
    assert activity.running_purpose() == "Reading chat_bubble.dart"
    [running] = activity.running_tools()
    step = {"id": "1", "text": "Reading the chat bubble code first.", "calls": 2}
    assert running == {"tool_id": "c1", "name": "read_file", "context": running["context"], "args": args,
                       "purpose": "Reading chat_bubble.dart", "step": step}
    metadata = child.tool_result_metadata_callback("c1", "read_file", args, "contents")
    assert metadata == {"tool_step": step}
    child.tool_complete_callback("c1", "read_file", args, "contents")
    assert activity.running_tools() == [] and activity.running_purpose() is None

    history = [
        {"role": "user", "content": "Add a copy menu"},
        {"role": "assistant", "content": "Reading the chat bubble code first.", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "read_file", "arguments": '{"path": "/repo/lib/chat_bubble.dart"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "contents", "display_metadata": metadata},
    ]
    [row] = [m for m in server._history_to_messages(history) if m.get("role") == "tool"]
    assert row["step"] == step
    assert row["purpose"] == "Reading chat_bubble.dart" and row["purpose_done"] == "Read chat_bubble.dart"


def test_a_real_child_gets_the_hooks(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from hermes_state import SessionDB
    from run_agent import AIAgent
    from tools import delegate_tool as dt
    import tools.delegate_tool_config as dtc
    from tools.delegate_tool_activity import activity_of
    cfg = {"max_spawn_depth": 2}
    monkeypatch.setattr(dt, "_load_config", lambda: cfg)
    monkeypatch.setattr(dtc, "_load_config", lambda: cfg)
    db = SessionDB(db_path=tmp_path / "state.db")
    parent = AIAgent(session_id="parent", session_db=db, api_key="k", base_url="https://openrouter.ai/api/v1",
                     provider="openrouter", api_mode="chat_completions", model="anthropic/claude-sonnet-4.6",
                     platform="cli", quiet_mode=True, skip_context_files=True, skip_memory=True,
                     save_trajectories=False, enabled_toolsets=["file"])
    child = None
    try:
        parent._ensure_db_session()
        child = dt._build_child_agent(task_index=0, goal="Add a copy menu", context=None, toolsets=["file"],
                                      model=None, max_iterations=4, task_count=1, parent_agent=parent)
        activity = activity_of(child)
        assert activity is not None and child._progress_identity_ref["_activity"] is activity
        step_narration.begin_turn(child)
        # The real interim path: a child has no interim callback, its sentence still names the step.
        child._emit_interim_assistant_message({"role": "assistant", "content": "Reading the bubble code."})
        step_narration.begin_batch(child, 1)
        child.tool_start_callback("c1", "read_file", {"path": "/repo/a.dart"})
        assert child.tool_result_metadata_callback("c1", "read_file", {}, "x") == {
            "tool_step": {"id": "1", "text": "Reading the bubble code.", "calls": 1}}
    finally:
        if child is not None:
            child.close()
        parent.close()
        db.close()


def test_existing_hooks_keep_running_and_merge():
    from tools.delegate_tool_activity import attach_worker_activity
    seen = []
    agent = SimpleNamespace(
        tool_start_callback=lambda *a: seen.append(("start", a[0])),
        tool_complete_callback=lambda *a: seen.append(("complete", a[0])),
        tool_result_metadata_callback=lambda *a: {"inline_diff": "d"})
    step_narration.begin_turn(agent)
    step_narration.begin_batch(agent, 1)
    activity = attach_worker_activity(agent)
    assert attach_worker_activity(agent) is activity  # once per child
    agent.tool_start_callback("c1", "web_search", {"query": "x"})
    assert agent.tool_result_metadata_callback("c1", "web_search", {}, "r") == {
        "inline_diff": "d", "tool_step": {"id": "1", "text": None, "calls": 1}}
    agent.tool_complete_callback("c1", "web_search", {}, "r")
    assert seen == [("start", "c1"), ("complete", "c1")]


def test_a_main_agent_without_interim_callback_does_not_take_a_step_sentence():
    from agent.stream_delivery import StreamDeliveryMixin
    agent = SimpleNamespace(interim_assistant_callback=None, _hold_stream=False)
    step_narration.begin_turn(agent)
    StreamDeliveryMixin._deliver_interim(agent, "Checking the logs.", already_streamed=False, record=[])
    assert step_narration.begin_batch(agent, 1)["text"] is None
    worker = SimpleNamespace(interim_assistant_callback=None, _hold_stream=False, _subagent_id="sa-0-x")
    step_narration.begin_turn(worker)
    StreamDeliveryMixin._deliver_interim(worker, "Checking the logs.", already_streamed=False, record=[])
    assert step_narration.begin_batch(worker, 1)["text"] == "Checking the logs."

