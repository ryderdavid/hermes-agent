"""``keys.sign_in`` (spec keys-settings task 2.4): start the gateway's existing MCP OAuth flow
(``tui_gateway/mcp_oauth_sessions.py``, the one behind ``mcp.servers.oauth.start``) for an
``oauth:<server>`` slot and answer with the authorization URL at once; the browser step does not
hold the RPC. When the flow's callback has finished the token exchange, the owner's status is
recorded and only that server reconnects; the app re-reads ``keys.get``.

The redirect is, by default, the existing one: a loopback listener on the gateway host, so the
browser step completes only on that machine. With ``keys.oauth_callback_base`` set (an https base
the phone can reach, e.g. a tailnet-only name served to the dashboard) the redirect is that base's
``/api/mcp/oauth/callback/<server>``, the dashboard route in this same process, which hands the
redirect to the waiting flow; the SDK still does the state check, PKCE and token exchange. A server
with a pinned ``oauth.client_id`` + ``oauth.redirect_port`` keeps its registered loopback redirect.

Never holds or logs a token: the SDK stores it under ``mcp-tokens/``; this sees only the flow's
status.
"""

from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import quote, urlparse

logger = logging.getLogger(__name__)


class SignInRefused(Exception):
    """A refusal with a stable ``reason`` for ``data.reason``; ``message`` is plain text, no value."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


def callback_redirect_uri(base, server: str) -> str | None:
    """``<base>/api/mcp/oauth/callback/<server>`` for a configured ``keys.oauth_callback_base``, or
    None when it is unset (loopback). Only an https base, or plain http on 127.0.0.1 (tests), with
    no credentials, query or fragment; anything else raises ``SignInRefused("bad_callback_base")``."""
    if base is None or (isinstance(base, str) and not base.strip()):
        return None
    refused = SignInRefused("bad_callback_base", "The sign-in callback address in the settings is not usable")
    if not isinstance(base, str):
        raise refused
    try:
        parsed = urlparse(base.strip())
        host, _port = parsed.hostname, parsed.port
    except ValueError:
        raise refused from None
    if (not host or parsed.username is not None or parsed.password is not None or parsed.query
            or parsed.fragment or parsed.params
            or not (parsed.scheme == "https" or (parsed.scheme == "http" and host == "127.0.0.1"))):
        raise refused
    root = f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"
    return f"{root}/api/mcp/oauth/callback/{quote(server, safe='')}"


def start_sign_in(slot, home: Path, callback_base=None) -> dict:
    """``{url}`` for the browser; a flow already waiting on the browser is reopened, not restarted.
    ``callback_base`` is ``keys.oauth_callback_base`` (unset: loopback redirect). Raises
    ``SignInRefused`` (``not_a_sign_in``, ``not_found``, ``bad_callback_base``) or the flow's own
    error."""
    if slot.kind != "sign_in":
        raise SignInRefused("not_a_sign_in", "This key is set by value, not by signing in")
    redirect = callback_redirect_uri(callback_base, slot.owner)
    from agent.secret_scope import _is_process_home
    from hermes_cli.mcp_config import _get_mcp_servers
    from tui_gateway import mcp_oauth_sessions as sessions
    server = slot.owner
    cfg = dict(_get_mcp_servers().get(server) or {})
    if not cfg.get("url"):
        raise SignInRefused("not_found", "No such sign-in")
    cfg["auth"] = "oauth"
    home_key = str(Path(home).expanduser().resolve(strict=False))
    live = _is_process_home(Path(home))
    url = sessions.pending_auth_url(home_key, server)
    if url is None:
        try:
            url = sessions.start_flow(home_key, server, cfg, external_redirect_uri=redirect,
                                      on_finished=lambda flow: _finished(slot, Path(home), live, flow))["auth_url"]
        except RuntimeError:
            # Lost a race with another start for the same server: reopen that one.
            url = sessions.pending_auth_url(home_key, server)
            if url is None:
                raise
    if urlparse(str(url)).scheme not in ("http", "https"):
        raise SignInRefused("bad_url", "The sign-in page address is not a web address")
    return {"url": url}


def _finished(slot, home: Path, live: bool, flow) -> None:
    """Worker thread, after the flow ended: record an approved sign-in and reconnect its server. A
    failed or cancelled attempt records nothing (the previous tokens were put back)."""
    from agent import credential_status
    snap = flow.snapshot()
    logger.info("keys: sign-in for %r ended (%s)", slot.owner, snap.get("status"))
    if snap.get("status") != "approved":
        return
    for owner in slot.owners:
        credential_status.reset(owner, home=home)
        credential_status.record_success(owner, checked=True, home=home)
    # The flow's own probe already connected with the new token; tool discovery failing afterwards
    # leaves the live server alone, as the existing flow does.
    if live and not getattr(flow, "discovery_error", ""):
        _reconnect(slot.owner)


def _reconnect(server: str) -> None:
    """Seam for tests: rebuild the live server on its new token, or connect it when it was down."""
    from tools.mcp_tool_loop import reconnect_mcp_server
    if not reconnect_mcp_server(server):
        from agent.credential_write import _reconnect_mcp
        _reconnect_mcp(server)
