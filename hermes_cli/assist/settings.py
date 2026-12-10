"""``assist:`` in config.yaml: reading, the ``assist.settings.*`` payload and validated changes.

Keys (all optional; code defaults, nothing is written until the owner changes a setting):

* ``assist.route.quick_model`` / ``judge_model``: ``{provider, id, label}`` or unset (the gateway picks).
* ``assist.route.quick_reasoning_effort``: effort of a quick turn (default ``low``).
* ``assist.enrich.eagerness``: 0..4, default 2. Read when an agent is BUILT (the "How far to go"
  prompt section is fixed for the life of the agent), so a change reaches sessions created afterwards.
* ``assist.capture.mode``: ``off`` | ``suggest`` | ``auto`` (default ``off``).
* ``assist.capture.wiki_path``: the wiki's root folder. Unset means no capture, no wiki search and no
  wiki model tools. ``assist.capture.inbox`` is the folder inside it for new notes (default ``_raw``).
* ``assist.mindmap.folder``: folder inside the wiki for mind maps (default ``Mind Maps``).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping, Optional

DEFAULT_EAGERNESS = 2
CAPTURE_MODES = ("off", "suggest", "auto")
DEFAULT_CAPTURE_MODE = "off"
DEFAULT_INBOX = "_raw"
DEFAULT_MINDMAP_FOLDER = "Mind Maps"
DEFAULT_QUICK_EFFORT = "low"
_NAME_LIMIT = 120


class SettingsError(ValueError):
    """An ``assist.settings.set`` body that cannot be applied; nothing was written."""


def load() -> dict[str, Any]:
    """The active profile's effective config (read-only view; never mutate)."""
    from hermes_cli.config import load_config_readonly
    return load_config_readonly()


def section(cfg: Optional[Mapping[str, Any]], name: str = "") -> dict[str, Any]:
    """``assist`` (or ``assist.<name>``) as a dict, ``{}`` when absent or malformed."""
    node = (cfg or {}).get("assist") if isinstance(cfg, Mapping) else None
    if name and isinstance(node, Mapping):
        node = node.get(name)
    return dict(node) if isinstance(node, Mapping) else {}


def eagerness(cfg: Optional[Mapping[str, Any]]) -> int:
    value = section(cfg, "enrich").get("eagerness", DEFAULT_EAGERNESS)
    if type(value) is not int or not 0 <= value <= 4:
        return DEFAULT_EAGERNESS
    return value


def capture_mode(cfg: Optional[Mapping[str, Any]]) -> str:
    mode = str(section(cfg, "capture").get("mode") or DEFAULT_CAPTURE_MODE).strip().lower()
    return mode if mode in CAPTURE_MODES else DEFAULT_CAPTURE_MODE


def wiki_root(cfg: Optional[Mapping[str, Any]]) -> Optional[Path]:
    """The configured wiki root, resolved, or None when unset or not a directory."""
    raw = str(section(cfg, "capture").get("wiki_path") or "").strip()
    if not raw:
        return None
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute() or not path.is_dir():
        return None
    return path.resolve()


def folder_name(value: Any, default: str) -> str:
    """One safe folder name inside the wiki: no separators, no leading dot, bounded."""
    name = str(value or "").strip().strip("/\\").strip()
    if (not name or len(name) > _NAME_LIMIT or name.startswith(".") or "/" in name or "\\" in name
            or "\x00" in name or name in (".", "..")):
        return default
    return name


def inbox_folder(cfg: Optional[Mapping[str, Any]]) -> str:
    return folder_name(section(cfg, "capture").get("inbox"), DEFAULT_INBOX)


def mindmap_folder(cfg: Optional[Mapping[str, Any]]) -> str:
    return folder_name(section(cfg, "mindmap").get("folder"), DEFAULT_MINDMAP_FOLDER)


def quick_effort(cfg: Optional[Mapping[str, Any]]) -> str:
    return str(section(cfg, "route").get("quick_reasoning_effort") or DEFAULT_QUICK_EFFORT).strip().lower()


def model_ref(value: Any) -> Optional[dict[str, str]]:
    """A stored or submitted model choice as ``{provider, id, label}``, or None when it names none."""
    if not isinstance(value, Mapping):
        return None
    provider, model = str(value.get("provider") or "").strip(), str(value.get("id") or "").strip()
    if not provider or not model or len(provider) > 200 or len(model) > 200:
        return None
    if any(c.isspace() for c in provider + model):
        return None
    label = " ".join(str(value.get("label") or "").split())[:80]
    return {"provider": provider, "id": model, "label": label or model}


def configured_model(cfg: Optional[Mapping[str, Any]], key: str) -> Optional[dict[str, str]]:
    return model_ref(section(cfg, "route").get(key))


def _route_changes(body: Mapping[str, Any]) -> dict[str, Any]:
    updates: dict[str, Any] = {}
    for key in ("quick_model", "judge_model"):
        if key not in body:
            continue
        if body[key] is None:
            updates[f"assist.route.{key}"] = None
            continue
        ref = model_ref(body[key])
        if ref is None:
            raise SettingsError(f"route.{key} must be null or {{provider, id}}")
        updates[f"assist.route.{key}"] = ref
    return updates


def _capture_changes(body: Mapping[str, Any]) -> dict[str, Any]:
    updates: dict[str, Any] = {}
    if body.get("mode") is not None:
        mode = str(body["mode"]).strip().lower()
        if mode not in CAPTURE_MODES:
            raise SettingsError("capture.mode must be off, suggest or auto")
        updates["assist.capture.mode"] = mode
    if body.get("wiki_path") is not None:
        raw = str(body["wiki_path"]).strip()
        if raw:
            path = Path(os.path.expanduser(raw))
            if not path.is_absolute() or not path.is_dir():
                raise SettingsError("capture.wiki_path must be an existing folder (absolute path)")
            raw = str(path.resolve())
        updates["assist.capture.wiki_path"] = raw
    return updates


def validate_changes(params: Mapping[str, Any]) -> dict[str, Any]:
    """Dotted config updates for an ``assist.settings.set`` body, or :class:`SettingsError`.

    Only the fields sent change. Read-only fields a client echoes back (``candidates``, ``available``,
    ``drift``) are ignored, so the client may send the object it got with one value edited."""
    updates: dict[str, Any] = {}
    route, enrich, capture, mindmap = (params.get(k) for k in ("route", "enrich", "capture", "mindmap"))
    if isinstance(route, Mapping):
        updates.update(_route_changes(route))
    if isinstance(enrich, Mapping) and enrich.get("eagerness") is not None:
        level = enrich["eagerness"]
        if type(level) is not int or not 0 <= level <= 4:
            raise SettingsError("enrich.eagerness must be a whole number from 0 to 4")
        updates["assist.enrich.eagerness"] = level
    if isinstance(capture, Mapping):
        updates.update(_capture_changes(capture))
    if isinstance(mindmap, Mapping) and mindmap.get("folder") is not None:
        name = folder_name(mindmap["folder"], "")
        if not name:
            raise SettingsError("mindmap.folder must be one folder name without slashes or a leading dot")
        updates["assist.mindmap.folder"] = name
    if not updates:
        raise SettingsError("nothing to change")
    return updates


def settings_payload(cfg: Optional[Mapping[str, Any]], candidates: list[dict[str, Any]], *,
                     can_judge: bool = False) -> dict[str, Any]:
    """The ``assist.settings.get`` result. ``can_judge``: a model exists for the triage judge (drift
    detection has no rule-only mode past a chat's first four turns)."""
    root = wiki_root(cfg)
    return {
        "route": {"quick_model": configured_model(cfg, "quick_model"),
                  "judge_model": configured_model(cfg, "judge_model"), "candidates": candidates},
        "enrich": {"eagerness": eagerness(cfg)},
        # The path as configured, even when it is not a folder right now (``available`` says so).
        "capture": {"mode": capture_mode(cfg),
                    "wiki_path": str(section(cfg, "capture").get("wiki_path") or "").strip(),
                    "available": root is not None},
        "drift": {"available": bool(can_judge)},
        "mindmap": {"folder": mindmap_folder(cfg), "available": root is not None},
    }
