"""Credential-slot writes (spec keys-settings D4, D5, D6, D8; tasks 2.2, 2.3).

Order of a save (D4): write the 1Password item, then the mapping in config, then re-resolve that
one name in the running gateway and reconnect only its owner, then test. A step that fails undoes
the earlier ones: a new item that could not be mapped is deleted, an updated item gets its previous
value back.

Only items Hermes created are updated in place. A slot mapped to any other item gets a new hermes
item and is remapped to it; the old item is never touched, and ``keys.restore_previous`` maps back
to it.

Confirmation (D6): ``keys.set``, ``keys.restore_previous`` and ``keys.move_to_1password`` need a
one-time nonce from :func:`challenge`, bound to the slot, valid for 60 seconds. The client asks for
it only after a strong biometric, so the nonce is the proof.

Write-only (D5): a value is held only for the duration of the write, never logged and never put in
a result or an error message. Results carry the slot (``last4`` at most).
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

NONCE_TTL = 60.0
RESTORE_WINDOW = 600.0
_NONCE_KEEP = 600.0  # how long a spent or expired nonce is remembered (to say "expired" rather than "invalid")
_GEMINI_MAPPING = "providers.gemini.key_ref"


class KeyWriteRefused(Exception):
    """A refusal the client shows. ``reason`` is the contract's ``data.reason``; ``message`` never
    carries a value."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass
class WriteContext:
    """What a write needs from the gateway: the profile home, the raw config, and the config-save
    path for one dotted key (``None`` unsets it)."""

    home: Path
    load_cfg: Callable[[], dict]
    write_mapping: Callable[[str, Optional[str]], None]


# ── nonces ────────────────────────────────────────────────────────────────────────────────────

_lock = threading.Lock()
_nonces: dict[str, tuple[str, str, float, bool]] = {}  # nonce -> (home, slot id, expires_at, spent)
# (home, slot id) -> (mapping ref after the replace, replaced_at, mapping ref before it when the replace
# remapped away from an item Hermes did not create, else None)
_replaced: dict[tuple[str, str], tuple[str, float, Optional[str]]] = {}


def challenge(home: Path, slot_id: str) -> dict[str, Any]:
    now = time.time()
    nonce = secrets.token_urlsafe(24)
    with _lock:
        for key in [k for k, v in _nonces.items() if v[2] + _NONCE_KEEP < now]:
            del _nonces[key]
        _nonces[nonce] = (str(home), slot_id, now + NONCE_TTL, False)
    return {"nonce": nonce, "expires_at": now + NONCE_TTL}


def consume(home: Path, slot_id: str, nonce: Any) -> None:
    """Spend ``nonce`` for this slot or refuse. A nonce is spent by its first use, whatever follows."""
    with _lock:
        entry = _nonces.get(str(nonce or ""))
        if entry is None or entry[3]:
            raise KeyWriteRefused("nonce_invalid", "Confirmation is not valid; confirm again")
        _nonces[str(nonce)] = (*entry[:3], True)
    if (entry[0], entry[1]) != (str(home), slot_id):
        raise KeyWriteRefused("nonce_invalid", "Confirmation is not valid; confirm again")
    if time.time() > entry[2]:
        raise KeyWriteRefused("nonce_expired", "Confirmation expired; confirm again")


def clear_state() -> None:
    """Tests: forget nonces and restore windows."""
    with _lock:
        _nonces.clear()
        _replaced.clear()


# ── mapping and Connect ───────────────────────────────────────────────────────────────────────

def _op_cfg(cfg: dict) -> dict:
    secrets_cfg = cfg.get("secrets") if isinstance(cfg.get("secrets"), dict) else {}
    op = secrets_cfg.get("onepassword") if isinstance(secrets_cfg.get("onepassword"), dict) else {}
    return op


def mapping_path(slot) -> str:
    from agent.credential_slots import GEMINI_SLOT_ID
    return _GEMINI_MAPPING if slot.id == GEMINI_SLOT_ID else f"secrets.onepassword.env.{slot.id}"


def current_ref(slot, cfg: dict) -> Optional[str]:
    from agent.credential_slots import GEMINI_SLOT_ID
    from agent.onepassword_connect import is_reference
    if slot.id == GEMINI_SLOT_ID:
        from agent import gemini_route
        ref = gemini_route.settings(cfg)["key_ref"]
    else:
        env = _op_cfg(cfg).get("env") if isinstance(_op_cfg(cfg).get("env"), dict) else {}
        ref = env.get(slot.id)
    return str(ref).strip() if is_reference(ref) else None


def _vault(cfg: dict, ref: Optional[str]) -> str:
    """The vault of the slot's own mapping, else the one vault ``secrets.onepassword.env`` uses."""
    from agent.onepassword_connect import is_reference, parse_reference
    if ref:
        return parse_reference(ref)[0]
    env = _op_cfg(cfg).get("env") if isinstance(_op_cfg(cfg).get("env"), dict) else {}
    vaults = {parse_reference(r)[0] for r in env.values() if is_reference(r)}
    if len(vaults) != 1:
        raise KeyWriteRefused("write_failed", "No single 1Password vault is configured in secrets.onepassword.env")
    return vaults.pop()


def _writer(cfg: dict, ref: Optional[str]):
    """Seam for tests: the item writer for the configured Connect server and vault."""
    from agent.onepassword_connect import ConnectClient, ConnectError, read_token_file
    from agent.onepassword_writer import ItemWriter
    from agent.secret_sources.onepassword import connect_host, connect_token_file
    op = _op_cfg(cfg)
    if not op.get("enabled") or not connect_token_file(op):
        raise KeyWriteRefused("write_failed", "1Password Connect is not configured (secrets.onepassword)")
    try:
        client = ConnectClient(connect_host(op), read_token_file(connect_token_file(op)))
    except ConnectError as exc:
        raise KeyWriteRefused("write_failed", f"1Password Connect: {exc}") from None
    return ItemWriter(client, _vault(cfg, ref))


def _connect_failed(exc: Exception) -> KeyWriteRefused:
    from agent.onepassword_writer import NotHermesItem
    if isinstance(exc, NotHermesItem):
        return KeyWriteRefused("not_hermes_item", str(exc))
    if isinstance(exc, KeyWriteRefused):
        return exc
    return KeyWriteRefused("write_failed", f"Could not save the key ({_describe(exc)}); nothing was changed")


def _describe(exc: Exception) -> str:
    from agent.onepassword_connect import ConnectError
    return str(exc) if isinstance(exc, ConnectError) else type(exc).__name__


def _log_detail(exc: Exception) -> str:
    """For logs: the exception class, plus a ConnectError's kind and HTTP status. Never a message
    (a message is safe by design, but logs carry only what cannot hold a value)."""
    from agent.onepassword_connect import ConnectError
    parts = [type(exc).__name__]
    if isinstance(exc, ConnectError):
        parts.append(f"kind={exc.kind}")
        if isinstance(exc.status, int):
            parts.append(f"status={exc.status}")
    elif isinstance(exc, KeyWriteRefused):
        parts.append(f"reason={exc.reason}")
    return " ".join(parts)


def _create_or_reuse(writer, slot, value: str, current: Optional[str]) -> str:
    """A hermes item holding ``value`` for the slot: one an earlier failed write left behind (not
    the item ``current`` maps to) is reused, else a new one is created."""
    existing = writer.find_hermes_item(slot.id, exclude_ref=current)
    if existing is None:
        return writer.create(slot.id, value)
    writer.reuse(existing, slot.id, value)
    logger.info("keys: reusing an unmapped hermes item for %s", slot.id)
    return existing


# ── applying one name ─────────────────────────────────────────────────────────────────────────

def _apply(ctx: WriteContext, slot, value: Optional[str]) -> None:
    """Re-resolve one name in the running gateway (``value`` None: no 1Password value any more),
    restart the owner's history, and reconnect only its owner."""
    from agent import credential_status
    from agent.credential_slots import GEMINI_SLOT_ID
    if slot.id == GEMINI_SLOT_ID:
        from agent import gemini_route
        gemini_route.clear_keys(gemini_route._home_id())
    else:
        from hermes_cli.env_loader import publish_source_value
        publish_source_value(ctx.home, slot.id, value)
        _refresh_bound_scope(ctx.home, slot.id)
    for owner in slot.owners:
        credential_status.reset(owner, home=ctx.home)
        if owner.startswith("mcp_server:"):
            _reconnect_mcp(owner.split(":", 1)[1])


def _refresh_bound_scope(home: Path, name: str) -> None:
    """The request's installed secret scope is a snapshot: give it this one name's new value."""
    from agent.secret_scope import _is_process_home, build_profile_secret_scope, current_secret_scope
    scope = current_secret_scope()
    if not isinstance(scope, dict):
        return
    if _is_process_home(home):
        from tui_gateway.launch_profile_policy import launch_secret_scope
        fresh = launch_secret_scope(home)
    else:
        fresh = build_profile_secret_scope(home)
    if fresh.get(name):
        scope[name] = fresh[name]
    else:
        scope.pop(name, None)


def _reconnect_mcp(server: str) -> None:
    """Seam for tests: reconnect one MCP server whose launch inputs changed, or connect it when it
    was down (a missing key)."""
    try:
        from tools import mcp_tool_discovery as discovery
        if discovery.restart_mcp_servers_with_new_inputs({server}):
            return
        status = {s["name"]: s for s in discovery.get_mcp_status()}.get(server) or {}
        if status and not status.get("connected") and not status.get("disabled"):
            discovery._clear_connect_failure(server)
            discovery.discover_mcp_tools()
    except Exception as exc:  # health: allow BLE001 -- the key is saved; a reconnect failure shows in the test outcome
        logger.warning("keys: reconnecting MCP server %r failed (%s)", server, type(exc).__name__)


def _test(ctx: WriteContext, slot) -> str:
    """``working`` | ``failing`` | ``set_untested`` (no conclusive test call)."""
    from agent.credential_probe import test_slot
    try:
        outcome = test_slot(slot, dict(ctx.load_cfg() or {}), ctx.home, source="1password")["outcome"]
    except Exception as exc:  # health: allow BLE001 -- an untestable owner leaves the key untested, never unsaved
        logger.info("keys: test after write did not run (%s)", type(exc).__name__)
        return "set_untested"
    return outcome if outcome in ("working", "failing") else "set_untested"


def _describe_slot(ctx: WriteContext, slot) -> dict[str, Any]:
    from agent.credential_slots import describe
    return describe(slot, dict(ctx.load_cfg() or {}), ctx.home)


# ── the writes ────────────────────────────────────────────────────────────────────────────────

def _require_key(slot) -> None:
    if slot.kind != "key":
        raise KeyWriteRefused("not_a_key", "A sign-in has no key to set; use Sign in")


def set_key(ctx: WriteContext, slot, value: str) -> dict[str, Any]:
    """Add or replace the slot's key (``keys.set``). ``{slot, outcome}``."""
    _require_key(slot)
    if not isinstance(value, str) or not value.strip():
        raise KeyWriteRefused("write_failed", "The key is empty; nothing was changed")
    value = value.strip()
    cfg = dict(ctx.load_cfg() or {})
    ref = current_ref(slot, cfg)
    path = mapping_path(slot)
    remapped_from = None
    try:
        from agent.onepassword_writer import is_hermes_item
        writer = _writer(cfg, ref)
        item_id = writer.item_id_for(ref) if ref else None
        if item_id is not None and is_hermes_item(writer.get(item_id)):
            writer.update(item_id, value)
            created = False
        else:
            # No item, or one Hermes did not create: a new hermes item, remapped; the old one is
            # never touched (its reference is kept for keys.restore_previous).
            remapped_from = ref if item_id is not None else None
            item_id = _create_or_reuse(writer, slot, value, ref)
            created = True
    except Exception as exc:  # health: allow BLE001 -- every Connect failure is a refusal; nothing was written
        logger.warning("keys: set for %s failed at write (%s)", slot.id, _log_detail(exc))
        raise _connect_failed(exc) from None
    value = None  # held only for the write (D5)
    new_ref = writer.reference(item_id)
    step = "write_mapping"
    try:
        if created:
            ctx.write_mapping(path, new_ref)
        step = "read"
        resolved = writer.read_after_write(item_id)
        step = "apply"
        _apply(ctx, slot, resolved)
        resolved = None
    except Exception as exc:  # health: allow BLE001 -- roll back whatever was written, then refuse
        logger.warning("keys: set for %s failed at %s (%s); rolling back", slot.id, step, _log_detail(exc))
        _roll_back(ctx, slot, writer, item_id, created=created, path=path, old_ref=ref)
        raise KeyWriteRefused("write_failed", f"Could not apply the key ({_describe(exc)}); it was rolled back") from None
    key = (str(ctx.home), slot.id)
    with _lock:
        if created and remapped_from is None:
            _replaced.pop(key, None)
        else:
            _replaced[key] = (new_ref, time.time(), remapped_from)
    outcome = _test(ctx, slot)
    return {"slot": _describe_slot(ctx, slot), "outcome": outcome}


def _roll_back(ctx: WriteContext, slot, writer, item_id: str, *, created: bool, path: str,
               old_ref: Optional[str]) -> None:
    step = "restore_mapping" if created else "restore_previous"
    try:
        if created:
            current = current_ref(slot, dict(ctx.load_cfg() or {}))
            if current != old_ref:
                ctx.write_mapping(path, old_ref)
            step = "delete"
            writer.delete_new(item_id)
        else:
            writer.restore_previous(item_id)
    except Exception as exc:  # health: allow BLE001 -- best effort; the refusal already says the write failed
        logger.warning("keys: rollback for %s incomplete at %s (%s)", slot.id, step, _log_detail(exc))


def restore_previous(ctx: WriteContext, slot) -> dict[str, Any]:
    """Put back the value a ``keys.set`` replaced within the last 10 minutes. ``{slot, outcome}``."""
    _require_key(slot)
    key = (str(ctx.home), slot.id)
    cfg = dict(ctx.load_cfg() or {})
    ref = current_ref(slot, cfg)
    with _lock:
        entry = _replaced.get(key)
    if entry is None or time.time() - entry[1] > RESTORE_WINDOW or ref != entry[0]:
        raise KeyWriteRefused("nothing_to_restore", "There is no previous key to restore")
    if entry[2] is not None:
        return _restore_mapping(ctx, slot, key, new_ref=ref, old_ref=entry[2])
    try:
        writer = _writer(cfg, ref)
        item_id = writer.item_id_for(ref)
        if item_id is None or not writer.has_previous(item_id):
            raise KeyWriteRefused("nothing_to_restore", "There is no previous key to restore")
        writer.restore_previous(item_id)
        _apply(ctx, slot, writer.read(item_id))
    except Exception as exc:  # health: allow BLE001 -- refusal with the error class, never a value
        raise _connect_failed(exc) from None
    with _lock:
        _replaced.pop(key, None)
    outcome = _test(ctx, slot)
    return {"slot": _describe_slot(ctx, slot), "outcome": outcome}


def _restore_mapping(ctx: WriteContext, slot, key, *, new_ref: str, old_ref: str) -> dict[str, Any]:
    """Undo a replace that remapped away from an item Hermes did not create: map the slot back to
    that item (no value handled here), re-resolve, and delete the new hermes item only once the
    mapping is back."""
    cfg = dict(ctx.load_cfg() or {})
    try:
        writer = _writer(cfg, new_ref)
    except Exception as exc:  # health: allow BLE001 -- nothing changed yet
        raise _connect_failed(exc) from None
    try:
        ctx.write_mapping(mapping_path(slot), old_ref)
    except Exception as exc:  # health: allow BLE001 -- the new item stays mapped; nothing changed
        raise KeyWriteRefused("write_failed", f"Could not restore the previous key ({type(exc).__name__})") from None
    with _lock:
        _replaced.pop(key, None)
    failure = None
    try:
        _apply(ctx, slot, writer._client.read(old_ref))
    except Exception as exc:  # health: allow BLE001 -- reported below, after the cleanup
        failure = exc
    try:
        new_id = writer.item_id_for(new_ref)
        if new_id is not None:
            writer.delete(new_id)
    except Exception as exc:  # health: allow BLE001 -- the mapping is back; a leftover item is harmless
        logger.warning("keys: could not delete the replaced item for %s (%s)", slot.id, type(exc).__name__)
    if failure is not None:
        raise KeyWriteRefused("write_failed", f"The previous key is mapped again but could not be applied "
                                              f"({_describe(failure)})")
    outcome = _test(ctx, slot)
    return {"slot": _describe_slot(ctx, slot), "outcome": outcome}


def remove_key(ctx: WriteContext, slot) -> dict[str, Any]:
    """Unmap the slot and keep the vault item (Resolved Q2); the owner reconnects without it."""
    _require_key(slot)
    cfg = dict(ctx.load_cfg() or {})
    if current_ref(slot, cfg) is not None:
        from agent.credential_slots import GEMINI_SLOT_ID
        try:
            # Gemini's key_ref falls back to a default reference when absent: unmap with "".
            ctx.write_mapping(mapping_path(slot), "" if slot.id == GEMINI_SLOT_ID else None)
        except Exception as exc:  # health: allow BLE001 -- refusal with the error class
            raise KeyWriteRefused("write_failed", f"Could not remove the key ({type(exc).__name__})") from None
        _apply(ctx, slot, None)
    with _lock:
        _replaced.pop((str(ctx.home), slot.id), None)
    return {"slot": _describe_slot(ctx, slot)}


def move_to_1password(ctx: WriteContext, slot) -> dict[str, Any]:
    """Copy a ``.env`` key into a new item, map it, check the owner, and only then remove the
    ``.env`` line (D8). A failed check removes the mapping and keeps the line. ``{slot, outcome,
    message}``."""
    from agent.secret_scope import load_env_file
    _require_key(slot)
    if _describe_slot(ctx, slot).get("source") != "dotenv":
        raise KeyWriteRefused("not_in_dotenv", "This key is not set in .env")
    value = load_env_file(ctx.home / ".env").get(slot.id)
    if not value:
        raise KeyWriteRefused("not_in_dotenv", "This key is not set in the .env file")
    cfg = dict(ctx.load_cfg() or {})
    old_ref = current_ref(slot, cfg)
    path = mapping_path(slot)
    try:
        writer = _writer(cfg, None)
        item_id = _create_or_reuse(writer, slot, value, old_ref)
    except Exception as exc:  # health: allow BLE001 -- nothing was written
        logger.warning("keys: move for %s failed at write (%s)", slot.id, _log_detail(exc))
        raise _connect_failed(exc) from None
    value = None
    step = "write_mapping"
    try:
        ctx.write_mapping(path, writer.reference(item_id))
        step = "read"
        resolved = writer.read_after_write(item_id)
        step = "apply"
        _apply(ctx, slot, resolved)
        resolved = None
    except Exception as exc:  # health: allow BLE001 -- roll back, keep .env
        logger.warning("keys: move for %s failed at %s (%s); rolling back", slot.id, step, _log_detail(exc))
        _roll_back(ctx, slot, writer, item_id, created=True, path=path, old_ref=old_ref)
        _apply(ctx, slot, None)
        raise KeyWriteRefused("write_failed", f"Could not move the key ({_describe(exc)}); .env is unchanged") from None
    if _test(ctx, slot) != "working":
        _roll_back(ctx, slot, writer, item_id, created=True, path=path, old_ref=old_ref)
        _apply(ctx, slot, None)
        return {"slot": _describe_slot(ctx, slot), "outcome": "undone",
                "message": f"{slot.owner} did not work with the key from 1Password, so the move was undone; "
                           "the key is still in .env"}
    _remove_dotenv_line(ctx, slot)
    return {"slot": _describe_slot(ctx, slot), "outcome": "moved",
            "message": f"{slot.display_name} is now stored in 1Password and removed from .env"}


def _remove_dotenv_line(ctx: WriteContext, slot) -> None:
    """Drop the ``.env`` line, then put the 1Password value back where ``remove_env_value`` cleared
    the process mirror."""
    from hermes_cli.config import remove_env_value
    from hermes_cli.env_loader import get_secret_source_values, publish_source_value
    remove_env_value(slot.id)
    held = get_secret_source_values(ctx.home).get(slot.id)
    if held:
        publish_source_value(ctx.home, slot.id, held)
        _refresh_bound_scope(ctx.home, slot.id)
