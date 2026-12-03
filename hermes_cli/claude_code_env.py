"""Drop what a Claude Code session leaks into a Hermes started from inside it.

Claude Code marks every process it spawns with ``CLAUDECODE=1`` and hands down its own session
variables (``CLAUDE_CODE_SESSION_ID``, ``CLAUDE_CODE_ENTRYPOINT``, messaging socket and token,
host feature toggles such as ``CLAUDE_CODE_SIMPLE``) and its ``ANTHROPIC_BASE_URL``. A gateway or
CLI started from such a shell passed all of it on to the ``claude`` child of the Claude
subscription plugin, which refuses ``ANTHROPIC_BASE_URL`` outright (hermes-agent-3x8); under
launchd the same gateway never sees them.

Only with the marker present, and only Claude Code's own names: the owner's backend and login
choices (``CLAUDE_CONFIG_DIR``, ``CLAUDE_CODE_OAUTH_TOKEN``, ``CLAUDE_CODE_USE_*``), API keys and
any unrelated ``CLAUDE_*`` name (a custom provider's ``key_env``) stay. ``load_hermes_dotenv``
runs this before the profile ``.env`` loads with override, so a value the owner set there on
purpose (a custom ``ANTHROPIC_BASE_URL`` for an API-key route) comes straight back.
"""
from __future__ import annotations

import logging
import os
from typing import MutableMapping

logger = logging.getLogger(__name__)

# Set by Claude Code in every process it spawns.
SESSION_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")
# Claude Code's own namespaces and the session-only names outside them.
_SESSION_PREFIXES = ("CLAUDE_CODE_", "CLAUDE_AGENT_SDK_", "CLAUDE_PLUGIN_", "CLAUDE_PREVIEW_")
_SESSION_NAMES = frozenset({"CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_PROJECT_DIR", "CLAUDE_ENV_FILE"})
# The backend Claude Code itself was pointed at; the subscription plugin refuses it.
_INHERITED_BACKEND = ("ANTHROPIC_BASE_URL",)
# Owner configuration inside Claude Code's namespace: a login token and backend selectors.
# Kept, so a real conflict is still refused by name rather than silently changed.
OWNER_NAMES = frozenset({
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
})

# Appended to the subscription plugin's refusal wherever Hermes summarises it.
NATIVE_OVERRIDE_REFUSAL = "refuses conflicting native auth/backend overrides"


def native_override_hint(home: str) -> str:
    return (
        " — Hermes passes its own environment to Claude Code, and the variables named above "
        "point it away from your subscription. Remove them from "
        f"`{home}/.env` and from the shell or service that starts Hermes, then restart Hermes "
        "(a custom ANTHROPIC_BASE_URL belongs to an API-key route, not the subscription one). "
        "Claude Code's own values are dropped automatically when Hermes starts inside a Claude Code session."
    )


def inside_claude_code(env: MutableMapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return any((env.get(name) or "").strip() for name in SESSION_MARKERS)


def _is_session_name(name: str) -> bool:
    if name in OWNER_NAMES:
        return False
    return name in _SESSION_NAMES or name in _INHERITED_BACKEND or name.startswith(_SESSION_PREFIXES)


def scrub_claude_code_session_env(env: MutableMapping[str, str] | None = None) -> list[str]:
    """Remove Claude Code's session variables from *env* (default ``os.environ``); the names removed.

    A no-op unless a session marker is present, so a supervised gateway and an owner's own
    ``ANTHROPIC_BASE_URL`` outside Claude Code are never touched."""
    env = os.environ if env is None else env
    if not inside_claude_code(env):
        return []
    dropped = sorted(name for name in list(env) if _is_session_name(name))
    for name in dropped:
        env.pop(name, None)
    if dropped and env is os.environ:
        logger.info(
            "Started inside a Claude Code session: dropped %d of its variables (%s). "
            "Set a value in the profile .env to keep it.",
            len(dropped), ", ".join(name for name in dropped if name in _INHERITED_BACKEND) or "session only",
        )
    return dropped
