"""hermes-agent-dkt.63: a local exception escaping the tool round must not re-send the paid
provider request.

Before the fix, an exception escaping ``run_tool_round`` (for example the
``ModuleNotFoundError: snowballstemmer`` a wrong interpreter raises when the round imports
``agent.tool_call_batches``) fell through ``handle_outer_loop_error`` as a retryable "API"
error: the loop re-sent the same provider request up to ``_MAX_OUTER_LOOP_ERRORS`` times,
then ended ``failed`` + ``retryable`` so the kanban worker's in-place recovery re-entered the
model again. These tests pin the boundary:

* a local exception escaping the tool round -> exactly one provider call, the turn ends
  failed and NOT retryable, with the error in ``final_response``;
* provider 5xx / 429 on the API call, and a transport error escaping the round -> still
  retried as before;
* a tool that RETURNS an error result -> the result still goes back to the model.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest


def _tool_defs(*names):
    return [
        {"type": "function", "function": {
            "name": n, "description": f"{n} tool",
            "parameters": {"type": "object", "properties": {}},
        }}
        for n in names
    ]


@pytest.fixture()
def tool_agent():
    from run_agent import AIAgent

    with (
        patch("model_tools.get_tool_definitions", return_value=_tool_defs("web_search")),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
    agent.client = MagicMock()
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.tool_delay = 0
    agent.compression_enabled = False
    agent.save_trajectories = False
    return agent


def _tool_call_response():
    from tests.agent.test_run_agent import _mock_response, _mock_tool_call

    return _mock_response(
        content="", finish_reason="tool_calls",
        tool_calls=[_mock_tool_call(name="web_search", arguments='{"q": "x"}', call_id="c1")],
    )


def _text_response(text="done"):
    from tests.agent.test_run_agent import _mock_response

    return _mock_response(content=text, finish_reason="stop")


def _provider_error(status):
    err = Exception(f"Error code: {status} - provider error")
    err.status_code = status
    return err


def _run(agent):
    with (
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        return agent.run_conversation("search for x")


class TestLocalToolRoundErrorDoesNotResend:
    def test_import_error_in_tool_round_calls_provider_once(self, tool_agent):
        """The reported shape: the tool round's own import fails on a broken interpreter."""
        create = tool_agent.client.chat.completions.create
        create.side_effect = lambda *a, **k: _tool_call_response()
        boom = ModuleNotFoundError("No module named 'snowballstemmer'")

        with patch("agent.tool_call_batches.expand_local_tool_batches", side_effect=boom):
            result = _run(tool_agent)

        assert create.call_count == 1, "a local tool-round error must not re-send the request"
        assert result["api_calls"] == 1
        assert result["turn_exit_reason"].startswith("tool_round_error"), result["turn_exit_reason"]
        assert result["failed"] is True
        assert result["completed"] is False
        assert "snowballstemmer" in (result["final_response"] or "")
        assert "ModuleNotFoundError" in (result["final_response"] or "")
        assert result.get("failure_reason") == "loop_error"
        assert result.get("failure_retryable") is False

    def test_exception_from_tool_execution_machinery_calls_provider_once(self, tool_agent):
        """An exception escaping ``_execute_tool_calls`` itself (after the tool-call row was
        staged) ends the turn too, and every emitted tool_call still gets a result row."""
        create = tool_agent.client.chat.completions.create
        create.side_effect = lambda *a, **k: _tool_call_response()

        with patch.object(
            tool_agent, "_execute_tool_calls", side_effect=TypeError("bad dispatcher arguments"),
        ):
            result = _run(tool_agent)

        assert create.call_count == 1
        assert result["turn_exit_reason"].startswith("tool_round_error")
        assert result["failed"] is True
        assert "bad dispatcher arguments" in (result["final_response"] or "")
        tool_rows = [m for m in result["messages"] if m.get("role") == "tool"]
        assert [m["tool_call_id"] for m in tool_rows] == ["c1"]

    def test_kanban_in_place_recovery_does_not_reenter_the_model(self, tool_agent, monkeypatch):
        """The higher-layer retry (kanban worker in-place recovery) keys on failed+retryable;
        a tool-round error must not grant it, so nothing re-sends the request there either."""
        from agent import kanban_turn_recovery as ktr

        create = tool_agent.client.chat.completions.create
        create.side_effect = lambda *a, **k: _tool_call_response()
        with patch("agent.tool_call_batches.expand_local_tool_batches",
                   side_effect=ModuleNotFoundError("No module named 'snowballstemmer'")):
            result = _run(tool_agent)

        monkeypatch.setattr(ktr, "kanban_turn_recovery_enabled", lambda task_id=None: True)
        assert ktr.should_recover_turn(result, attempt=0, task_id="t_1") is False


class TestProviderErrorsStillRetry:
    @pytest.mark.parametrize("status", [500, 503, 429])
    def test_provider_status_error_is_retried(self, tool_agent, status):
        create = tool_agent.client.chat.completions.create
        create.side_effect = [_provider_error(status), _text_response("recovered")]

        result = _run(tool_agent)

        assert create.call_count == 2, f"HTTP {status} must still be retried"
        assert result["completed"] is True
        assert result["final_response"] == "recovered"

    def test_transport_error_escaping_tool_round_keeps_the_retry(self, tool_agent):
        """A connection reset escaping the round is a transport failure: today's retry stays."""
        create = tool_agent.client.chat.completions.create
        create.side_effect = [_tool_call_response(), _text_response("after reset")]
        calls = {"n": 0}

        def _flaky_execute(assistant_message, messages, *a, **k):
            calls["n"] += 1
            raise ConnectionResetError("connection reset by peer")

        with patch.object(tool_agent, "_execute_tool_calls", side_effect=_flaky_execute):
            result = _run(tool_agent)

        assert calls["n"] == 1
        assert create.call_count == 2
        assert not str(result["turn_exit_reason"]).startswith("tool_round_error")
        assert result["final_response"] == "after reset"


class TestToolErrorResultStillReachesModel:
    def test_tool_returning_error_goes_back_to_model(self, tool_agent):
        create = tool_agent.client.chat.completions.create
        create.side_effect = [_tool_call_response(), _text_response("the search failed")]
        error_result = json.dumps({"error": "search backend unavailable"})

        with patch("model_tools.handle_function_call", return_value=error_result):
            result = _run(tool_agent)

        assert create.call_count == 2
        second_messages = create.call_args_list[1].kwargs["messages"]
        tool_rows = [m for m in second_messages if m.get("role") == "tool"]
        assert tool_rows and "search backend unavailable" in tool_rows[-1]["content"]
        assert result["completed"] is True
        assert result["final_response"] == "the search failed"

    def test_tool_handler_raising_becomes_a_tool_result(self, tool_agent):
        """A tool handler that raises is still a tool RESULT (handled inside the executor),
        not an escaping tool-round error: the model gets it and the turn continues."""
        create = tool_agent.client.chat.completions.create
        create.side_effect = [_tool_call_response(), _text_response("handled")]

        with patch("model_tools.handle_function_call",
                   side_effect=ModuleNotFoundError("No module named 'some_tool_dep'")):
            result = _run(tool_agent)

        assert create.call_count == 2
        second_messages = create.call_args_list[1].kwargs["messages"]
        tool_rows = [m for m in second_messages if m.get("role") == "tool"]
        assert tool_rows and "some_tool_dep" in tool_rows[-1]["content"]
        assert result["completed"] is True


class TestOuterHandlerBoundary:
    """Direct checks on ``handle_outer_loop_error``'s tool-round classification."""

    @staticmethod
    def _handle(exc, *, in_tool_round):
        from types import SimpleNamespace

        from agent.turn_loop_errors import handle_outer_loop_error

        agent = SimpleNamespace(
            max_iterations=90, suppress_status_output=True, session_id="s",
            _safe_print=lambda *a, **k: None, _persist_session=lambda *a, **k: None,
        )
        return handle_outer_loop_error(
            agent, e=exc, _outer_error_count=0, api_call_count=1, messages=[],
            conversation_history=[], _turn_exit_reason="unknown", failed=False,
            final_response=None, in_tool_round=in_tool_round,
        )

    def test_local_error_in_tool_round_breaks(self):
        v = self._handle(ImportError("No module named 'x'"), in_tool_round=True)
        assert v.action == "break" and v.failed is True
        assert v._turn_exit_reason.startswith("tool_round_error")

    @pytest.mark.parametrize("exc", [
        InterruptedError("interrupted during compression"),
        ConnectionResetError("connection reset by peer"),
        TimeoutError("read timed out"),
        _provider_error(503),
        _provider_error(429),
    ])
    def test_interrupt_and_transport_errors_keep_falling_through(self, exc):
        assert self._handle(exc, in_tool_round=True).action == "fallthrough"

    def test_same_error_outside_tool_round_is_unchanged(self):
        assert self._handle(ImportError("No module named 'x'"), in_tool_round=False).action == "fallthrough"
