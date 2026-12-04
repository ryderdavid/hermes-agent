"""hermes-agent-dkt.66: a local exception finishing a text reply must not re-send the paid
provider request.

dkt.63 ended the turn after one provider call when a local exception escaped the tool round.
The text-reply path (``finish_text_response``, e.g. a ``_build_assistant_message`` crash) still
fell through ``handle_outer_loop_error`` as a retryable "API" error and re-sent the same request
up to ``_MAX_OUTER_LOOP_ERRORS`` (8) times. These tests pin the same boundary there:

* a local exception finishing the text reply -> exactly one provider call, the turn ends failed
  and NOT retryable, with the error in ``final_response``;
* provider 5xx / 429 on the API call, and a transport error escaping the text reply -> still
  retried as before;
* the tool-round boundary and the #66267 local-processing exit are unchanged.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture()
def text_agent():
    from run_agent import AIAgent

    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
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


def _text_response(text="ok"):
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
        return agent.run_conversation("hello")


class TestLocalTextReplyErrorDoesNotResend:
    @pytest.mark.parametrize("boom", [
        TypeError("assistant row builder got a list"),
        KeyError("finish_reason"),
        ModuleNotFoundError("No module named 'snowballstemmer'"),
    ])
    def test_local_error_building_the_reply_calls_provider_once(self, text_agent, boom):
        create = text_agent.client.chat.completions.create
        create.side_effect = lambda *a, **k: _text_response()

        with patch.object(text_agent, "_build_assistant_message", side_effect=boom):
            result = _run(text_agent)

        assert create.call_count == 1, "a local text-reply error must not re-send the request"
        assert result["api_calls"] == 1
        assert result["turn_exit_reason"].startswith("text_reply_error"), result["turn_exit_reason"]
        assert result["failed"] is True
        assert result["completed"] is False
        assert type(boom).__name__ in (result["final_response"] or "")
        assert "without asking the model again" in (result["final_response"] or "")
        assert result.get("failure_reason") == "loop_error"
        assert result.get("failure_retryable") is False

    def test_kanban_in_place_recovery_does_not_reenter_the_model(self, text_agent, monkeypatch):
        """Kanban worker in-place recovery keys on failed+retryable; this error grants neither."""
        from agent import kanban_turn_recovery as ktr

        create = text_agent.client.chat.completions.create
        create.side_effect = lambda *a, **k: _text_response()
        with patch.object(text_agent, "_build_assistant_message", side_effect=TypeError("bad row")):
            result = _run(text_agent)

        monkeypatch.setattr(ktr, "kanban_turn_recovery_enabled", lambda task_id=None: True)
        assert ktr.should_recover_turn(result, attempt=0, task_id="t_1") is False


class TestProviderAndTransportErrorsStillRetry:
    @pytest.mark.parametrize("status", [500, 503, 429])
    def test_provider_status_error_is_retried(self, text_agent, status):
        create = text_agent.client.chat.completions.create
        create.side_effect = [_provider_error(status), _text_response("recovered")]

        result = _run(text_agent)

        assert create.call_count == 2, f"HTTP {status} must still be retried"
        assert result["completed"] is True
        assert result["final_response"] == "recovered"

    @pytest.mark.parametrize("boom", [
        ConnectionResetError("connection reset by peer"),
        TimeoutError("read timed out"),
        _provider_error(503),
    ])
    def test_transport_or_provider_error_escaping_the_reply_keeps_the_retry(self, text_agent, boom):
        create = text_agent.client.chat.completions.create
        create.side_effect = [_text_response("first"), _text_response("after reset")]
        real = text_agent._build_assistant_message
        calls = {"n": 0}

        def _flaky(*a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise boom
            return real(*a, **k)

        with patch.object(text_agent, "_build_assistant_message", side_effect=_flaky):
            result = _run(text_agent)

        assert create.call_count == 2
        assert not str(result["turn_exit_reason"]).startswith("text_reply_error")
        assert result["completed"] is True
        assert result["final_response"] == "after reset"


class TestOuterHandlerBoundary:
    """Direct checks on ``handle_outer_loop_error``'s text-reply classification."""

    @staticmethod
    def _handle(exc, *, in_text_reply, in_tool_round=False):
        from types import SimpleNamespace

        from agent.turn_loop_errors import handle_outer_loop_error

        agent = SimpleNamespace(
            max_iterations=90, suppress_status_output=True, session_id="s",
            _safe_print=lambda *a, **k: None, _persist_session=lambda *a, **k: None,
        )
        return handle_outer_loop_error(
            agent, e=exc, _outer_error_count=0, api_call_count=1, messages=[],
            conversation_history=[], _turn_exit_reason="unknown", failed=False,
            final_response=None, in_tool_round=in_tool_round, in_text_reply=in_text_reply,
        )

    def test_local_error_in_text_reply_breaks_failed(self):
        v = self._handle(TypeError("bad row"), in_text_reply=True)
        assert v.action == "break" and v.failed is True
        assert v._turn_exit_reason.startswith("text_reply_error")

    @pytest.mark.parametrize("exc", [
        InterruptedError("interrupted while finishing the reply"),
        ConnectionResetError("connection reset by peer"),
        TimeoutError("read timed out"),
        _provider_error(503),
        _provider_error(429),
    ])
    def test_interrupt_and_transport_errors_keep_falling_through(self, exc):
        assert self._handle(exc, in_text_reply=True).action == "fallthrough"

    def test_same_error_outside_the_reply_is_unchanged(self):
        """Before the reply round (normalisation), a local error still retries as before."""
        assert self._handle(TypeError("bad row"), in_text_reply=False).action == "fallthrough"

    def test_tool_round_keeps_its_own_exit(self):
        v = self._handle(ImportError("No module named 'x'"), in_text_reply=False, in_tool_round=True)
        assert v._turn_exit_reason.startswith("tool_round_error")

    def test_failure_copy_marks_it_failed_and_not_retryable(self):
        from agent.turn_failure_copy import exit_reason_failure

        verdict = exit_reason_failure("text_reply_error(Error while finishing the reply ...)")
        assert verdict is not None and verdict.reason == "loop_error" and verdict.retryable is False
        assert verdict.fails_turn is True
