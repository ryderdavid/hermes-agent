"""Credential slots (keys-settings D2): every key or sign-in a configured MCP server, provider or
plugin needs, derived from configuration Hermes already reads, with status (D3) and source.

Derivation:
- a URL MCP server's ``headers`` referencing ``${NAME}`` (or ``${env:NAME}``) -> slot ``NAME``, kind ``key``;
- a stdio MCP server's ``env`` entries that look like credentials (a ``${NAME}`` reference, or an
  empty value inheriting ``NAME``) -> slot per name, kind ``key``;
- an MCP server with ``auth: oauth`` -> slot ``oauth:<server>``, kind ``sign_in``;
- provider keys Hermes knows: the Gemini route's 1Password reference (``gemini.key_ref``), the
  configured TTS/STT provider's key, and the main model provider's API key;
- plugins add slots with ``ctx.register_credential_slot(NAME, ...)``.

Never returns a value (D5): a slot carries ``last4`` only, and only for keys of 12 or more
characters (four characters of a short key give away too much of it).
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_REF = re.compile(r"\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}")
_CREDENTIAL_NAME = re.compile(r"(_API_KEY|_KEY|_TOKEN|_SECRET|_PASSWORD|_PAT)$|^(API_KEY|TOKEN|SECRET)$", re.IGNORECASE)
_MIN_LAST4_LENGTH = 12
GEMINI_SLOT_ID = "gemini.key_ref"

# TTS/STT providers with a remote key: provider -> (env var, display name).
_AUDIO_KEYS = {
    "elevenlabs": ("ELEVENLABS_API_KEY", "ElevenLabs"),
    "openai": ("OPENAI_API_KEY", "OpenAI"),
    "groq": ("GROQ_API_KEY", "Groq"),
}


@dataclass
class Slot:
    id: str
    display_name: str
    owner: str
    owner_kind: str  # mcp_server | provider | plugin
    kind: str  # key | sign_in
    owners: list[str] = field(default_factory=list)  # status owner refs ("mcp_server:fastmail")


# ── plugin-declared slots ─────────────────────────────────────────────────────────────────────

_plugin_slots: dict[str, Slot] = {}
_plugin_lock = threading.Lock()


def register_plugin_slot(plugin_id: str, name: str, *, display_name: Optional[str] = None) -> Callable[[], None]:
    """Declare that plugin ``plugin_id`` needs the key in env var ``name``. Returns the release
    callable the plugin loader runs on unload."""
    name = str(name or "").strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError(f"credential slot name must be an environment variable name, got {name!r}")
    slot = Slot(id=name, display_name=display_name or f"{_title(plugin_id)} key", owner=plugin_id,
                owner_kind="plugin", kind="key", owners=[f"plugin:{plugin_id}"])
    with _plugin_lock:
        _plugin_slots[name] = slot

    def release() -> None:
        with _plugin_lock:
            if _plugin_slots.get(name) is slot:
                del _plugin_slots[name]
    return release


# ── derivation ────────────────────────────────────────────────────────────────────────────────

def _title(name: str) -> str:
    words = re.split(r"[-_\s]+", str(name).strip())
    return " ".join(w[:1].upper() + w[1:] for w in words if w) or str(name)


def _refs(value: Any) -> list[str]:
    if isinstance(value, str):
        return _REF.findall(value)
    if isinstance(value, dict):
        return [r for v in value.values() for r in _refs(v)]
    if isinstance(value, list):
        return [r for v in value for r in _refs(v)]
    return []


def _mcp_slots(servers: dict) -> list[Slot]:
    slots: list[Slot] = []
    for server, cfg in servers.items():
        if not isinstance(cfg, dict) or cfg.get("enabled", True) is False:
            continue
        owner_ref = f"mcp_server:{server}"
        names: list[str] = []
        if str(cfg.get("auth") or "").strip().lower() == "oauth":
            slots.append(Slot(id=f"oauth:{server}", display_name=f"{_title(server)} sign-in", owner=str(server),
                              owner_kind="mcp_server", kind="sign_in", owners=[owner_ref]))
        if cfg.get("url"):
            names += _refs(cfg.get("headers") or {})
        else:
            env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
            for key, value in env.items():
                refs = _refs(value)
                if refs:
                    names += [r for r in refs if _CREDENTIAL_NAME.search(r) or _CREDENTIAL_NAME.search(str(key))]
                elif (value is None or value == "") and _CREDENTIAL_NAME.search(str(key)):
                    names.append(str(key))
        names = list(dict.fromkeys(names))
        for name in names:
            label = f"{_title(server)} key" if len(names) == 1 else f"{_title(server)} key ({name})"
            slots.append(Slot(id=name, display_name=label, owner=str(server), owner_kind="mcp_server",
                              kind="key", owners=[owner_ref]))
    return slots


def _provider_slots(cfg: dict) -> list[Slot]:
    from agent import gemini_route
    slots: list[Slot] = []
    if gemini_route.settings(cfg)["enabled"]:
        slots.append(Slot(id=GEMINI_SLOT_ID, display_name="Gemini API key", owner="gemini",
                          owner_kind="provider", kind="key", owners=["provider:gemini"]))
    for section in ("tts", "stt"):
        block = cfg.get(section) if isinstance(cfg.get(section), dict) else {}
        provider = str(block.get("provider") or "").strip().lower()
        if provider in _AUDIO_KEYS:
            name, label = _AUDIO_KEYS[provider]
            slots.append(Slot(id=name, display_name=f"{label} key", owner=provider, owner_kind="provider",
                              kind="key", owners=[f"provider:{provider}"]))
    model = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    provider = str(model.get("provider") or "").strip().lower()
    if provider:
        try:
            from hermes_cli.auth import PROVIDER_REGISTRY
            pconf = PROVIDER_REGISTRY.get(provider)
        except Exception:  # health: allow BLE001 -- plugin providers load here; a broken one must not hide the other slots
            logger.debug("credential slots: provider registry unavailable", exc_info=True)
            pconf = None
        if pconf is not None and getattr(pconf, "auth_type", "") == "api_key" and pconf.api_key_env_vars:
            slots.append(Slot(id=pconf.api_key_env_vars[0], display_name=f"{pconf.name} key", owner=provider,
                              owner_kind="provider", kind="key", owners=[f"provider:{provider}"]))
    return slots


def derive_slots(cfg: dict) -> list[Slot]:
    """Every slot the configuration ``cfg`` implies, merged by id (a key two owners share is one slot
    whose status reflects both). Order: MCP servers, providers, plugins."""
    servers = cfg.get("mcp_servers") if isinstance(cfg.get("mcp_servers"), dict) else {}
    with _plugin_lock:
        plugin = list(_plugin_slots.values())
    merged: dict[str, Slot] = {}
    for slot in _mcp_slots(servers) + _provider_slots(cfg) + plugin:
        if slot.id in merged:
            merged[slot.id].owners += [o for o in slot.owners if o not in merged[slot.id].owners]
        else:
            merged[slot.id] = Slot(**{**slot.__dict__, "owners": list(slot.owners)})
    return list(merged.values())


# ── values: source and last four, never the value itself ──────────────────────────────────────

def _onepassword_mapped(cfg: dict) -> set[str]:
    secrets = cfg.get("secrets") if isinstance(cfg.get("secrets"), dict) else {}
    op_cfg = secrets.get("onepassword") if isinstance(secrets.get("onepassword"), dict) else {}
    env = op_cfg.get("env") if isinstance(op_cfg.get("env"), dict) else {}
    return {n for n in env if isinstance(n, str)} if op_cfg.get("enabled") else set()


class _Values:
    """Looks a name up in 1Password-resolved values, ``.env`` and the profile's secret scope."""

    def __init__(self, cfg: dict, home: Path):
        from agent.secret_scope import load_env_file
        from hermes_cli.env_loader import get_secret_source_values, onepassword_env_names
        self.mapped = _onepassword_mapped(cfg)
        self.external = get_secret_source_values(home)
        self.op_supplied = set(onepassword_env_names())
        self.dotenv = load_env_file(home / ".env")

    def source_and_last4(self, name: str) -> tuple[str, Optional[str]]:
        value = self.external.get(name) if name in self.mapped else None
        if value:
            return "1password", last4(value)
        process = _process_value(name)
        if process and name in self.mapped and name in self.op_supplied and process != self.dotenv.get(name):
            return "1password", last4(process)
        if self.dotenv.get(name):
            return "dotenv", last4(self.dotenv[name])
        if process:
            # Set in the process environment (shell or service manager): no file to point at; the
            # nearest of the three sources the spec names.
            return "dotenv", last4(process)
        return "missing", None


def _process_value(name: str) -> Optional[str]:
    from agent.secret_scope import UnscopedSecretError, get_secret
    try:
        value = get_secret(name, None)
    except UnscopedSecretError:  # multiplexed with no profile scope bound: fail closed
        return None
    return str(value) if value else None


def last4(value: Optional[str]) -> Optional[str]:
    text = (value or "").strip()
    return text[-4:] if len(text) >= _MIN_LAST4_LENGTH else None


def _gemini_source_and_last4(cfg: dict) -> tuple[str, Optional[str]]:
    from agent import gemini_route
    if not gemini_route.settings(cfg)["key_ref"]:
        return "missing", None
    with gemini_route._keys_lock:
        held = [v for (home, _ref), v in gemini_route._keys.items() if home == gemini_route._home_id()]
    return "1password", last4(held[0]) if held else None


def _oauth_signed_in(server: str, home: Path) -> bool:
    from tools.mcp_oauth import HermesTokenStorage
    return HermesTokenStorage(server, hermes_home=home).has_cached_tokens()


def _status(slot: Slot, source: Optional[str], home: Path) -> tuple[str, dict[str, Any]]:
    from agent import credential_status
    recs = [credential_status.get(o, home=home) for o in slot.owners]
    recs = [r for r in recs if r]
    merged: dict[str, Any] = {
        "last_used": max((r["last_used"] for r in recs if r.get("last_used")), default=None),
        "last_checked": max((r["last_checked"] for r in recs if r.get("last_checked")), default=None),
        "last_error_class": next((r.get("error_class") for r in recs if r.get("ok") is False), None),
    }
    failed = any(r.get("ok") is False for r in recs)
    succeeded = any(r.get("ok") is True for r in recs)
    if slot.kind == "sign_in":
        if failed or not _oauth_signed_in(slot.owner, home):
            return "needs_sign_in", merged
        return ("working" if succeeded else "set_untested"), merged
    if source == "missing":
        return "missing", merged
    if slot.id == GEMINI_SLOT_ID and not recs:
        from agent import gemini_route
        state = gemini_route.key_state()
        if state == "refused":
            return "failing", {**merged, "last_error_class": "provider_auth"}
        if state == "works":
            return "working", merged
    if failed:
        return "failing", merged
    return ("working" if succeeded else "set_untested"), merged


def describe(slot: Slot, cfg: dict, home: Path, values: Optional[_Values] = None) -> dict[str, Any]:
    """The wire view of one slot (``KeySlot`` in tui_gateway/contracts/keys.py). No value."""
    if slot.kind == "sign_in":
        source, tail = None, None  # no key: the OAuth token lives in mcp-tokens/
    elif slot.id == GEMINI_SLOT_ID:
        source, tail = _gemini_source_and_last4(cfg)
    else:
        source, tail = (values or _Values(cfg, home)).source_and_last4(slot.id)
    status, times = _status(slot, source, home)
    return {
        "id": slot.id, "display_name": slot.display_name, "owner": slot.owner, "owner_kind": slot.owner_kind,
        "kind": slot.kind, "status": status, "last4": tail, "source": source,
        "last_used": times["last_used"], "last_checked": times["last_checked"],
        "last_error_class": times["last_error_class"],
    }


def list_slots(cfg: dict, home: Path) -> list[dict[str, Any]]:
    values = _Values(cfg, home)
    return [describe(s, cfg, home, values) for s in derive_slots(cfg)]


def find_slot(cfg: dict, slot_id: str) -> Optional[Slot]:
    return next((s for s in derive_slots(cfg) if s.id == slot_id), None)
