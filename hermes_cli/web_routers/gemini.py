"""Gemini routes dashboard API: the REST mirror of the ``gemini.*`` JSON-RPC methods (GR19), the way
``/api/model/options`` mirrors ``model.options``. Same shapes; no response carries the key, and the
write refuses one (only an ``op://`` reference is stored).
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException
from starlette.concurrency import run_in_threadpool

from hermes_cli.web_routers._common import _config_profile_scope, config_write_scope, http_failure

_log = logging.getLogger("hermes_cli.web_server")
router = APIRouter()


def _scoped(profile: Optional[str], fn):
    def _run():
        with _config_profile_scope(profile):
            return fn()
    return run_in_threadpool(_run)


@router.get("/api/gemini/routes")
async def get_gemini_routes(profile: Optional[str] = None):
    from hermes_cli.gemini_routes import routes_payload
    with http_failure("GET /api/gemini/routes failed", 500, detail="Failed to read the Gemini routes"):
        return await _scoped(profile, routes_payload)


@router.put("/api/gemini/routes")
async def set_gemini_routes(body: dict[str, Any] = Body(...), profile: Optional[str] = None):
    from hermes_cli.config import is_managed
    from hermes_cli.gemini_routes import RouteSettingsError, apply_changes_to_config, routes_payload, validate_changes
    if is_managed():
        raise HTTPException(status_code=403, detail="managed install — configuration is read-only")

    def _apply():
        with config_write_scope(profile):
            apply_changes_to_config(validate_changes(body))
            return routes_payload()
    try:
        return await run_in_threadpool(_apply)
    except RouteSettingsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/api/gemini/key/test")
async def test_gemini_key(profile: Optional[str] = None):
    from hermes_cli.gemini_routes import run_key_test
    with http_failure("POST /api/gemini/key/test failed", 500, detail="Failed to test the Gemini API key"):
        return await _scoped(profile, run_key_test)


@router.get("/api/gemini/usage")
async def get_gemini_usage(profile: Optional[str] = None):
    from hermes_cli.gemini_routes import usage_payload
    with http_failure("GET /api/gemini/usage failed", 500, detail="Failed to read the Gemini API usage"):
        return await _scoped(profile, usage_payload)


# ── Google AI Ultra plan sign-in: the mirror of gemini.ultra.* (hermes_cli/google_ai_ultra.py) ──

def _ultra_http_error(exc) -> HTTPException:
    status = {"invalid_callback_url": 400, "state_mismatch": 400, "no_session": 409, "expired": 409,
              "off": 403, "not_installed": 404}.get(exc.code, 502)
    return HTTPException(status_code=status, detail={"reason": exc.code, "message": str(exc)})


async def _ultra(profile: Optional[str], fn, what: str):
    from hermes_cli.google_ai_ultra import UltraRouteError
    try:
        return await _scoped(profile, fn)
    except UltraRouteError as exc:
        raise _ultra_http_error(exc) from None
    except Exception as exc:  # health: allow BLE001 -- RPC boundary: answer with the error class, never a message that could quote a token
        _log.warning("%s failed (%s)", what, type(exc).__name__)
        raise HTTPException(status_code=500, detail=f"{what} failed") from None


@router.post("/api/gemini/ultra/signin/start")
async def start_gemini_ultra_signin(profile: Optional[str] = None):
    from hermes_cli.google_ai_ultra import signin_start
    return await _ultra(profile, signin_start, "POST /api/gemini/ultra/signin/start")


@router.post("/api/gemini/ultra/signin/complete")
async def complete_gemini_ultra_signin(body: dict[str, Any] = Body(...), profile: Optional[str] = None):
    from hermes_cli.gemini_routes import routes_payload
    from hermes_cli.google_ai_ultra import signin_complete

    def _complete():
        signin_complete(body.get("callback_url"))
        return routes_payload()
    return await _ultra(profile, _complete, "POST /api/gemini/ultra/signin/complete")


@router.post("/api/gemini/ultra/signout")
async def gemini_ultra_signout(body: dict[str, Any] = Body(default={}), profile: Optional[str] = None):
    from hermes_cli.gemini_routes import routes_payload
    from hermes_cli.google_ai_ultra import signout
    revoke = (body or {}).get("revoke", False)
    if not isinstance(revoke, bool):
        raise HTTPException(status_code=400, detail="revoke must be true or false")

    def _signout():
        signout(revoke)
        return routes_payload()
    return await _ultra(profile, _signout, "POST /api/gemini/ultra/signout")
