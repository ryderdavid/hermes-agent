"""Credential-slot JSON-RPC handlers (spec keys-settings, tasks 1.1-1.3): ``keys.list``, ``keys.get``
and ``keys.test``; ``keys.sign_in`` (task 2.4, ``agent/credential_sign_in.py``). Logic lives in ``agent/credential_slots.py`` (derivation, source, status) and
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
_KEYS_REFUSED = 4420
_KEYS_WRITE_FAILED = 5421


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


def _keys_slot(params: dict):
    """``(slot, raw cfg)`` for ``params.id``; slot None when unknown."""
    from agent.credential_slots import find_slot
    cfg = dict(_load_cfg_raw() or {})
    return find_slot(cfg, str(params.get("id") or "")), cfg


def _keys_write_mapping(dotted: str, value) -> None:
    """Set (or, with ``None``, unset) one dotted config key through the config-save path."""
    from hermes_cli.config_backend import supports_file_tooling
    if value is not None:
        _write_config_keys({dotted: value})
        return
    from .methods_config_set import _refuse_managed_keys
    _refuse_managed_keys(dotted)
    if not supports_file_tooling():
        _write_config_changes({}, (dotted,))
        return
    cfg = _load_cfg_raw()
    *parents, leaf = dotted.split(".")
    current = cfg
    for key in parents:
        current = current.get(key) if isinstance(current, dict) else None
        if not isinstance(current, dict):
            return
    if leaf in current:
        del current[leaf]
        _save_cfg(cfg)


def _keys_ctx():
    from pathlib import Path
    from agent.credential_write import WriteContext
    from hermes_constants import get_hermes_home
    return WriteContext(home=Path(get_hermes_home()), load_cfg=lambda: dict(_load_cfg_raw() or {}),
                        write_mapping=_keys_write_mapping)


def _keys_write(rid, params: dict, fn, *, nonce: bool):
    """Shared shape of the write handlers: unknown id, nonce, refusal -> error with data.reason."""
    from agent.credential_write import KeyWriteRefused, consume
    slot, _cfg = _keys_slot(params)
    if slot is None:
        return _err(rid, _KEYS_NOT_FOUND, "No such key")
    ctx = _keys_ctx()
    try:
        if nonce:
            consume(ctx.home, slot.id, params.get("nonce"))
        return _ok(rid, fn(ctx, slot))
    except KeyWriteRefused as e:
        code = _KEYS_WRITE_FAILED if e.reason == "write_failed" else _KEYS_REFUSED
        return _err(rid, code, e.message, data={"reason": e.reason})
    except Exception as e:  # health: allow BLE001 -- RPC boundary: the error class only, never a message that could quote a value
        return _err(rid, _KEYS_WRITE_FAILED, f"Could not change the key ({type(e).__name__})",
                    data={"reason": "write_failed"})


@method("keys.challenge")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from agent.credential_write import challenge
    slot, _cfg = _keys_slot(params)
    if slot is None:
        return _err(rid, _KEYS_NOT_FOUND, "No such key")
    return _ok(rid, challenge(_keys_ctx().home, slot.id))


@method("keys.set")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from agent.credential_write import set_key
    value = params.get("value")
    return _keys_write(rid, params, lambda ctx, slot: set_key(ctx, slot, value if isinstance(value, str) else ""),
                       nonce=True)


@method("keys.restore_previous")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from agent.credential_write import restore_previous
    return _keys_write(rid, params, restore_previous, nonce=True)


@method("keys.remove")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from agent.credential_write import remove_key
    return _keys_write(rid, params, remove_key, nonce=False)


@method("keys.move_to_1password")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from agent.credential_write import move_to_1password
    return _keys_write(rid, params, move_to_1password, nonce=True)


@method("keys.sign_in")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from agent.credential_sign_in import SignInRefused, start_sign_in
    slot, cfg = _keys_slot(params)
    if slot is None:
        return _err(rid, _KEYS_NOT_FOUND, "No such key")
    keys_cfg = cfg.get("keys")
    callback_base = keys_cfg.get("oauth_callback_base") if isinstance(keys_cfg, dict) else None
    try:
        return _ok(rid, start_sign_in(slot, _keys_ctx().home, callback_base))
    except SignInRefused as e:
        code = _KEYS_NOT_FOUND if e.reason == "not_found" else _KEYS_REFUSED
        return _err(rid, code, e.message, data={"reason": e.reason})
    except Exception as e:  # health: allow BLE001 -- RPC boundary: the error class only, never a provider message
        return _err(rid, _KEYS_ERR, f"Could not start the sign-in ({type(e).__name__})",
                    data={"reason": "sign_in_failed"})


def register(server) -> None:
    bind_module(globals(), server, skip=("_",))
    # keys.test, the writes and sign_in make network calls (Connect, MCP reconnect, probe, OAuth
    # discovery): keep them off the reader.
    server._LONG_HANDLERS = server._LONG_HANDLERS | {
        "keys.test", "keys.set", "keys.restore_previous", "keys.remove", "keys.move_to_1password",
        "keys.sign_in"}
