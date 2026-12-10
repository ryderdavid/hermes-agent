"""One model call with a hard deadline, for every assist method that asks a model.

``ask`` never raises and never blocks past its deadline: it returns the reply text, or ``None`` on a
deadline, a provider error or an empty reply, and the caller answers with its documented fallback. The
call goes through :func:`agent.auxiliary_client.call_llm` (the auxiliary path: its own client, not a
session's agent, so no session's prompt cache or history is touched). Prompt and reply text are never
logged above debug.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Callable, Mapping, Optional

logger = logging.getLogger(__name__)

JUDGE_DEADLINE_S = 2.5
WRITE_DEADLINE_S = 20.0
# A caller's deadline is the wall clock; the provider timeout is set a little under it so the
# request is torn down too instead of running on in the background.
_PROVIDER_MARGIN_S = 0.25


def _default_call(**kwargs: Any) -> Any:
    from agent.auxiliary_client import call_llm
    return call_llm(**kwargs)


def _reply_text(response: Any) -> str:
    try:
        content = response.choices[0].message.content
    except (AttributeError, IndexError, TypeError):
        return ""
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return content.strip() if isinstance(content, str) else ""


def ask(task: str, route: Optional[Mapping[str, str]], system: str, user: str, *, deadline_s: float,
        max_tokens: int, call: Optional[Callable[..., Any]] = None) -> Optional[str]:
    """Reply text of one call on *route* (``{provider, id}``; None = the task's own ``auxiliary.<task>``
    route), or None when it did not answer inside *deadline_s* seconds."""
    from agent.memory_provider import spawn_context_thread

    kwargs: dict[str, Any] = {
        "task": task, "temperature": 0, "max_tokens": max_tokens,
        "timeout": max(0.5, deadline_s - _PROVIDER_MARGIN_S),
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    if route:
        kwargs["provider"], kwargs["model"] = route["provider"], route["id"]
    box: dict[str, Any] = {}
    done = threading.Event()

    def run() -> None:
        try:
            box["text"] = _reply_text((call or _default_call)(**kwargs))
        except Exception as exc:  # health: allow BLE001 -- any provider failure becomes the caller's fallback
            box["error"] = type(exc).__name__
            logger.debug("assist %s call failed", task, exc_info=True)
        finally:
            done.set()

    spawn_context_thread(run, name=f"assist-{task}").start()
    if not done.wait(deadline_s):
        logger.info("assist %s: no reply inside %.1fs; using the fallback", task, deadline_s)
        return None
    if "error" in box:
        logger.info("assist %s: call failed (%s); using the fallback", task, box["error"])
        return None
    return box.get("text") or None


def json_object(text: Optional[str]) -> Optional[dict[str, Any]]:
    """The first JSON object in a model reply (bare, fenced, or with words around it), else None."""
    if not text:
        return None
    start = text.find("{")
    while start != -1:
        try:
            value, _end = json.JSONDecoder().raw_decode(text[start:])
        except ValueError:
            start = text.find("{", start + 1)
            continue
        return value if isinstance(value, dict) else None
    return None
