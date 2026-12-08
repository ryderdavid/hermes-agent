"""1Password Connect item writer for credential slots (spec keys-settings D4, task 2.1).

The Connect token can write the whole vault, so this writer only ever changes items it created:
tagged ``hermes`` and carrying a ``hermes_slot`` text field (the slot id). Any other item is refused
with :class:`NotHermesItem` before anything is sent. Creating is the only write that needs no
existing item.

Item shape: title = the slot's display name, tags ``hermes`` and the slot id, one concealed field
``credential``. Replacing a value moves the old one into a concealed ``previous_credential`` field
on the same item: Connect exposes no item history, and "Restore previous key" (design, Risks)
needs the previous value without the gateway holding it.

Values are passed through and never logged, cached or put in an error message.
"""

from __future__ import annotations

import copy
from typing import Any, Optional
from urllib.parse import quote

from agent.onepassword_connect import _CONNECT_ID, ConnectClient, ConnectError, parse_reference

HERMES_TAG = "hermes"
FIELD = "credential"
PREVIOUS_FIELD = "previous_credential"
SLOT_FIELD = "hermes_slot"


class NotHermesItem(ConnectError):
    """The item exists but this writer did not create it: nothing was changed."""

    def __init__(self) -> None:
        super().__init__("not_hermes_item", "The 1Password item was not created by Hermes; it is left unchanged")


def is_hermes_item(item: Optional[dict]) -> bool:
    if not isinstance(item, dict):
        return False
    tags = item.get("tags") if isinstance(item.get("tags"), list) else []
    return HERMES_TAG in tags and _field(item, SLOT_FIELD) is not None


def _field(item: dict, name: str) -> Optional[dict]:
    for entry in item.get("fields") or []:
        if isinstance(entry, dict) and name in (str(entry.get("id") or ""), str(entry.get("label") or "")):
            return entry
    return None


def _concealed(name: str, value: str) -> dict:
    return {"id": name, "label": name, "type": "CONCEALED", "purpose": "", "value": value}


class ItemWriter:
    """Writes to one vault. ``vault`` is a name or Connect id, resolved once."""

    def __init__(self, client: ConnectClient, vault: str):
        self._client = client
        self._vault = vault
        self._vault_id: Optional[str] = None

    @property
    def vault_id(self) -> str:
        if self._vault_id is None:
            self._vault_id, _ = self._client._find("/v1/vaults", "vault", "name", self._vault)
        return self._vault_id

    def _items(self) -> str:
        return f"/v1/vaults/{quote(self.vault_id, safe='')}/items"

    def _item_path(self, item_id: str) -> str:
        return f"{self._items()}/{quote(item_id, safe='')}"

    def reference(self, item_id: str) -> str:
        """The ``op://`` reference the mapping stores (ids, so a renamed item still resolves)."""
        return f"op://{self.vault_id}/{item_id}/{FIELD}"

    def item_id_for(self, ref: str) -> Optional[str]:
        """The id of the item ``ref`` names in this vault, or None when it no longer exists."""
        _vault, item, _field_name = parse_reference(ref)
        if _CONNECT_ID.match(item):
            return item if self.get(item) is not None else None
        try:
            item_id, _ = self._client._find(self._items(), "item", "title", item)
        except ConnectError as exc:
            if exc.kind == "not_found":
                return None
            raise
        return item_id

    def get(self, item_id: str) -> Optional[dict]:
        found = self._client.request("GET", self._item_path(item_id))
        return found if isinstance(found, dict) else None

    def _owned(self, item_id: str) -> dict:
        item = self.get(item_id)
        if item is None:
            raise ConnectError("not_found", "The 1Password item no longer exists")
        if not is_hermes_item(item):
            raise NotHermesItem()
        return item

    def create(self, slot_id: str, title: str, value: str) -> str:
        """A new hermes item holding ``value``; returns its id."""
        body = {
            "vault": {"id": self.vault_id},
            "title": title,
            "category": "API_CREDENTIAL",
            "tags": [HERMES_TAG, slot_id],
            "fields": [_concealed(FIELD, value),
                       {"id": SLOT_FIELD, "label": SLOT_FIELD, "type": "STRING", "purpose": "", "value": slot_id}],
        }
        created = self._client.request("POST", self._items(), json=body)
        if not isinstance(created, dict) or not created.get("id"):
            raise ConnectError("unreachable", "1Password Connect did not return the new item")
        return str(created["id"])

    def _put_fields(self, item: dict, credential: str, previous: Optional[str]) -> None:
        updated = copy.deepcopy(item)
        fields = [f for f in updated.get("fields") or []
                  if not (isinstance(f, dict) and {str(f.get("id") or ""), str(f.get("label") or "")} & {FIELD, PREVIOUS_FIELD})]
        fields.insert(0, _concealed(FIELD, credential))
        if previous:
            fields.insert(1, _concealed(PREVIOUS_FIELD, previous))
        updated["fields"] = fields
        self._client.request("PUT", self._item_path(str(item["id"])), json=updated)

    def update(self, item_id: str, value: str) -> None:
        """Replace the hermes item's value; the old value becomes ``previous_credential``."""
        item = self._owned(item_id)
        old = (_field(item, FIELD) or {}).get("value")
        self._put_fields(item, value, old if isinstance(old, str) and old else None)

    def has_previous(self, item_id: str) -> bool:
        value = (_field(self._owned(item_id), PREVIOUS_FIELD) or {}).get("value")
        return isinstance(value, str) and bool(value)

    def restore_previous(self, item_id: str) -> None:
        """Swap ``credential`` and ``previous_credential`` on a hermes item."""
        item = self._owned(item_id)
        previous = (_field(item, PREVIOUS_FIELD) or {}).get("value")
        if not isinstance(previous, str) or not previous:
            raise ConnectError("not_found", "The 1Password item has no previous value")
        current = (_field(item, FIELD) or {}).get("value")
        self._put_fields(item, previous, current if isinstance(current, str) and current else None)

    def delete(self, item_id: str) -> None:
        self._owned(item_id)
        self._client.request("DELETE", self._item_path(item_id))

    def read(self, item_id: str) -> str:
        """The item's current value (re-resolving after a write). Not restricted to hermes items:
        reading is what the gateway already does for every mapping."""
        item = self.get(item_id)
        value = (_field(item, FIELD) or {}).get("value") if item else None
        if not isinstance(value, str) or not value:
            raise ConnectError("not_found", "The 1Password item has no credential value")
        return value
