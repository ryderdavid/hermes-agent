"""``keys.test`` (keys-settings D3): the cheapest real call for a credential slot's owner, recorded
into :mod:`agent.credential_status`. MCP servers: a temporary ``initialize`` + ``tools/list``;
the Gemini route: its existing key test; TTS/STT providers: their metadata probe (no credits).

The outcome never carries a value or an error body: ``working``, ``failing`` (auth refused),
``unreachable`` (no answer, status unchanged), ``needs_sign_in``, ``missing`` or ``unsupported``.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_TIMEOUT = 15.0
# provider -> metadata URL (no credits spent); mirrors ``hermes doctor --live``'s audio probes.
_AUDIO_PROBE_URLS = {
    "elevenlabs": "https://api.elevenlabs.io/v1/voices",
    "openai": "https://api.openai.com/v1/models",
    "groq": "https://api.groq.com/openai/v1/models",
}


def _result(outcome: str, message: str) -> dict[str, Any]:
    return {"outcome": outcome, "message": message}


def _probe_mcp(server: str, server_cfg: dict) -> None:
    """Seam for tests: raises on failure."""
    from hermes_cli.mcp_config import _probe_single_server
    _probe_single_server(server, server_cfg, connect_timeout=_TIMEOUT)


def _test_mcp(slot, cfg: dict, home: Path) -> dict[str, Any]:
    from agent import credential_status
    from agent.credential_slots import _oauth_signed_in
    server = slot.owner
    owner = f"mcp_server:{server}"
    server_cfg = (cfg.get("mcp_servers") or {}).get(server)
    if not isinstance(server_cfg, dict):
        return _result("unsupported", f"MCP server {server!r} is not configured")
    if str(server_cfg.get("auth") or "").lower() == "oauth" and not _oauth_signed_in(server, home):
        # Never start a browser sign-in from a test.
        return _result("needs_sign_in", f"{server} needs a sign-in first")
    try:
        _probe_mcp(server, dict(server_cfg))
    except Exception as exc:  # health: allow BLE001 -- every probe failure is an outcome; its message may quote config, so it is not logged
        root = _root(exc)
        cls = credential_status.error_class_for(root)
        if cls is not None:
            credential_status.record_auth_failure(owner, cls, checked=True, home=home)
            if slot.kind == "sign_in":
                return _result("needs_sign_in", f"{server} refused the sign-in; sign in again")
            return _result("failing", f"{server} rejected the key ({cls.replace('_', ' ').upper()})")
        credential_status.record_checked(owner, home=home)
        return _result("unreachable", f"Could not reach {server} ({type(root).__name__})")
    credential_status.record_success(owner, checked=True, home=home)
    return _result("working", f"{server} accepted the key")


def _root(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


def _http_get(url: str, headers: dict) -> Any:
    """Seam for tests."""
    import httpx
    with httpx.Client(timeout=_TIMEOUT) as http:
        return http.get(url, headers=headers)


def _test_audio(slot, home: Path) -> dict[str, Any]:
    from agent import credential_status
    from agent.credential_slots import _process_value
    provider = slot.owner
    key = _process_value(slot.id)
    if not key:
        return _result("missing", "No key")
    headers = {"xi-api-key": key} if provider == "elevenlabs" else {"Authorization": f"Bearer {key}"}
    owner = f"provider:{provider}"
    import httpx
    try:
        resp = _http_get(_AUDIO_PROBE_URLS[provider], headers)
    except httpx.HTTPError as exc:
        credential_status.record_checked(owner, home=home)
        return _result("unreachable", f"Could not reach {provider} ({type(exc).__name__})")
    finally:
        key = headers = None  # drop the value as soon as the call is done
    code = getattr(resp, "status_code", 0)
    if code in (401, 403):
        credential_status.record_auth_failure(owner, f"http_{code}", checked=True, home=home)
        return _result("failing", f"{slot.display_name} was rejected (HTTP {code})")
    if 200 <= code < 300:
        credential_status.record_success(owner, checked=True, home=home)
        return _result("working", f"{slot.display_name} works")
    credential_status.record_checked(owner, home=home)
    return _result("unreachable", f"{provider} answered HTTP {code}")


def _test_gemini(home: Path) -> dict[str, Any]:
    from agent import credential_status
    from hermes_cli.gemini_routes import run_key_test
    reply = run_key_test()
    state = reply.get("state")
    owner = "provider:gemini"
    if state == "works":
        credential_status.record_success(owner, checked=True, home=home)
        return _result("working", "Gemini API key works")
    if state == "refused":
        credential_status.record_auth_failure(owner, "provider_auth", checked=True, home=home)
        return _result("failing", "The Gemini API refused the key")
    credential_status.record_checked(owner, home=home)
    return _result("unreachable", str(reply.get("message") or "Gemini API key test was inconclusive"))


def test_slot(slot, cfg: dict, home: Path, *, source: Optional[str] = None) -> dict[str, Any]:
    """Run the owner's cheapest real call for ``slot`` and record the outcome."""
    from agent.credential_slots import GEMINI_SLOT_ID, _AUDIO_KEYS
    if slot.kind == "key" and source == "missing":
        return _result("missing", "No key")
    if slot.owner_kind == "mcp_server":
        return _test_mcp(slot, cfg, home)
    if slot.id == GEMINI_SLOT_ID:
        return _test_gemini(home)
    if slot.owner_kind == "provider" and slot.owner in _AUDIO_KEYS:
        return _test_audio(slot, home)
    return _result("unsupported", f"No test call is available for {slot.display_name}")
