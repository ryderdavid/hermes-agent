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
