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


method("keys.list", params=ProfileParams, result=KeysListResult,
       doc="Every credential slot (keys and sign-ins) with status, source and last four characters; never a value.")
method("keys.get", params=KeysGetParams, result=KeysGetResult,
       doc="One credential slot by id; never a value.")
method("keys.test", params=KeysGetParams, result=KeysTestResult,
       doc="Make the cheapest real call for the slot's owner, record the status and return the slot; never a value.")
