"""Optional, target-scoped publication by a first-level delegated worker."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.design_artifact_store import ExportRejected, validate_id
from ui_surfaces.limits import NAME_RE


@dataclass(frozen=True)
class VisualTargets:
    card: str | None = None
    canvas: str | None = None
    project_id: str | None = None
    artifact_id: str | None = None
    restore_n: int | None = None

    @classmethod
    def parse(cls, raw: Any) -> VisualTargets | None:
        if raw is None:
            return None
        if not isinstance(raw, dict) or not raw or raw.keys() - cls.__dataclass_fields__.keys():
            raise ValueError("visual_targets must name a card, canvas or Open Design project and artifact")
        for field in ("card", "canvas"):
            if field in raw and (not isinstance(raw[field], str) or not NAME_RE.fullmatch(raw[field])):
                raise ValueError(f"visual_targets.{field} must be a valid surface name")
        if raw.get("card") and raw.get("card") == raw.get("canvas"):
            raise ValueError("The card and canvas must use different surface names")
        if "project_id" in raw or "artifact_id" in raw:
            try:
                for field in ("project_id", "artifact_id"):
                    validate_id(field, raw.get(field))
            except ExportRejected as exc:
                raise ValueError(exc.message) from None
        if "restore_n" in raw:
            n = raw["restore_n"]
            if not raw.get("artifact_id") or type(n) is not int or n < 1:
                raise ValueError("visual_targets.restore_n needs an Open Design target and a positive revision")
        return cls(**raw)


def live_visual_worker(task_id: str | None) -> tuple[VisualTargets, dict] | None:
    """Use runtime caller identity, never a worker-supplied chat id or ambient parent context."""
    from agent.delegation_context import is_delegated_child_context
    from tools.delegate_tool_registry import _active_subagents, _active_subagents_lock

    if not task_id or not is_delegated_child_context():
        return None
    with _active_subagents_lock:
        record = _active_subagents.get(task_id)
        if not record or record.get("depth") != 0 or not _live(record):
            return None
        targets = getattr(record.get("agent"), "_visual_targets", None)
        if not isinstance(targets, VisualTargets) or not record.get("owner_session_record"):
            return None
        return targets, dict(record)


def _live(record: dict) -> bool:
    """A running worker: one accepting steers, or an Antigravity worker mid-turn (it accepts none until its
    agy version's steering is verified, and publishes through the surfaces MCP bridge)."""
    if record.get("accepting_steer"):
        return True
    from tools.delegate_tool_worker_rows import external_worker_of
    return external_worker_of(record.get("agent")) is not None and record.get("status") == "running"


def worker_destination(task_id: str | None) -> tuple[VisualTargets, tuple] | None:
    authorized = live_visual_worker(task_id)
    if authorized is None:
        return None
    from hermes_constants import get_hermes_home
    from tui_gateway import server

    targets, record = authorized
    sid, session = record["owner_session_id"], record["owner_session_record"]
    if (server._sessions.get(sid) is not session or session.get("_closing") or session.get("_finalized")
            or (session.get("profile_home") and Path(session["profile_home"]).resolve() != get_hermes_home().resolve())):
        return None
    routed = getattr(record["agent"], "_delegate_profile_home", None)
    if routed is not None and not session.get("profile_home"):
        # A profile-routed worker must not write into the launching chat's default-profile store.
        return None
    with vars(server)["_surface_store"](session) as (db, _store, owner, _transcript):
        origin = record.get("owner_agent_session_id")
        if db is None or not origin:
            return None
        from ui_surfaces.store import conversation_id
        if conversation_id(db, origin) != owner:
            return None
    return targets, (sid, session, task_id, owner)


def file_card(name: str, title: str, path: str) -> dict:
    return {"name": name, "title": title, "fallback_text": title,
            "a2ui": f'root = FileRef({json.dumps(path, ensure_ascii=False)}, '
                    f'{json.dumps(title, ensure_ascii=False)}, kind="artifact")'}


def stage_visual(path: str, task_id: str) -> Path:
    """Publish an immutable snapshot of a supported file from the worker's own media roots."""
    from gateway.session_ingress_media import sniff_image_mime
    from hermes_constants import get_hermes_home
    from tools.design_artifact_store import MAX_BYTES, check_standalone, sha256_hex
    from tools.image_source import SourceTooLarge, _read_host_bytes_bounded
    from tools.terminal_tool import get_session_cwd
    from ui_surfaces.canvas_paths import resolve_allowed

    source = resolve_allowed(path, get_session_cwd(task_id))
    if source is None or not source.is_file():
        raise ExportRejected("visual_path", "Use a file in the worker's worktree or the media cache.")
    kind = source.suffix.lower()
    try:
        data = _read_host_bytes_bounded(source, str(source), MAX_BYTES if kind in (".html", ".htm") else 50 * 1024 * 1024)
    except (OSError, SourceTooLarge):
        raise ExportRejected("visual_size", "The visual could not be read or exceeds the size limit.") from None
    if not _valid_visual(kind, data, sniff_image_mime(data), check_standalone):
        raise ExportRejected("visual_format", "Use standalone HTML, a supported raster image or video, SVG, or PDF.")
    directory = get_hermes_home() / "artifacts" / "worker-visuals" / task_id
    directory.mkdir(parents=True, exist_ok=True)
    dest = directory / f"{sha256_hex(data)}{kind}"
    if not dest.exists():
        import tempfile
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
            staged = Path(tmp.name)
            try:
                tmp.write(data)
                tmp.close()
                staged.replace(dest)
            finally:
                staged.unlink(missing_ok=True)
    return dest


def _valid_visual(kind, data, image_mime, check_standalone) -> bool:
    raster = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
              ".gif": "image/gif", ".webp": "image/webp"}
    if kind in raster:
        return image_mime == raster[kind]
    if kind in (".mp4", ".mov"):
        return len(data) >= 12 and data[4:8] == b"ftyp"
    if kind == ".webm":
        return data.startswith(b"\x1a\x45\xdf\xa3")
    if kind == ".pdf":
        return data.startswith(b"%PDF-")
    if kind in (".html", ".htm", ".svg"):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return False
        # SVG is a download, not an executable inline document.
        if kind == ".svg":
            import xml.etree.ElementTree as ET
            try:
                return b"<!" not in data and ET.fromstring(data).tag == "{http://www.w3.org/2000/svg}svg"
            except ET.ParseError:
                return False
        return "<" in text and check_standalone(text).ok
    return False
