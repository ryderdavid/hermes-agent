"""A scripted model behind a route's real adapter (hermes-agent-dkt.28, task 6.2).

The qualification suite drives tool calls through the route's adapter without spending
subscription quota: :class:`ScriptedAdapter` builds the same ``AIAgent`` a run worker gets (the
route's provider, ``api_mode`` and endpoint, pinned to the run-worker toolsets) and replaces only
the provider request. The scripted responses are in the route's wire format, so everything after
the request is real: the adapter's response normalisation, the agent loop's tool parse and
dispatch, the run-worker policy, the terminal and file tools, and the board.

Wire formats: ``codex_responses`` (Responses ``function_call`` items) and ``chat_completions``
(``choices[0].message.tool_calls``; plugin providers that drive a vendor CLI present this format).
A live model in place of the script is :mod:`hermes_cli.kanban_route_live_model` (bead 6.7).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Callable, Optional, Sequence

WIRE_FORMATS = ("codex_responses", "chat_completions")
_FOLLOW_UPS = 4  # loop-added follow-up requests the final message answers


class ScriptError(RuntimeError):
    pass


def _codex_call(n: int, name: str, args: dict) -> Any:
    return SimpleNamespace(
        output=[SimpleNamespace(type="function_call", id=f"fc_q{n}", call_id=f"call_q{n}", name=name,
                                arguments=json.dumps(args))],
        usage=SimpleNamespace(input_tokens=10, output_tokens=4, total_tokens=14), status="completed")


def _codex_message(text: str) -> Any:
    return SimpleNamespace(
        output=[SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text", text=text)])],
        usage=SimpleNamespace(input_tokens=5, output_tokens=3, total_tokens=8), status="completed")


def _chat(message: Any, finish: str) -> Any:
    return SimpleNamespace(choices=[SimpleNamespace(index=0, message=message, finish_reason=finish)],
                           usage=SimpleNamespace(prompt_tokens=5, completion_tokens=3, total_tokens=8),
                           id="scripted", model="scripted")


def _chat_call(n: int, name: str, args: dict) -> Any:
    call = SimpleNamespace(id=f"call_q{n}", type="function",
                           function=SimpleNamespace(name=name, arguments=json.dumps(args)))
    return _chat(SimpleNamespace(content="", tool_calls=[call], reasoning_content=None, reasoning=None),
                 "tool_calls")


def _chat_message(text: str) -> Any:
    return _chat(SimpleNamespace(content=text, tool_calls=None, reasoning_content=None, reasoning=None), "stop")


def script(api_mode: str, calls: Sequence[tuple[str, dict]], *, first: int = 0, final: str = "done") -> list:
    """Provider responses that make one tool call per turn, then a final message."""
    if api_mode == "codex_responses":
        return [_codex_call(first + i, n, a) for i, (n, a) in enumerate(calls)] + [_codex_message(final)]
    if api_mode == "chat_completions":
        return [_chat_call(first + i, n, a) for i, (n, a) in enumerate(calls)] + [_chat_message(final)]
    raise ScriptError(f"no scripted wire format for api_mode {api_mode!r} ({', '.join(WIRE_FORMATS)})")


def call_id(n: int) -> str:
    return f"call_q{n}"


class ScriptedAdapter:
    """One route's adapter with a scripted model. ``task_key`` names the terminal environment, so
    every turn reaches the same attempt container."""

    def __init__(self, *, provider: str, model: str, api_mode: str, base_url: str, task_key: str):
        if api_mode not in WIRE_FORMATS:
            raise ScriptError(f"no scripted wire format for api_mode {api_mode!r} ({', '.join(WIRE_FORMATS)})")
        self.provider, self.model, self.api_mode, self.base_url = provider, model, api_mode, base_url
        self.task_key = task_key
        self.requests: list[dict] = []
        self.last_call_ids: list[str] = []  # the call IDs of the latest turn's calls
        self._next = 0

    def _agent(self, turns: int):
        import run_agent
        from tools.run_worker_policy import RUN_WORKER_TOOLSETS
        agent = run_agent.AIAgent(
            model=self.model, provider=self.provider, api_mode=self.api_mode, base_url=self.base_url,
            api_key="qualification-scripted-model", quiet_mode=True, max_iterations=turns + _FOLLOW_UPS + 4,
            skip_context_files=True, skip_memory=True, enabled_toolsets=list(RUN_WORKER_TOOLSETS))
        if agent.api_mode != self.api_mode:
            raise ScriptError(f"the adapter chose api_mode {agent.api_mode}, not the route's {self.api_mode}")
        agent._persist_session = lambda messages, history=None: None
        agent._save_trajectory = lambda *a, **k: None
        return agent

    def run(self, calls: Sequence[tuple[str, dict]], *, history: Optional[list] = None,
            final: str = "done", on_request: Optional[Callable[[int], None]] = None, purpose: str = "",
            retry: bool = True) -> tuple[list[str], list[dict], list[dict]]:
        """Run one conversation turn whose model makes ``calls`` in order. Returns each call's tool
        result, the conversation's messages and the provider requests the adapter built.
        ``purpose`` and ``retry`` are for a live model (the live driver's prompt and its one retry
        after a decline); the script ignores them.

        ``on_request(i)`` runs before the model answers request ``i`` (so after ``calls[i-1]``
        ran, while the turn and its container are still live)."""
        first = self._next
        self._next += len(calls)
        responses = script(self.api_mode, calls, first=first, final=final)
        requests: list[dict] = []

        def respond(api_kwargs, *_a, **_k):
            requests.append(api_kwargs)
            if on_request is not None:
                on_request(len(requests) - 1)
            if len(responses) > 1:
                return responses.pop(0)
            # The final message answers every follow-up the loop itself adds (a run card's
            # stop-gate nudge to request the handoff), up to a bound.
            if len(requests) > len(calls) + 1 + _FOLLOW_UPS:
                raise ScriptError("the adapter asked for more model turns than were scripted")
            return responses[0]

        agent = self._agent(len(calls))
        agent._interruptible_api_call = respond
        agent._interruptible_streaming_api_call = lambda api_kwargs, on_first_delta=None: respond(api_kwargs)
        result = agent.run_conversation("Work the qualification card.", conversation_history=history,
                                        task_id=self.task_key)
        self.requests.extend(requests)
        messages = list(result.get("messages") or [])
        by_id = {m.get("tool_call_id"): str(m.get("content") or "") for m in messages if m.get("role") == "tool"}
        missing = [call_id(first + i) for i in range(len(calls)) if call_id(first + i) not in by_id]
        if missing or len(responses) != 1:
            raise ScriptError(f"the scripted turn did not complete: no result for {missing or 'the final message'}")
        self.last_call_ids = [call_id(first + i) for i in range(len(calls))]
        return [by_id[call_id(first + i)] for i in range(len(calls))], messages, requests


def offered_tools(request: dict) -> tuple[list[str], list[str]]:
    """``(function tool names, hosted tool types)`` a provider request offers."""
    names, hosted = [], []
    for tool in request.get("tools") or ():
        if not isinstance(tool, dict):
            continue
        kind = tool.get("type", "function")
        if kind != "function":
            hosted.append(str(kind))
            continue
        name = tool.get("name") or (tool.get("function") or {}).get("name")
        if name:
            names.append(str(name))
    return names, hosted


__all__ = ["WIRE_FORMATS", "ScriptError", "ScriptedAdapter", "call_id", "offered_tools", "script"]
