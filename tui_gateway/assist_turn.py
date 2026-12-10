"""The routed turn (``prompt.submit`` ``route``, OpenSpec ``assist-service``).

* ``quick``: this one turn runs on the assist quick model. The swap is the voice-turn route
  (``agent/voice_turn_route.py``): bound after the prompt and history were settled for the main model,
  undone on every turn exit (errors included), and invisible to ``session.info`` and to the stored
  session row. The exchange is stored in the session's history like any other turn.
* ``delegate``: the turn stays on the main model, with a model-only note asking it to hand the chore to
  ``delegate_task``. Only when the agent has that tool; otherwise the turn runs as usual.

``answered_by`` (who ran a routed turn) goes on ``message.complete`` and into
``display_metadata.answered_by`` of the turn's stored assistant rows.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

ROUTES = ("quick", "delegate")
ANSWERED_BY_KEY = "answered_by"
DELEGATE_NOTE = (
    "[Note for this message only, not from the user: this request looks like a self-contained chore. Stay in "
    "charge, but hand the work itself to a sub-agent with delegate_task (one task, with every path and "
    "detail it needs), then report the result to the user in a few sentences. If it turns out not to be "
    "a chore a helper can do, just answer normally.]")


def requested_route(params: dict) -> Optional[str]:
    route = params.get("route")
    return route if route in ROUTES else None


def stage(session: dict, agent: Any, run_message: Any, prepend_note) -> Any:
    """Arm the route the submit asked for and return the model input for the turn. Always clears the
    previous turn's routing state first, so a plain turn can never inherit one."""
    route = session.pop("assist_route", None)
    session["assist_turn"] = None
    agent._assist_turn_route = None
    agent._assist_route_result = None
    if route not in ROUTES:
        return run_message
    try:
        from hermes_cli.assist import models, settings
        cfg = settings.load()
        quick = models.current_routes(cfg).quick
        effort = settings.quick_effort(cfg)
    except Exception:  # health: allow BLE001 -- an unreadable assist config means the turn runs unrouted
        logger.warning("assist route %s not staged: settings unavailable", route, exc_info=True)
        return run_message
    if route == "quick":
        if quick is None:
            logger.info("assist quick route asked for but no quick model is available; running on the main model")
            return run_message
        agent._assist_turn_route = {"provider": quick["provider"], "model": quick["id"], "reasoning_effort": effort}
        session["assist_turn"] = {"route": "quick", "model": quick}
        return run_message
    if "delegate_task" not in (getattr(agent, "valid_tool_names", None) or ()):
        logger.info("assist delegate route asked for but this session has no delegate_task; running as usual")
        return run_message
    session["assist_turn"] = {"route": "delegate", "model": None}
    return prepend_note(run_message, DELEGATE_NOTE)


def answered_by(session: dict, agent: Any) -> Optional[dict[str, str]]:
    """``{provider, id, label, route}`` for the turn that just ran, or None for an unrouted turn (and for
    a quick turn that fell back to the main model: too large for the quick model, or it could not be
    bound). Call after the turn; the agent is back on the session's model by then."""
    staged = session.get("assist_turn")
    if not isinstance(staged, dict):
        return None
    from hermes_cli.assist.models import model_label
    if staged["route"] == "quick":
        ran = getattr(agent, "_assist_route_result", None)
        if not (isinstance(ran, dict) and ran.get("routed")):
            return None
        provider, model = str(ran.get("provider") or ""), str(ran.get("model") or "")
        wanted = staged.get("model") or {}
        label = wanted.get("label") if (wanted.get("provider"), wanted.get("id")) == (provider, model) else ""
        return {"provider": provider, "id": model, "label": label or model_label(provider, model), "route": "quick"}
    provider, model = str(getattr(agent, "provider", "") or ""), str(getattr(agent, "model", "") or "")
    return {"provider": provider, "id": model, "label": model_label(provider, model), "route": "delegate"}


def stamp_rows(session: dict, agent: Any, messages: Any, start: Any, who: dict[str, str]) -> None:
    """Record *who* on the turn's assistant rows: the in-memory messages (so live history agrees) and
    their stored rows' ``display_metadata``. Best-effort: a failure only loses the label on reload."""
    if not isinstance(messages, list) or type(start) is not int or not 0 <= start < len(messages):
        return
    from agent.persisted_turn_receipt import committed_row_id
    db = getattr(agent, "_session_db", None)
    session_id = getattr(agent, "session_id", None) or session.get("session_key")
    for message in messages[start:]:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        meta = message.get("display_metadata")
        message["display_metadata"] = {**(meta if isinstance(meta, dict) else {}), ANSWERED_BY_KEY: dict(who)}
        row_id = committed_row_id(message)
        if db is None or not session_id or row_id is None:
            continue
        try:
            db.merge_message_display_metadata(session_id, row_id, {ANSWERED_BY_KEY: dict(who)})
        except Exception:  # health: allow BLE001 -- display metadata only; the turn itself is already stored
            logger.debug("answered_by not stored on row %s", row_id, exc_info=True)


def stored_answered_by(message: dict) -> dict:
    """``{"answered_by": {...}}`` for a stored assistant row of a routed turn, else ``{}``: only the four
    vetted fields, never the raw row metadata."""
    meta = message.get("display_metadata")
    who = meta.get("answered_by") if isinstance(meta, dict) else None
    if message.get("role") != "assistant" or not isinstance(who, dict):
        return {}
    return {"answered_by": {key: str(who.get(key) or "") for key in ("provider", "id", "label", "route")}}


def complete(session: dict, agent, result, payload: dict) -> None:
    """Settle a routed turn and put ``answered_by`` on its ``message.complete`` payload."""
    who = finish(session, agent, result)
    if who is not None:
        payload["answered_by"] = who


def finish(session: dict, agent: Any, result: Any) -> Optional[dict[str, str]]:
    """After a routed turn: stamp its rows and return ``answered_by`` for ``message.complete``."""
    try:
        who = answered_by(session, agent)
        if who is not None and isinstance(result, dict):
            stamp_rows(session, agent, result.get("messages"), getattr(agent, "_persist_user_message_idx", None), who)
        return who
    except Exception:  # health: allow BLE001 -- a label must never fail the turn's terminal event
        logger.debug("answered_by not resolved", exc_info=True)
        return None
    finally:
        session["assist_turn"] = None
