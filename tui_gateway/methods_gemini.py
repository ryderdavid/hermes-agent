"""Gemini routes JSON-RPC handlers (GR19): ``gemini.routes.get``, ``gemini.routes.set``,
``gemini.key.test`` and ``gemini.usage.get``. Shared logic lives in ``hermes_cli/gemini_routes.py``;
the dashboard mirrors these at ``/api/gemini/...``. No response carries the Gemini API key, and
``set`` refuses one.

``gemini.ultra.signin.start`` / ``gemini.ultra.signin.complete`` / ``gemini.ultra.signout`` drive the
Google AI Ultra plan sign-in (``hermes_cli/google_ai_ultra.py``); no result or error carries a token,
an authorization code or key material.

Bodies are rebound onto server.py's globals (method_ctx.bind_module) and reference them bare.
"""

from __future__ import annotations

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method
_profile_scoped = _registry.profile_scoped

_GEMINI_ERR = 5410


@method("gemini.routes.get")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.gemini_routes import routes_payload
    try:
        return _ok(rid, routes_payload())
    except Exception as e:
        return _err(rid, _GEMINI_ERR, str(e))


@method("gemini.routes.set")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.config import is_managed
    from hermes_cli.gemini_routes import RouteSettingsError, after_changes, routes_payload, validate_changes
    if is_managed():
        return _err(rid, 4006, "managed install — configuration is read-only")
    try:
        updates = validate_changes(params)
    except RouteSettingsError as e:
        return _err(rid, 4002, str(e))
    try:
        _write_config_keys(updates)
        after_changes(updates)
        return _ok(rid, routes_payload())
    except Exception as e:
        return _err(rid, _GEMINI_ERR, str(e))


@method("gemini.key.test")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.gemini_routes import run_key_test
    try:
        return _ok(rid, run_key_test())
    except Exception as e:
        return _err(rid, _GEMINI_ERR, str(e))


@method("gemini.usage.get")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.gemini_routes import usage_payload
    try:
        return _ok(rid, usage_payload())
    except Exception as e:
        return _err(rid, _GEMINI_ERR, str(e))


def _ultra_err(rid, exc) -> dict:
    """An ``UltraRouteError`` as a JSON-RPC error: 4002 for a bad request, else the Gemini routes
    code; ``data.reason`` is the machine-readable cause (``off``, ``expired``, ``state_mismatch`` ...)."""
    code = 4002 if exc.code in ("invalid_callback_url", "state_mismatch", "no_session", "expired") else _GEMINI_ERR
    return _err(rid, code, str(exc), {"reason": exc.code})


@method("gemini.ultra.signin.start")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.google_ai_ultra import UltraRouteError, signin_start
    try:
        return _ok(rid, signin_start())
    except UltraRouteError as e:
        return _ultra_err(rid, e)
    except Exception as e:  # health: allow BLE001 -- RPC boundary: answer with the error class, never a message that could quote a token
        return _err(rid, _GEMINI_ERR, f"Google sign-in could not start ({type(e).__name__})")


@method("gemini.ultra.signin.complete")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.gemini_routes import routes_payload
    from hermes_cli.google_ai_ultra import UltraRouteError, signin_complete
    try:
        signin_complete(params.get("callback_url"))
        return _ok(rid, routes_payload())
    except UltraRouteError as e:
        return _ultra_err(rid, e)
    except Exception as e:  # health: allow BLE001 -- RPC boundary: answer with the error class, never a message that could quote a token
        return _err(rid, _GEMINI_ERR, f"Google sign-in could not finish ({type(e).__name__})")


@method("gemini.ultra.signout")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.gemini_routes import routes_payload
    from hermes_cli.google_ai_ultra import UltraRouteError, signout
    revoke = params.get("revoke", False)
    if not isinstance(revoke, bool):
        return _err(rid, 4002, "revoke must be true or false")
    try:
        signout(revoke)
        return _ok(rid, routes_payload())
    except UltraRouteError as e:
        return _ultra_err(rid, e)
    except Exception as e:  # health: allow BLE001 -- RPC boundary: answer with the error class, never a message that could quote a token
        return _err(rid, _GEMINI_ERR, f"Google sign-out failed ({type(e).__name__})")


def register(server) -> None:
    bind_module(globals(), server, skip=("_",))
    # Connect, the Gemini API and the `agy --version` probe can each take seconds: keep them off the reader.
    server._LONG_HANDLERS = server._LONG_HANDLERS | _registry.names()
