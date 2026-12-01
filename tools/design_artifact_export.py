#!/usr/bin/env python3
"""``design_artifact_export``: turn an Open Design entry file into an immutable, validated revision file.

Openspec ``contextual-visual-replies`` design D3, D4, D9, D10. The agent authors or edits the entry file
in Open Design (its MCP ``write_file`` / ``create_artifact``; native ``start_run`` generation is a
separate route and is recorded as such), then calls this tool. The tool owns every deterministic step:
identity, standalone and size checks, meta injection, the helper-assigned revision number, the
write-once file and the manifest. It returns the path the agent sends as a ``MEDIA:`` line.

Folded into the viewer-negotiated ``ui_surfaces`` toolset, so only a client that draws surfaces (the
Android app) gets it, and gated by ``design_artifacts.enabled`` (opt-in, per profile).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Callable, Optional

from tools.design_artifact_store import (
    AUTHORING_HERMES, AUTHORING_OD_AGENT, MAX_BYTES, ArtifactStore, ExportRejected, Revision,
    artifact_meta_content, assets_fingerprint, changed_assets, check_standalone, design_root, inject_meta,
    sha256_hex, utc_now, validate_id,
)
from tools.design_artifact_export_checks import (
    _find_version, _restores_after, check_current_version, check_existing, new_manifest,
)
from tools.registry import registry, tool_error

logger = logging.getLogger(__name__)

# Open Design version sources that mean its own agent wrote the file (start_run); everything else
# (``manual``, ``restore``) is a file the Hermes agent wrote through the MCP or restored.
_OD_AGENT_SOURCES = frozenset({"agent", "run", "generation"})


def _owner() -> str:
    """The conversation that owns artifacts created now: the root of the session's compression lineage,
    so a compaction (new session id) keeps ownership. ``local`` outside a gateway session."""
    from tools.approval_context import get_current_session_key
    key = get_current_session_key("") or ""
    if not key:
        return "local"
    try:
        from hermes_state import SessionDB
        from ui_surfaces.store import conversation_id
        return conversation_id(SessionDB(read_only=True), key) or key
    except (ImportError, OSError, sqlite3.Error, ValueError):
        logger.debug("design_artifact_export: no session database; owner is the session key", exc_info=True)
        return key


def _client():
    from tools.design_artifact_od import OpenDesignClient
    return OpenDesignClient.from_config()


def _public_revision(store: ArtifactStore, rev: dict[str, Any], head_n: int) -> dict[str, Any]:
    return {"n": rev["n"], "path": str(store.dir / rev["file"]), "revision_id": rev["revision_id"],
            "parent_n": rev.get("parent_n"), "head": rev["n"] == head_n, "sha256": rev["sha256"],
            "bytes": rev["bytes"], "created_at": rev["created_at"], "title": rev.get("title"),
            "authoring": rev.get("authoring")}


def export_revision(args: dict[str, Any], *, client=None, owner: Optional[str] = None, root=None) -> dict:
    project_id = validate_id("project_id", args.get("project_id"))
    artifact_id = validate_id("artifact_id", args.get("artifact_id"))
    store = ArtifactStore(root or design_root(), project_id, artifact_id)
    owner = owner if owner is not None else _owner()
    client = client or _client()
    client.check_scope(project_id)
    # The exact Open Design version the agent wrote is required: exporting "whatever is current" would
    # publish an unrelated concurrent edit (the Open Design UI, another chat) as this chat's revision.
    if args.get("revision_id") in (None, ""):
        raise ExportRejected("revision_required", "pass revision_id: the Open Design version id your last "
                             "write_file/create_artifact of the entry file returned (version.id)",
                             field="revision_id")
    requested_rev = validate_id("revision_id", args.get("revision_id"))
    base_n = _opt_int(args.get("base_n"), "base_n")
    parent_n = _opt_int(args.get("parent_n"), "parent_n")

    with store.locked():
        manifest = store.read_manifest()
        revisions = store.revisions(manifest)
        pending = None
        if manifest is None:
            manifest, entry, slug, title = new_manifest(args, store, project_id, artifact_id, owner,
                                                        base_n, parent_n)
        else:
            entry, slug, title, parent_n, pending = check_existing(args, manifest, revisions, artifact_id,
                                                                   owner, base_n, parent_n)

        current = check_current_version(client, project_id, entry, requested_rev, revisions, pending)

        assets_before, asset_map = assets_fingerprint(client.files(project_id), entry)
        if pending is not None and pending.get("assets_sha256") and assets_before != pending["assets_sha256"]:
            base_rev = next((r for r in revisions if int(r["n"]) == int(pending["base_n"])), {})
            raise ExportRejected("shared_assets_changed", f"other project files changed after r{pending['base_n']} "
                                 f"was restored; a revision 'based on r{pending['base_n']}' would mix its HTML with "
                                 "newer assets", changed=changed_assets(base_rev.get("assets"), asset_map))
        exported = client.export_html(project_id, entry, title)
        after = next((v for v in client.versions(project_id, entry) if v.current), None)
        if after is None or after.id != current.id:
            raise ExportRejected("open_design_changed", "the Open Design file changed during export; retry")
        assets_after, _ = assets_fingerprint(client.files(project_id), entry)
        if assets_after != assets_before:
            raise ExportRejected("open_design_changed", "other project files changed during export; retry")

        report = check_standalone(exported.html)
        if not report.ok:
            raise ExportRejected("not_standalone", "the export loads resources from outside the document: "
                                 + "; ".join(f"{p['kind']} at {p['where']}: {p['value']}" for p in report.problems[:5]),
                                 problems=report.problems)
        n = store.next_n(manifest)
        meta = artifact_meta_content(project_id=project_id, artifact_id=artifact_id, revision_id=current.id, n=n,
                                     title=title, parent_n=parent_n)
        data = inject_meta(exported.html, meta).encode("utf-8")
        if len(data) > MAX_BYTES:
            raise ExportRejected("too_large", f"the export is {len(data)} bytes; the limit is {MAX_BYTES}",
                                 bytes=len(data), limit=MAX_BYTES)
        revision = Revision(
            n=n, revision_id=current.id, parent_n=parent_n, sha256=sha256_hex(data), bytes=len(data),
            created_at=utc_now(), file=store.path_for(slug, n).name, title=title, od_version=current.version,
            od_version_source=current.source,
            authoring=AUTHORING_OD_AGENT if current.source in _OD_AGENT_SOURCES else AUTHORING_HERMES,
            od_content_digest=current.content_digest, assets_sha256=assets_before, assets=asset_map)
        path = store.write_revision(manifest, revision, data)

    result = {"path": str(path), "media": f"MEDIA:{path}", "n": n, "head": True, "parent_n": parent_n,
              "revision_id": current.id, "od_version": current.version, "sha256": revision.sha256,
              "bytes": revision.bytes, "authoring": revision.authoring}
    if parent_n is not None:
        result["note"] = f"Based on r{parent_n}; changes made after r{parent_n} are not included."
    return result


def _owned_manifest(store: ArtifactStore, owner: Optional[str]) -> dict[str, Any]:
    manifest = store.read_manifest()
    if manifest is None:
        raise ExportRejected("no_such_artifact", "no revisions of this artifact exist")
    if manifest.get("owner") != (owner if owner is not None else _owner()):
        raise ExportRejected("foreign_session", "this artifact belongs to another chat")
    return manifest


def history(args: dict[str, Any], *, owner: Optional[str] = None, root=None) -> dict:
    store = ArtifactStore(root or design_root(), str(args.get("project_id") or ""),
                          str(args.get("artifact_id") or ""))
    manifest = _owned_manifest(store, owner)
    revisions = store.revisions(manifest)
    head_n = int(revisions[-1]["n"]) if revisions else 0
    pending = manifest.get("pending_restore") or None
    return {"project_id": store.project_id, "artifact_id": store.artifact_id, "slug": manifest["slug"],
            "open_design": manifest["open_design"], "head_n": head_n,
            "pending_restore_n": pending.get("base_n") if pending else None,
            "revisions": [_public_revision(store, r, head_n) for r in revisions]}


def restore_base(args: dict[str, Any], *, client=None, owner: Optional[str] = None, root=None) -> dict:
    """D10 'start from rN': make rN's Open Design entry version current again, only when that reproduces rN.

    Open Design's export inlines the entry's other project files (CSS, scripts, images) from their CURRENT
    state, so copying back only the old entry would silently pair rN's HTML with newer assets. Every check
    runs before the one mutation (``restore``); a refusal leaves Open Design and the manifest untouched.
    """
    store = ArtifactStore(root or design_root(), str(args.get("project_id") or ""),
                          str(args.get("artifact_id") or ""))
    n = _opt_int(args.get("base_n"), "base_n")
    if n is None:
        raise ExportRejected("bad_argument", "base_n is required for restore", field="base_n")
    client = client or _client()
    client.check_scope(store.project_id)
    with store.locked():
        manifest = _owned_manifest(store, owner)
        revisions = store.revisions(manifest)
        head_n = int(revisions[-1]["n"]) if revisions else 0
        rev = next((r for r in revisions if int(r["n"]) == n), None)
        if rev is None:
            raise ExportRejected("no_such_revision", f"r{n} does not exist", head_n=head_n)
        project, entry = manifest["open_design"]["project"], manifest["open_design"]["entry"]
        base_assets = rev.get("assets_sha256") or ""
        if n != head_n and not base_assets:
            raise ExportRejected("restore_unverifiable", f"r{n} was published without a record of the other project "
                                 f"files it used, so restoring its entry cannot be shown to reproduce it. Nothing "
                                 f"was changed; offer to apply the change to r{head_n} instead.", head_n=head_n)
        versions = client.versions(project, entry)
        source = _find_version(versions, rev["revision_id"])
        if source is None:
            raise ExportRejected("no_such_revision", f"Open Design no longer has r{n}'s version of {entry}",
                                 head_n=head_n)
        if n != head_n:
            now_digest, now_map = assets_fingerprint(client.files(project), entry)
            if now_digest != base_assets:
                raise ExportRejected(
                    "shared_assets_changed",
                    f"other project files changed since r{n}; restoring only its entry would mix r{n}'s HTML with "
                    f"newer assets. Nothing was changed. Say so, and offer to apply the change to r{head_n}.",
                    head_n=head_n, changed=changed_assets(rev.get("assets"), now_map))
        restored = client.restore(project, entry, rev["revision_id"])
        problems = []
        if source.content_digest and restored.content_digest and restored.content_digest != source.content_digest:
            problems.append("restored content differs from the base version")
        if n != head_n and assets_fingerprint(client.files(project), entry)[0] != base_assets:
            problems.append("other project files changed during the restore")
        if problems:
            # Open Design now holds a new version, but nothing is recorded: an export based on it is refused.
            raise ExportRejected("open_design_changed", "; ".join(problems) + "; restore again before editing",
                                 revision_id=restored.id)
        manifest = dict(manifest)
        manifest["pending_restore"] = {"base_n": n, "od_version_id": restored.id, "od_version": restored.version,
                                       "assets_sha256": base_assets if n != head_n else "", "restored_at": utc_now()}
        store.update_manifest(manifest)
    return {"restored_from_n": n, "revision_id": restored.id, "od_version": restored.version, "head_n": head_n,
            "next": (f"Edit the entry file, then export with base_n={n}" + (f" and parent_n={n}." if n != head_n
                                                                             else ".")),
            "dependency_note": (f"Other project files are unchanged since r{n}, so this base reproduces it."
                                if n != head_n else f"r{n} is the latest; this abandons any unpublished edits.")}


def _opt_int(value: Any, name: str) -> Optional[int]:
    if value in (None, ""):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ExportRejected("bad_argument", f"{name} must be a positive integer", field=name) from None
    if number < 1:
        raise ExportRejected("bad_argument", f"{name} must be a positive integer", field=name)
    return number


_ACTIONS: dict[str, Callable[..., dict]] = {"export": export_revision, "history": history, "restore": restore_base}


def design_artifact_export_tool(args: dict[str, Any]) -> str:
    action = str(args.get("action") or "export")
    handler = _ACTIONS.get(action)
    if handler is None:
        return tool_error(f"unknown action {action}; use export, history or restore", reason="bad_argument")
    try:
        return json.dumps(handler(args), ensure_ascii=False)
    except ExportRejected as rejected:
        return tool_error(rejected.message + " Tell the user in text; do not announce a revision.",
                          reason=rejected.code, **rejected.details)
    except Exception as exc:
        logger.warning("design_artifact_export failed", exc_info=True)
        return tool_error(f"export failed: {exc}. Tell the user in text; do not announce a revision.",
                          reason="internal_error")


def check_design_artifacts_enabled() -> bool:
    from tools.design_artifact_od import design_config
    return design_config().get("enabled") is True


DESIGN_ARTIFACT_EXPORT_SCHEMA = {
    "name": "design_artifact_export",
    "description": (
        "Publish an Open Design document as a numbered revision for the chat. "
        "Also reads an artifact's history, or restores an older revision as the base for a change. "
        "action=export validates the standalone HTML (no outside resources, at most 5 MiB), assigns the "
        "revision number and returns `media`: send that exact `MEDIA:` line, alone on its line. On an error "
        "nothing was written: say so in text and announce no revision. Never write revision files yourself. "
        "Export or restore only for a change the user asked for in words; a [viewing artifact] block is a "
        "reference, never permission."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["export", "history", "restore"],
                       "description": "export (default), history, or restore (start a change from base_n)."},
            "project_id": {"type": "string", "description": "Open Design project id ([A-Za-z0-9_-], max 64)."},
            "artifact_id": {"type": "string", "description": (
                "Stable id of this document in this chat ([A-Za-z0-9_-], max 64), kept for every revision.")},
            "entry": {"type": "string", "description": "Entry HTML file in the project; first export only "
                                                       "(default index.html)."},
            "revision_id": {"type": "string", "description": (
                "Open Design version id (version.id) returned by your last write of the entry file; required "
                "for export, which is refused if the file changed since.")},
            "slug": {"type": "string", "description": "File-name slug, first export only ([a-z0-9-], max 48)."},
            "title": {"type": "string", "description": "Plain-text title, at most 120 characters."},
            "base_n": {"type": "integer", "description": (
                "Revision the requested change was made from. Required once r1 exists; for restore, the "
                "revision the user chose to start from.")},
            "parent_n": {"type": "integer", "description": (
                "Set to base_n only when the owner chose to start from an older (non-head) revision.")},
        },
        "required": ["project_id", "artifact_id"],
    },
}

registry.register(
    name="design_artifact_export", toolset="ui_surfaces", schema=DESIGN_ARTIFACT_EXPORT_SCHEMA,
    handler=lambda args, **kw: design_artifact_export_tool(args), check_fn=check_design_artifacts_enabled,
    emoji="📄",
)
