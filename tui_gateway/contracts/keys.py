"""Credential slots (``methods_keys.py``, spec keys-settings D2/D3/D5): every key or sign-in a
configured MCP server, provider or plugin needs, its status and where its value comes from.

Write-only on the wire: no result carries a key value. A key slot carries ``last4`` at most
(null for keys shorter than 12 characters).
"""

from __future__ import annotations

from pydantic import Field

from .base import Result, WireEnum
from .common import ProfileParams
from .registry import method


class KeySlotKind(WireEnum):
    key = "key"
    sign_in = "sign_in"


class KeySlotOwnerKind(WireEnum):
    mcp_server = "mcp_server"
    provider = "provider"
    plugin = "plugin"


class KeySlotStatus(WireEnum):
    working = "working"
    failing = "failing"
    missing = "missing"
    needs_sign_in = "needs_sign_in"
    set_untested = "set_untested"


class KeySlotSource(WireEnum):
    onepassword = "1password"
    dotenv = "dotenv"
    missing = "missing"


class KeyTestOutcome(WireEnum):
    working = "working"
    failing = "failing"
    unreachable = "unreachable"
    needs_sign_in = "needs_sign_in"
    missing = "missing"
    unsupported = "unsupported"


class KeySlot(Result):
    """One credential slot. Times are Unix seconds. ``source`` is null for a sign-in slot (its OAuth
    token is not a key). ``last_error_class`` is ``http_401``, ``http_403``, ``provider_auth`` or
    ``oauth``, never an error body."""

    id: str
    display_name: str
    owner: str
    owner_kind: KeySlotOwnerKind
    kind: KeySlotKind
    status: KeySlotStatus
    last4: str | None = None
    source: KeySlotSource | None = None
    last_used: float | None = None
    last_checked: float | None = None
    last_error_class: str | None = None


class KeysListResult(Result):
    slots: list[KeySlot]


class KeysGetParams(ProfileParams):
    id: str = Field(min_length=1)


class KeysGetResult(Result):
    slot: KeySlot


class KeysTestResult(Result):
    """``slot`` is the slot after the test; ``message`` is plain text without any value."""

    outcome: KeyTestOutcome
    message: str
    slot: KeySlot


class KeysChallengeResult(Result):
    """A one-time confirmation nonce for one slot, valid until ``expires_at`` (Unix seconds, 60 s)."""

    nonce: str
    expires_at: float


class KeysSetParams(KeysGetParams):
    """``value`` is the key; it is never logged or returned."""

    value: str = Field(min_length=1)
    nonce: str = Field(min_length=1)


class KeysNonceParams(KeysGetParams):
    nonce: str = Field(min_length=1)


class KeyWriteOutcome(WireEnum):
    working = "working"
    failing = "failing"
    set_untested = "set_untested"


class KeysWriteResult(Result):
    """The slot after the write and what the test after it showed (``set_untested``: no conclusive test)."""

    slot: KeySlot
    outcome: KeyWriteOutcome


class KeysRemoveResult(Result):
    slot: KeySlot


class KeyMoveOutcome(WireEnum):
    moved = "moved"
    undone = "undone"


class KeysMoveResult(Result):
    """``undone``: the owner failed its check with the 1Password value, so the mapping was removed and
    the ``.env`` line kept. ``message`` is plain text without any value."""

    slot: KeySlot
    outcome: KeyMoveOutcome
    message: str


class KeysSignInResult(Result):
    """``url`` (http/https) is the authorization page to open in a browser; the existing MCP OAuth
    callback finishes the exchange and the owner's status follows, so re-read ``keys.get``. ``slot``
    is the slot after sign-in, only when it completed without a browser step."""

    slot: KeySlot | None = None
    url: str | None = None


method("keys.list", params=ProfileParams, result=KeysListResult,
       doc="Every credential slot (keys and sign-ins) with status, source and last four characters; never a value.")
method("keys.get", params=KeysGetParams, result=KeysGetResult,
       doc="One credential slot by id; never a value.")
method("keys.test", params=KeysGetParams, result=KeysTestResult,
       doc="Make the cheapest real call for the slot's owner, record the status and return the slot; never a value.")
method("keys.challenge", params=KeysGetParams, result=KeysChallengeResult,
       doc="A one-time nonce (60 s) proving a fresh confirmation for one slot's next write.")
method("keys.set", params=KeysSetParams, result=KeysWriteResult,
       doc="Add or replace a key in 1Password, map it, apply it to its owner and test it. A slot mapped to "
           "an item Hermes did not create is remapped to a new hermes item; the old item is untouched. "
           "Errors carry data.reason: nonce_invalid, nonce_expired, write_failed (rolled back), not_hermes_item.")
method("keys.restore_previous", params=KeysNonceParams, result=KeysWriteResult,
       doc="Within 10 minutes of a keys.set that replaced a value, put the previous value back (or map "
           "the slot back to the item it was remapped away from). "
           "data.reason nothing_to_restore when there is none.")
method("keys.remove", params=KeysGetParams, result=KeysRemoveResult,
       doc="Unmap the slot and keep the vault item; its owner reconnects without it.")
method("keys.move_to_1password", params=KeysNonceParams, result=KeysMoveResult,
       doc="Copy a .env key into 1Password, map it, check the owner, then remove the .env line; "
           "a failed check undoes the move and keeps .env.")
method("keys.sign_in", params=KeysGetParams, result=KeysSignInResult,
       doc="Start the existing MCP OAuth flow for an oauth:<server> slot and return its authorization URL "
           "without waiting for the browser; a flow already waiting is reopened. On completion the owner's "
           "status is recorded and only that server reconnects. The redirect is the gateway host's loopback "
           "listener. data.reason not_a_sign_in for a key slot; unknown id 4004.")
