"""The surface envelope (docs/ui-surfaces.md §2) and the transcript-row annotation (§6)."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .limits import SCHEMA
from .size_hint import size_hint

DISPLAY_KIND = "ui_surface"
STATUSES = ("streaming", "ready", "waiting", "answered", "error", "removed")
# A surface in one of these takes no action (``ui.surface.action`` answers ``not_actionable``).
NOT_ACTIONABLE = frozenset({"removed", "error", "answered"})
# What a canvas offers on one of its elements (docs/ui-surfaces.md C9a). Both are requests to the agent.
CANVAS_ACTIONS = ("ask_about", "start_thread")


def new_surface_id() -> str:
    return "s_" + secrets.token_hex(6)


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def payload_bytes(payload: Any) -> int:
    """Size of a payload as it travels: compact UTF-8 JSON."""
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


@dataclass(frozen=True)
class Surface:
    """One stored surface at its current revision."""

    surface_id: str
    conversation_id: str
    name: str
    renderer: str
    renderer_version: str
    catalog_id: str | None
    revision: int
    title: str
    fallback_text: str
    status: str
    actions: tuple[str, ...]
    payload: dict
    created_at: str
    updated_at: str
    message_id: int | None = None
    anchor_tool_call_id: str | None = None

    def envelope(self, *, with_payload: bool = True) -> dict:
        """The wire object. Absent fields are omitted, never ``null``. ``size_hint`` comes with the
        payload it is derived from, for renderers ``a2ui`` and ``vega_lite``, and is absent when none can be
        given."""
        out: dict[str, Any] = {
            "schema": SCHEMA, "surface_id": self.surface_id, "name": self.name, "renderer": self.renderer,
            "renderer_version": self.renderer_version}
        if self.catalog_id:
            out["catalog_id"] = self.catalog_id
        out.update(revision=self.revision, title=self.title, fallback_text=self.fallback_text,
                   status=self.status, actions=list(self.actions))
        if with_payload:
            out["payload"] = self.payload
            if self.renderer == "a2ui":
                hint = size_hint(self.payload)
            elif self.renderer == "vega_lite":
                from .vega_lite import size_hint as vega_lite_hint  # vega_lite imports this module
                hint = vega_lite_hint(self.payload)
            else:
                hint = None
            if hint is not None:
                out["size_hint"] = hint
        if self.message_id is not None:
            out["message_id"] = str(self.message_id)
        out.update(created_at=self.created_at, updated_at=self.updated_at)
        return out

    def row_metadata(self) -> dict:
        """``display_metadata`` of the transcript row the surface is anchored to."""
        return {"surface_id": self.surface_id, "name": self.name, "renderer": self.renderer,
                "revision": self.revision, "title": self.title, "status": self.status,
                "fallback_text": self.fallback_text}
