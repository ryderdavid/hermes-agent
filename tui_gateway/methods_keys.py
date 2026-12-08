"""Credential-slot JSON-RPC handlers (spec keys-settings, tasks 1.1-1.3): ``keys.list``, ``keys.get``
and ``keys.test``. Logic lives in ``agent/credential_slots.py`` (derivation, source, status) and
``agent/credential_probe.py`` (the test call). Write-only on the wire (D5): no response carries a
key value, only ``last4``. Writes (``keys.set`` and the rest) are a separate change.

Slots are derived from the RAW config (``_load_cfg_raw``): the effective config expands ``${VAR}``
references into values, which would both hide the slot names and pull keys into this handler.

Bodies are rebound onto server.py's globals (method_ctx.bind_module) and reference them bare.
"""

from __future__ import annotations

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method
_profile_scoped = _registry.profile_scoped

_KEYS_ERR = 5420
_KEYS_NOT_FOUND = 4004


@method("keys.list")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from pathlib import Path
    from agent.credential_slots import list_slots
    from hermes_constants import get_hermes_home
    try:
        return _ok(rid, {"slots": list_slots(dict(_load_cfg_raw() or {}), Path(get_hermes_home()))})
    except Exception as e:  # health: allow BLE001 -- RPC boundary: answer with the error class, never a message that could quote config
        return _err(rid, _KEYS_ERR, f"Could not list keys ({type(e).__name__})")


@method("keys.get")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from pathlib import Path
    from agent.credential_slots import describe, find_slot
    from hermes_constants import get_hermes_home
    cfg = dict(_load_cfg_raw() or {})
    slot = find_slot(cfg, str(params.get("id") or ""))
    if slot is None:
        return _err(rid, _KEYS_NOT_FOUND, "No such key")
    try:
        return _ok(rid, {"slot": describe(slot, cfg, Path(get_hermes_home()))})
    except Exception as e:  # health: allow BLE001 -- RPC boundary: answer with the error class, never a message that could quote config
        return _err(rid, _KEYS_ERR, f"Could not read the key's status ({type(e).__name__})")


@method("keys.test")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from pathlib import Path
    from agent.credential_probe import test_slot
    from agent.credential_slots import describe, find_slot
    from hermes_constants import get_hermes_home
    cfg = dict(_load_cfg_raw() or {})
    slot = find_slot(cfg, str(params.get("id") or ""))
    if slot is None:
        return _err(rid, _KEYS_NOT_FOUND, "No such key")
    home = Path(get_hermes_home())
    try:
        before = describe(slot, cfg, home)
        outcome = test_slot(slot, cfg, home, source=before["source"])
        return _ok(rid, {**outcome, "slot": describe(slot, cfg, home)})
    except Exception as e:  # health: allow BLE001 -- RPC boundary: answer with the error class, never a message that could quote config
        return _err(rid, _KEYS_ERR, f"Could not test the key ({type(e).__name__})")


def register(server) -> None:
    bind_module(globals(), server, skip=("_",))
    # keys.test makes a network call (MCP handshake, provider probe): keep it off the reader.
    server._LONG_HANDLERS = server._LONG_HANDLERS | {"keys.test"}
