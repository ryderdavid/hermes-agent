"""A chat's own Antigravity worker (openspec gemini-chat-routes GR2-GR5): attaching it to a chat agent on
provider ``antigravity``, carrying the chat's model picks into the live ACP session, and bringing a closed
session back by resume (verified agy versions only) or by re-seeding a fresh one from the Hermes transcript.

The turn itself runs in :mod:`agent.antigravity_runtime`; the per-process holder (chat map, chat cap, idle
clock) is in :mod:`agent.antigravity_worker`. A chat worker is launched like a thread (the owner's signed-in
``agy``, ``--sandbox``, the delegation launch settings), never like a sealed epic-run worker.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from typing import Any, Mapping, Optional

from agent.antigravity_route import is_antigravity_provider

logger = logging.getLogger(__name__)

RESEED_HEADER = "Earlier in this conversation (from Hermes)"
RESEED_LIMIT = 32_000
FRESH_SESSION_NOTE = "Antigravity started a fresh session and was given this chat's recent messages."
#: The chat's last ACP session id in its session row's ``model_config`` (as thread rows keep their runtime).
ACP_SESSION_KEY = "antigravity_acp_session_id"
CARD_TOOLS = frozenset({"ui_render", "ui_ask", "canvas_edit", "mock_render", "mock_edit"})
_TOOL_LINE = 200


def is_chat_agent(agent: Any) -> bool:
    """A chat agent on route A: provider ``antigravity`` and no thread worker attached by delegation."""
    if not is_antigravity_provider(getattr(agent, "provider", "")):
        return False
    if getattr(agent, "api_mode", "") != "antigravity_acp":
        return False
    worker = getattr(agent, "_antigravity_worker", None)
    return worker is None or bool(getattr(worker, "is_chat", False))


def _requested(agent: Any, default_model: Optional[str], default_effort: Optional[str]) -> tuple[Any, Any]:
    from agent.transports.antigravity_acp_options import Requested
    model = str(getattr(agent, "model", "") or "").strip()
    reasoning = getattr(agent, "reasoning_config", None)
    effort = None
    if isinstance(reasoning, dict) and reasoning.get("enabled", True) and isinstance(reasoning.get("effort"), str):
        effort = reasoning["effort"].strip() or None
    pick = lambda value, default: (Requested(value, "explicit") if value
                                   else Requested(default, "route_default") if default else Requested(None))
    return pick(model, default_model), pick(effort, default_effort)


def ensure_chat_worker(agent: Any, session_key: Optional[str] = None, *,
                       config: Optional[Mapping[str, Any]] = None) -> Optional[Any]:
    """Attach the chat's worker to ``agent`` (the live one when the chat already has a session) and return it;
    None for an agent that is not a route-A chat. Never raises: a missing ``agy`` leaves a worker whose start
    fails with the install hint, so the turn says why."""
    if not is_chat_agent(agent):
        return None
    from agent.antigravity_route import chat_settings
    from agent.antigravity_worker import AntigravityWorker, chat_worker, register_chat
    key = str(session_key or getattr(agent, "_antigravity_chat_key", "") or getattr(agent, "session_id", "") or "")
    if not key:
        return None
    agent._antigravity_chat_key = key
    settings = chat_settings(config)
    model, effort = _requested(agent, settings.default_model, settings.default_effort)
    current = getattr(agent, "_antigravity_worker", None)
    live = current if current is not None and current.state != "terminal" else chat_worker(key)
    if live is not None and live.state != "terminal":
        live.model, live.effort = model, effort
        agent._antigravity_worker = live
        return live
    from hermes_constants import get_hermes_home
    from tools.external_worker_runtime import probe_antigravity
    availability = probe_antigravity(settings.launch)
    worker = AntigravityWorker(
        settings=settings.launch, executable=str(availability.path or "") if availability.ok else "",
        agent_version=availability.version, cwd=_chat_cwd(agent), model=model, effort=effort, first_prompt="",
        owner_home=str(get_hermes_home()), subagent_id=None, goal="", owner_session_key=key,
        chat_session_key=key, chat_cap=settings.max_chat_sessions)
    worker.state = "idle"
    agent._antigravity_worker = register_chat(worker)
    return agent._antigravity_worker


def _chat_cwd(agent: Any) -> str:
    """The chat's workspace (the folder its native tools would run in)."""
    with contextlib.suppress(Exception):
        from tools.delegate_tool_progress import _resolve_workspace_hint
        hint = _resolve_workspace_hint(agent)
        if hint and os.path.isdir(hint):
            return str(hint)
    return os.getcwd()


def sync_selection(worker: Any) -> None:
    """A live session follows the chat's model and thinking level: a switch between Antigravity models sets
    them with ``session/set_config_option`` and keeps the session (GR3)."""
    session = worker.session
    if session is None or session.state == "terminal":
        return
    held_model = (session.model or {}).get("value")
    held_effort = (session.effort or {}).get("value")
    want_model = worker.model.value if worker.model.source == "explicit" else None
    want_effort = worker.effort.value if worker.effort.source == "explicit" else None
    if (want_model and want_model != held_model) or (want_effort and want_effort != held_effort):
        session.select(worker.model, worker.effort, reselect=True)


# -- attachments (GR5: text only) -------------------------------------------------------------------

IMAGE_NOT_SENT = "Antigravity got this message's text only; the attached image was not sent."
_IMAGE_NOTE = "[The user attached an image ({name}); it was not sent: Antigravity chats take text only.]"
# The gateway's reference to an attached image (tui_gateway/session_history.py::_build_image_ref_message).
_IMAGE_REF = re.compile(r"\[The user attached an image: (?P<name>[^\]\n]*)\]\n"
                        r"\[Examine it with the vision_analyze tool using image_url: [^\]\n]*\]")


def chat_prompt_text(agent: Any, user_message: Any) -> str:
    """The text a chat sends agy: text parts and text attachments only. An attached image (an image part, or the
    gateway's image reference naming a Hermes tool agy does not have) is left out with a note in the prompt, and
    the turn says so once."""
    dropped = 0
    if isinstance(user_message, list):
        texts = [str(p.get("text") or "") for p in user_message if isinstance(p, dict) and p.get("type") == "text"]
        dropped = sum(1 for p in user_message if not (isinstance(p, dict) and p.get("type") == "text"))
        text = "\n".join(texts)
        if dropped:
            name = f"{dropped} attachment{'s' if dropped > 1 else ''}"
            text = "\n".join([text, _IMAGE_NOTE.format(name=name)]).strip()
    else:
        text = str(user_message or "")
    text, refs = _IMAGE_REF.subn(lambda m: _IMAGE_NOTE.format(name=m.group("name")), text)
    if dropped or refs:
        emit = getattr(agent, "_emit_warning", None)
        if callable(emit):
            with contextlib.suppress(Exception):
                emit(IMAGE_NOT_SENT)
    return text


# -- what agy reports about the chat (GR5) ----------------------------------------------------------

def adopt_title(agent: Any, session: Any) -> Optional[str]:
    """agy's generated title (``session_info_update``) names a chat Hermes has not named: no auxiliary model is
    needed. It replaces only an empty or placeholder title, never the owner's (``adopt_runtime_title``)."""
    title = getattr(session, "title", None)
    if not title or title == getattr(session, "adopted_title", None):
        return None
    session.adopted_title = title  # offered once; the store's precedence decides
    from agent.title_generator import adopt_runtime_title
    return adopt_runtime_title(getattr(agent, "_session_db", None), getattr(agent, "session_id", None), title,
                               getattr(agent, "_on_session_title", None))


def record_usage(agent: Any, session: Any, usage: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """agy's token ``usage`` on the prompt result (ACP Usage) goes into the chat's usage accounting as the Codex
    app server's does, and its ``usage_update`` sets the context ring (context in use and window). Returns the
    turn result's usage fields; empty when agy reported neither."""
    fields: dict[str, Any] = {}
    if isinstance(usage, Mapping) and usage:
        from types import SimpleNamespace

        from agent.codex_runtime import _record_codex_app_server_usage
        # ACP ``inputTokens`` is taken to include ``cachedReadTokens``, as Hermes' own ACP server reports it.
        fields = _record_codex_app_server_usage(agent, SimpleNamespace(token_usage_last={
            "inputTokens": usage.get("inputTokens"), "cachedInputTokens": usage.get("cachedReadTokens"),
            "outputTokens": usage.get("outputTokens"), "reasoningOutputTokens": usage.get("thoughtTokens"),
            "totalTokens": usage.get("totalTokens")}, model_context_window=None))
    context = getattr(session, "context_usage", None)
    compressor = getattr(agent, "context_compressor", None)
    if context and compressor is not None:
        compressor.context_length = context["size"]
        compressor.last_prompt_tokens = compressor.last_real_prompt_tokens = context["used"]
        fields["last_prompt_tokens"] = context["used"]
    return fields


# -- resume or re-seed (GR4) ------------------------------------------------------------------------

def stored_acp_session_id(agent: Any) -> Optional[str]:
    db, session_id = getattr(agent, "_session_db", None), getattr(agent, "session_id", None)
    if db is None or not session_id or not hasattr(db, "get_session"):
        return None
    with contextlib.suppress(Exception):
        raw = (db.get_session(session_id) or {}).get("model_config")
        config = json.loads(raw) if isinstance(raw, str) else raw
        value = config.get(ACP_SESSION_KEY) if isinstance(config, dict) else None
        return str(value) if value else None
    return None


def store_acp_session_id(agent: Any, acp_session_id: Optional[str]) -> None:
    db, session_id = getattr(agent, "_session_db", None), getattr(agent, "session_id", None)
    if db is None or not session_id or not acp_session_id or not hasattr(db, "patch_session_model_config"):
        return
    try:
        db.patch_session_model_config(session_id, {ACP_SESSION_KEY: acp_session_id})
    except Exception:  # resume is an optimisation; a re-seed still brings the chat back
        logger.debug("Could not store the Antigravity session id on %s", session_id, exc_info=True)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return str(content or "")


def _one_line(text: str, limit: int = _TOOL_LINE) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


def _args(call: Mapping[str, Any]) -> dict:
    raw = (call.get("function") or {}).get("arguments") if isinstance(call.get("function"), Mapping) else None
    if isinstance(raw, dict):
        return raw
    with contextlib.suppress(Exception):
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _message_lines(message: Mapping[str, Any]) -> list[str]:
    """One message as plain labelled text: cards as their ``fallback_text``, each tool row as one line."""
    role = message.get("role")
    text = _text(message.get("content")).strip()
    if role == "user":
        return [f"User: {text}"] if text else []
    if role == "assistant":
        lines = [f"Assistant: {text}"] if text else []
        for call in message.get("tool_calls") or []:
            if not isinstance(call, Mapping):
                continue
            name = str((call.get("function") or {}).get("name") or "tool")
            args = _args(call)
            if name in CARD_TOOLS:
                fallback = str(args.get("fallback_text") or args.get("title") or "").strip()
                lines.append(f"Card: {_one_line(fallback, 2000)}" if fallback else "Card shown")
            else:
                lines.append(f"Tool call {name}: {_one_line(json.dumps(args, ensure_ascii=False))}")
        return lines
    if role == "tool":
        return [f"Tool result: {_one_line(text)}"] if text else []
    return []


def reseed_text(history: list[dict], limit: int = RESEED_LIMIT) -> Optional[str]:
    """The re-seed block for a fresh session: the chat's recent messages as plain labelled text, newest kept,
    at most ``limit`` characters including the header. None when there is nothing to give."""
    header = f"{RESEED_HEADER}:"
    kept: list[str] = []
    used = len(header)
    for message in reversed(history or []):
        if not isinstance(message, Mapping):
            continue
        block = "\n".join(_message_lines(message))
        if not block:
            continue
        if used + 1 + len(block) > limit:
            if not kept:  # the newest message alone is too long: keep its end
                kept.append("…" + block[-(limit - used - 2):])
            break
        kept.append(block)
        used += 1 + len(block)
    if not kept:
        return None
    return "\n".join([header, *reversed(kept)])


_SAVED = "_antigravity_saved_route"


def enter_chat_route(agent: Any) -> None:
    """A chat now on route A: agy runs the whole turn, so the chat's fallback models and Hermes' compression
    are set aside (GR5: no silent move to another model; agy manages its own context). Restored on leaving."""
    if getattr(agent, _SAVED, None) is None:
        setattr(agent, _SAVED, {"fallback_chain": list(getattr(agent, "_fallback_chain", []) or []),
                                "compression_enabled": bool(getattr(agent, "compression_enabled", False))})
    agent._fallback_chain = []
    agent._fallback_model = None
    agent.compression_enabled = False


def _leave_chat_route(agent: Any) -> None:
    saved = getattr(agent, _SAVED, None)
    if not isinstance(saved, dict):
        return
    setattr(agent, _SAVED, None)
    agent._fallback_chain = list(saved.get("fallback_chain") or [])
    agent._fallback_model = agent._fallback_chain[0] if agent._fallback_chain else None
    agent.compression_enabled = bool(saved.get("compression_enabled"))


def close_on_provider_switch(agent: Any, old_provider: str, new_provider: str) -> None:
    """A chat that left Antigravity for another provider closes its ACP session at once (GR3); one that
    arrived sets fallback and compression aside (its worker attaches on the next turn)."""
    if is_antigravity_provider(new_provider):
        if getattr(agent, "api_mode", "") == "antigravity_acp" and is_chat_agent(agent):
            enter_chat_route(agent)
        return
    if not is_antigravity_provider(old_provider):
        return
    _leave_chat_route(agent)
    worker = getattr(agent, "_antigravity_worker", None)
    if worker is None or not getattr(worker, "is_chat", False):
        return
    from agent.antigravity_worker import close_worker
    close_worker(worker, "provider_switch")
    agent._antigravity_worker = None


def close_chat_session(session_key: Optional[str], reason: str = "chat_closed") -> bool:
    """The chat was closed or deleted: close its ACP session (no-op when it has none)."""
    if not session_key:
        return False
    from agent.antigravity_worker import close_chat
    return close_chat(str(session_key), reason)


_atexit_registered = False


def close_all_on_exit() -> None:
    """The gateway stops: every chat (and idle thread) session closes with the process."""
    global _atexit_registered
    if _atexit_registered:
        return
    _atexit_registered = True
    import atexit

    from agent.antigravity_worker import close_all_workers
    atexit.register(close_all_workers, "shutdown")
