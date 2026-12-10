"""The model routes S0a runs on, each through its subscription sign-in only (no API key, no metered route).

- ``ClaudeDirectSdkRoute``: the ``claude-subscription-directsdk-experimental`` plugin's own ``Client`` (the
  transport Hermes uses for that provider), loaded read-only from the copy vendored in this repository
  (``plugins/model-providers/``; it streams tool-call argument deltas since dc5.20). It drives the signed-in
  official ``claude`` CLI; the plugin never reads or copies the login.
- ``CodexRoute``: ``openai-codex`` on ``chatgpt.com/backend-api/codex``, with the request body built by Hermes'
  own ``ResponsesApiTransport`` and the identity headers from ``agent.codex_headers``. The ChatGPT access token
  is read in memory from the Hermes auth store; nothing is written back. An expiring token is never refreshed
  here (a refresh rotates the stored grant): the route refuses and names the sign-in command instead.
- ``ScriptedRoute``: canned replies, for offline tests.

Given a listener (``agent.tool_arg_stream``), each route feeds the gateway's own stream consumer: the DirectSDK
stream's chunks go through the chat-completions ``_ToolCallAccumulator``, Codex's events through
``_consume_codex_event_stream``, as the agent loop does, so the listener hears the fragments the gateway would.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Iterable

from .harness import Reply, ToolCall

CLAUDE_PROVIDER = "claude-subscription-directsdk-experimental"
CODEX_PROVIDER = "openai-codex"
CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
REASONING = {"enabled": True, "effort": "medium"}  # the live config's agent.reasoning_effort
_TOKEN_SKEW_S = 15 * 60


VENDORED_CLAUDE_PLUGIN = Path(__file__).resolve().parents[2] / "plugins" / "model-providers" / CLAUDE_PROVIDER


class RouteUnavailable(RuntimeError):
    """The route cannot be reached within the eval's limits; the message says what the owner would run."""


def _live_home() -> Path:
    # The owner's Hermes home, read only. HERMES_HOME may point at a scratch home for this process.
    return Path(os.environ.get("S0A_LIVE_HERMES_HOME") or Path.home() / ".hermes")


class ClaudeDirectSdkRoute:
    provider = CLAUDE_PROVIDER

    def __init__(self, model: str, *, plugin_dir: Path | None = None, timeout: float = 300):
        plugin_dir = plugin_dir or VENDORED_CLAUDE_PLUGIN
        if not (plugin_dir / "directsdk.py").is_file():
            raise RouteUnavailable(f"The DirectSDK plugin is not installed at {plugin_dir}.")
        if str(plugin_dir) not in sys.path:
            sys.path.append(str(plugin_dir))  # its flat-import fallback; appended so nothing here is shadowed
        import directsdk
        self.model = model
        self.client = directsdk.Client(timeout=timeout)
        self.client_version = self._cli_version()
        plugin_version = next((line.split(":", 1)[1].strip() for line in (plugin_dir / "plugin.yaml").read_text().splitlines()
                               if line.startswith("version:")), "?")
        self.client_version += f"; plugin {plugin_version}"

    @staticmethod
    def _cli_version() -> str:
        try:
            out = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RouteUnavailable("The claude CLI is missing: install it, then run `claude auth login`.") from exc
        status = subprocess.run(["claude", "auth", "status"], capture_output=True, text=True, timeout=30, check=False)
        try:
            logged_in = json.loads(status.stdout).get("loggedIn") is True
        except json.JSONDecodeError:
            logged_in = False
        if not logged_in:
            raise RouteUnavailable("The claude CLI is not signed in: run `claude auth login`.")
        return f"claude {out.stdout.strip()}"

    def call(self, messages: list[dict], tools: list[dict], listener=None) -> Reply:
        kwargs = dict(model=self.model, messages=messages, tools=tools, extra_body={"reasoning": dict(REASONING)})
        if listener is None:
            response = self.client.chat.completions.create(**kwargs)
        else:
            response = self._streamed(kwargs, listener)
        message = response.choices[0].message
        calls = [ToolCall(c.id, c.function.name, c.function.arguments) for c in (message.tool_calls or [])]
        assistant = {"role": "assistant", "content": message.content,
                     "tool_calls": [{"id": c.id, "type": "function",
                                     "function": {"name": c.name, "arguments": c.arguments}} for c in calls] or None}
        if getattr(message, "reasoning_details", None):
            assistant["reasoning_details"] = message.reasoning_details  # signed thinking for the repair turn
        usage = response.usage
        admission = getattr(usage, "native_admission", None)
        return Reply(calls, message.content or "", assistant,
                     {"input_tokens": usage.prompt_tokens, "output_tokens": usage.completion_tokens},
                     getattr(admission, "request_id", None) if admission is not None else None)

    def _streamed(self, kwargs: dict, listener):
        """The plugin's stream, its tool-call deltas fed to the gateway's accumulator with *listener*; returns
        the whole response the plugin attaches to its final chunk."""
        from agent.chat_completion_helpers_tool_calls import _ToolCallAccumulator
        accumulator = _ToolCallAccumulator(listener=listener)
        stream = self.client.chat.completions.create(stream=True, **kwargs)
        try:
            for chunk in stream:
                for delta in (chunk.choices[0].delta.tool_calls or []) if chunk.choices else []:
                    accumulator.feed(delta)
                if hasattr(chunk, "_response"):
                    return chunk._response
        finally:
            stream.close()
        raise RuntimeError("The DirectSDK stream ended without its final response.")


def _jwt_exp(token: str) -> float | None:
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return None
    exp = claims.get("exp")
    return float(exp) if isinstance(exp, (int, float)) else None


def codex_access_token(auth_path: Path | None = None, now: float | None = None) -> str:
    """A live ChatGPT access token from the Hermes auth store, read only: the singleton provider state first,
    then the credential pool. Raises :class:`RouteUnavailable` when none has at least 15 minutes left."""
    auth_path = auth_path or _live_home() / "auth.json"
    try:
        store = json.loads(auth_path.read_text())
    except (OSError, ValueError) as exc:
        raise RouteUnavailable("No Hermes auth store: run `hermes auth add openai-codex`.") from exc
    now = time.time() if now is None else now
    candidates = [((store.get("providers") or {}).get(CODEX_PROVIDER) or {}).get("tokens", {}).get("access_token")]
    pool = sorted((store.get("credential_pool") or {}).get(CODEX_PROVIDER) or [], key=lambda e: e.get("priority", 0))
    candidates += [entry.get("access_token") for entry in pool
                   if entry.get("base_url", CODEX_BASE_URL).rstrip("/") == CODEX_BASE_URL]
    for token in candidates:
        if isinstance(token, str) and token and (exp := _jwt_exp(token)) and exp > now + _TOKEN_SKEW_S:
            return token
    raise RouteUnavailable("No Codex sign-in in the Hermes auth store has a live access token, and this eval never "
                           "refreshes one. Run `hermes auth add openai-codex` (or start a Hermes session on "
                           "openai-codex once, which refreshes it), then re-run.")


class CodexRoute:
    provider = CODEX_PROVIDER

    def __init__(self, model: str, *, timeout: float = 300):
        from openai import OpenAI, __version__ as openai_version

        from agent.codex_headers import codex_cloudflare_headers
        from agent.transports.codex import ResponsesApiTransport
        from hermes_cli.version_info import get_version_info

        token = codex_access_token()
        self.model = model
        self.session_id = f"s0a-{uuid.uuid4().hex[:12]}"
        self.transport = ResponsesApiTransport()
        self.client = OpenAI(api_key=token, base_url=CODEX_BASE_URL, timeout=timeout,
                             default_headers=codex_cloudflare_headers(token, base_url=CODEX_BASE_URL))
        self.client_version = f"HermesAgent/{get_version_info().base_version} (openai {openai_version})"

    def call(self, messages: list[dict], tools: list[dict], listener=None) -> Reply:
        kwargs = self.transport.build_kwargs(
            self.model, messages, tools, reasoning_config=dict(REASONING), session_id=self.session_id,
            provider=CODEX_PROVIDER, base_url=CODEX_BASE_URL, is_codex_backend=True)
        kwargs["stream"] = True
        calls, reasoning, text, usage, meta = [], [], [], {}, {"request_id": None, "failed": None}

        def read(event) -> None:
            kind = getattr(event, "type", "")
            if kind == "response.created":
                meta["request_id"] = getattr(event.response, "id", None)
            elif kind == "response.output_text.delta":
                text.append(event.delta)
            elif kind == "response.output_item.done":
                item = event.item.model_dump() if hasattr(event.item, "model_dump") else dict(event.item)
                if item.get("type") == "function_call":
                    calls.append(ToolCall(item.get("call_id") or item.get("id"), item["name"], item.get("arguments") or ""))
                elif item.get("type") == "reasoning":
                    reasoning.append(item)
            elif kind in ("response.completed", "response.incomplete"):
                raw = getattr(event.response, "usage", None)
                if raw is not None:
                    usage.update(input_tokens=raw.input_tokens, output_tokens=raw.output_tokens)
            elif kind in ("response.failed", "error"):
                detail = getattr(getattr(event, "response", None), "error", None) or getattr(event, "message", "")
                meta["failed"] = meta["failed"] or str(detail)[:300]

        events = self.client.responses.create(**kwargs)
        if listener is None:
            for event in events:
                read(event)
        else:
            # The gateway's Codex assembler consumes the stream and passes argument deltas to the listener;
            # ``on_event`` sees every event first, so the reply is read exactly as without a listener.
            from agent.codex_runtime import _consume_codex_event_stream
            _consume_codex_event_stream(events, model=self.model, on_event=read, tool_args_listener=listener)
        if meta["failed"]:
            raise RuntimeError(f"Codex response failed: {meta['failed']}")
        content = "".join(text)
        assistant = {"role": "assistant", "content": content or None,
                     "tool_calls": [{"id": c.id, "type": "function",
                                     "function": {"name": c.name, "arguments": c.arguments}} for c in calls] or None}
        if reasoning:
            assistant["codex_reasoning_items"] = reasoning  # encrypted reasoning replays on the repair turn
        return Reply(calls, content, assistant, usage, meta["request_id"])


class ScriptedRoute:
    """Replies from a script, in order: each entry is the ``a2ui`` text of one ``ui_render`` call, ``None``
    for a reply with no tool call, or an exception to raise."""

    provider = "scripted"
    client_version = "scripted"
    fragment_chars = 16

    def __init__(self, script: Iterable, model: str = "fake", *, name: str = "card", title: str = "Card",
                 fallback: str = "A card."):
        self.script, self.model = list(script), model
        self.name, self.title, self.fallback = name, title, fallback
        self.seen: list[list[dict]] = []

    def call(self, messages: list[dict], tools: list[dict], listener=None) -> Reply:
        self.seen.append([dict(m) for m in messages])
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        if step is None:
            return Reply([], "Here is the answer in text.", usage={"input_tokens": 10, "output_tokens": 5})
        call_id = f"call_{len(self.seen)}"
        args = json.dumps({"name": self.name, "title": self.title, "fallback_text": self.fallback, "a2ui": step})
        if listener is not None:  # as a provider streams it: the arguments in small fragments, in order
            listener.begin()
            for i in range(0, len(args), self.fragment_chars):
                listener.fragment(call_id, "ui_render", args[i:i + self.fragment_chars])
        return Reply([ToolCall(call_id, "ui_render", args)], "", {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "ui_render", "arguments": args}}],
        }, {"input_tokens": 10, "output_tokens": 20})
