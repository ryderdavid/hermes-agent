"""Give a cold Open Design MCP server a bounded chance to connect before a session's first prompt is frozen.

The system prompt is built once, on the first turn, and its "Durable documents" section is chosen from the
tools the agent can reach at that moment (``ui_surfaces.guidance.prompt_section``). The agent build waits only
``mcp_discovery_timeout`` (1.5 s) for discovery, which a cold ``docker exec`` Open Design server does not
meet, so the first session after a gateway start was told "Open Design is not connected" for its whole life.

:func:`await_open_design_for_first_prompt` runs just before that first build, and only when every one of these
holds, so nothing changes for any other session:

- the session has ``design_artifact_export`` (a surface-drawing client with ``design_artifacts.enabled``);
- the Open Design write tools are not reachable yet (neither direct nor, under tool search, through
  ``tool_call`` within the session's own toolset scope);
- an ``open-design`` server is configured, enabled and allowed by the process's MCP server filter, and
  discovery for it is running or due (a failed connect past its cooldown is retried here).

It then joins discovery for at most ``mcp_single_query_discovery_timeout`` (default 15 s; like a one-shot, a
frozen prompt has no later turn to recover in) and rebuilds the agent's tool snapshot the same way the
pre-first-turn late refresh does. The rebuild uses the agent's own toolset selection, so a restricted session
gains nothing it was not already entitled to. A server that does not come up in time leaves the section saying
documents are unavailable, which is then true.
"""

from __future__ import annotations

import logging
import sys
import time
from typing import Any

logger = logging.getLogger(__name__)

OPEN_DESIGN_SERVER = "open-design"
_OD_WRITE_TOOLS = frozenset({"mcp__open_design__write_file", "mcp__open_design__create_artifact"})


def open_design_reachable(agent: Any) -> bool:
    """True when the session can call both Open Design write tools, directly or through ``tool_call``."""
    direct = set(getattr(agent, "valid_tool_names", None) or ())
    if _OD_WRITE_TOOLS <= direct:
        return True
    from tools.tool_search_catalog import TOOL_CALL_NAME
    if TOOL_CALL_NAME not in direct:
        return False
    from agent.tool_executor import _tool_search_scoped_names
    return _OD_WRITE_TOOLS <= direct | set(_tool_search_scoped_names(agent))


def _open_design_configured() -> bool:
    try:
        from hermes_cli.mcp_startup import get_mcp_server_filter
        from tools.mcp_tool_discovery import _enabled_config_names
    except ImportError:
        return False
    allowed = get_mcp_server_filter()
    if allowed is not None and OPEN_DESIGN_SERVER not in allowed:
        return False
    try:
        return OPEN_DESIGN_SERVER in _enabled_config_names()
    except (OSError, ValueError, TypeError, KeyError):
        logger.debug("design readiness: mcp_servers config unreadable", exc_info=True)
        return False


def _discovery_pending() -> bool:
    """Discovery is running, or ``open-design`` is due a (re)connect: then starting discovery helps."""
    from hermes_cli.mcp_startup import mcp_discovery_in_flight
    if mcp_discovery_in_flight():
        return True
    entry = sys.modules.get("tui_gateway.entry")  # the stdio TUI owns its own discovery thread
    if entry is not None and getattr(entry, "mcp_discovery_in_flight", lambda: False)():
        return True
    from tools.mcp_tool_discovery import mcp_servers_awaiting_connect
    return OPEN_DESIGN_SERVER in mcp_servers_awaiting_connect()


def _join_discovery(deadline: float) -> None:
    from hermes_cli.mcp_startup import join_mcp_discovery, start_background_mcp_discovery
    # Idempotent: joins a running thread, or starts one for servers awaiting (re)connect.
    start_background_mcp_discovery(logger=logger, thread_name="design-readiness-mcp-discovery")
    join_mcp_discovery(timeout=max(0.0, deadline - time.monotonic()))
    entry = sys.modules.get("tui_gateway.entry")
    if entry is not None and hasattr(entry, "join_mcp_discovery"):
        entry.join_mcp_discovery(timeout=max(0.0, deadline - time.monotonic()))


def _await(agent: Any, timeout: float | None, *, preserve_prefix: bool, why: str) -> bool:
    try:
        if "design_artifact_export" not in set(getattr(agent, "valid_tool_names", None) or ()):
            return False
        if open_design_reachable(agent):
            return True
        if not _open_design_configured() or not _discovery_pending():
            return False
        from hermes_cli.mcp_startup import _resolve_discovery_timeout
        bound = _resolve_discovery_timeout(timeout, single_query=True)
        started = time.monotonic()
        _join_discovery(started + bound)
        from tools.mcp_tool_agent import refresh_agent_mcp_tools
        added = refresh_agent_mcp_tools(agent, quiet_mode=True, preserve_prefix=preserve_prefix)
        ok = open_design_reachable(agent)
        logger.info("design readiness (%s): waited %.1fs for Open Design discovery (bound %.0fs); reachable=%s, "
                    "tools added=%d", why, time.monotonic() - started, bound, ok, len(added or ()))
        return ok
    except Exception:  # best-effort boundary (traceback logged): the prompt then says documents are unavailable
        logger.warning("design readiness: Open Design discovery wait failed", exc_info=True)
        return False


def await_open_design_for_first_prompt(agent: Any, *, timeout: float | None = None) -> bool:
    """See the module docstring. Returns whether Open Design is reachable afterwards. Never raises."""
    return _await(agent, timeout, preserve_prefix=False, why="first prompt")


# The first line of ``ui_surfaces.guidance.DESIGN_ARTIFACT_GUIDANCE``: a stored prompt that carries it told
# the model to use Open Design.
_DOCUMENTS_PROMISED = "Documents are made in Open Design on this Mac"


def await_open_design_for_resumed_prompt(agent: Any, stored_prompt: str, *, timeout: float | None = None) -> bool:
    """A continuing session (e.g. resumed after a gateway restart) whose restored, frozen prompt promises Open
    Design gets the same bounded wait before its turn, so its first document call does not meet a server that
    is still starting. The tool array is rebuilt with ``preserve_prefix`` (existing slots and bytes kept, new
    tools appended), and only when Open Design is actually missing. Never raises."""
    if _DOCUMENTS_PROMISED not in (stored_prompt or ""):
        return False
    return _await(agent, timeout, preserve_prefix=True, why="resumed prompt")
