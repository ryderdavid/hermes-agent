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
    sha256_hex, utc_now, validate_entry, validate_id, validate_slug, validate_title,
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


def _find_version(versions, version_id: str):
    return next((v for v in versions if v.id == version_id), None)


def _restores_after(versions, version: Optional[int], *, skip_id: str = "") -> list[str]:
    """Open Design ``restore`` versions newer than *version* (other than *skip_id*)."""
    if version is None:
        return []
    return [v.id for v in versions if v.version > int(version) and v.source == "restore" and v.id != skip_id]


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
            if base_n is not None or parent_n is not None:
                raise ExportRejected("no_such_revision", "this artifact has no revisions yet; omit base_n/parent_n")
            entry = validate_entry(args.get("entry"))
            slug = validate_slug(args.get("slug"))
            title = validate_title(args.get("title"))
            if (other := store.entry_bound_elsewhere(entry)) is not None:
                # Two artifacts over one Open Design file would publish each other's edits as their own.
                raise ExportRejected("entry_in_use", f"{entry} in project {project_id} already belongs to artifact "
                                     f"{other}; use a different entry file for a new document", bound_artifact=other)
            manifest = {"version": 1, "project_id": project_id, "artifact_id": artifact_id, "slug": slug,
                        "owner": owner, "open_design": {"project": project_id, "entry": entry},
                        "created_at": utc_now(), "revisions": []}
        else:
            if manifest.get("owner") != owner:
                raise ExportRejected("foreign_session", "this artifact belongs to another chat; create a new "
                                     "artifact here instead")
            entry = manifest["open_design"]["entry"]
            if args.get("entry") not in (None, "", entry):
                raise ExportRejected("scope_conflict", f"artifact {artifact_id} is bound to entry {entry}",
                                     bound_entry=entry)
            slug = manifest["slug"]
            if args.get("slug") not in (None, "", slug):
                raise ExportRejected("scope_conflict", f"artifact {artifact_id} uses slug {slug}", bound_slug=slug)
            title = validate_title(args.get("title") or revisions[-1].get("title") or slug)
            head_n = int(revisions[-1]["n"]) if revisions else 0
            known = {int(r["n"]) for r in revisions}
            if base_n is None:
                raise ExportRejected("base_required", f"say which revision this change is based on: base_n "
                                     f"(head is r{head_n})", head_n=head_n)
            if base_n not in known:
                raise ExportRejected("no_such_revision", f"r{base_n} does not exist", head_n=head_n)
            if base_n != head_n and parent_n != base_n:
                # D10: never silently build on (or over) an older revision.
                raise ExportRejected("not_head", f"r{base_n} is not the latest; r{head_n} is. Ask whether to "
                                     f"apply the change to r{head_n} or start from r{base_n} (restore, then "
                                     f"export with parent_n={base_n})", head_n=head_n, base_n=base_n)
            if parent_n is not None and parent_n == head_n:
                parent_n = None  # building on the head is an ordinary revision
            if parent_n is not None and parent_n not in known:
                raise ExportRejected("no_such_revision", f"r{parent_n} does not exist", head_n=head_n)
            pending = manifest.get("pending_restore") or None
            if pending is not None and int(pending.get("base_n", 0)) != base_n:
                raise ExportRejected("restore_pending", f"r{pending.get('base_n')} was restored as the base for "
                                     f"this change; export with base_n={pending.get('base_n')} or restore the "
                                     "base you mean", restored_n=pending.get("base_n"), head_n=head_n)
            if parent_n is not None and pending is None:
                raise ExportRejected("restore_required", f"starting from r{parent_n} needs action=restore "
                                     f"base_n={parent_n} first, so the change is made on r{parent_n}'s content",
                                     head_n=head_n)

        versions = client.versions(project_id, entry)
        current = next((v for v in versions if v.current), None)
        if current is None:
            raise ExportRejected("open_design_error", f"Open Design has no current version of {entry}")
        if requested_rev != current.id:
            raise ExportRejected("revision_not_current", "the Open Design file changed after that write; "
                                 "export its current version or write again", current_revision_id=current.id)
        if revisions and current.id == revisions[-1]["revision_id"]:
            raise ExportRejected("no_change", f"Open Design still holds the content of r{revisions[-1]['n']}; "
                                 "edit the file before exporting a new revision")
        if pending is not None:
            restored = _find_version(versions, str(pending.get("od_version_id") or ""))
            if restored is None or current.version < restored.version:
                raise ExportRejected("restore_lost", "the restored base is no longer in the Open Design file's "
                                     "history; restore again before exporting")
            if current.id == restored.id:
                raise ExportRejected("no_change", f"Open Design holds r{pending['base_n']}'s restored content "
                                     "unchanged; make the requested edit before exporting")
            if later := _restores_after(versions, restored.version, skip_id=restored.id):
                raise ExportRejected("open_design_changed", "the Open Design file was restored again after the "
                                     "base was chosen; restore the intended base again", versions=later[:5])
        elif revisions:
            # A restore made outside this flow (Open Design UI, another chat, a lost pending record) would
            # publish an older revision's content as if it were a change to the head.
            if later := _restores_after(versions, revisions[-1].get("od_version")):
                raise ExportRejected("unrecorded_restore", "the Open Design file was restored to an older "
                                     "version outside this export flow; use action=restore so the base is "
                                     "recorded, then edit and export", versions=later[:5])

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


def _worker_export(args: dict[str, Any], action: str, task_id: str | None) -> dict:
    from tools.worker_visuals import file_card, worker_destination
    from ui_surfaces.runtime import gateway_renderer
    from ui_surfaces.service import RenderRefused

    destination = worker_destination(task_id)
    if destination is None:
        raise ExportRejected("worker_scope", "There is no authorized originating chat for this worker.")
    grant, target = destination
    if not grant.artifact_id or (args.get("project_id"), args.get("artifact_id")) != (grant.project_id, grant.artifact_id):
        raise ExportRejected("worker_scope", "This worker may only publish its assigned Open Design document.")
    if not check_design_artifacts_enabled():
        raise ExportRejected("disabled", "Open Design export is disabled for this profile.")
    if ((action == "restore" and (grant.restore_n is None or _opt_int(args.get("base_n"), "base_n") != grant.restore_n))
            or (action == "export" and args.get("parent_n") is not None
                and _opt_int(args["parent_n"], "parent_n") != grant.restore_n)):
        raise ExportRejected("worker_scope", "The parent did not authorize that older base revision.")
    owner = target[3]
    if action != "export":
        return _ACTIONS[action](args, owner=owner)
    renderer = gateway_renderer()
    if renderer is None:
        raise ExportRejected("no_viewer", "This worker cannot deliver a visual to its originating chat.")
    result = export_revision(args, owner=owner)
    name = "design_" + sha256_hex(result["path"].encode())[:32]
    title = f"Open Design · r{result['n']}"
    try:
        rendered = renderer(file_card(name, title, result["path"]), None,
                            worker_target=target, worker_media=result["media"], worker_file=result["path"])
    except RenderRefused as refused:
        # The immutable revision exists even if a full/disconnected chat cannot show a card.
        return {**result, "published_to_chat": False, "delivery_error": refused.code,
                "note": "Revision saved; delivery failed. Return the exact media reference to the parent."}
    return {**result, "published_to_chat": True, "viewer_can_draw": rendered.viewer_can_draw}


def design_artifact_export_tool(args: dict[str, Any], *, task_id: str | None = None) -> str:
    action = str(args.get("action") or "export")
    handler = _ACTIONS.get(action)
    if handler is None:
        return tool_error(f"unknown action {action}; use export, history or restore", reason="bad_argument")
    try:
        from agent.delegation_context import is_delegated_child_context
        if is_delegated_child_context():
            return json.dumps(_worker_export(args, action, task_id), ensure_ascii=False)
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
        "revision number and returns `media`: send that exact `MEDIA:` line, alone on its line, unless "
        "`published_to_chat` is true (already delivered to the worker's originating chat). On an error "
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
    handler=lambda args, **kw: design_artifact_export_tool(args, task_id=kw.get("task_id")),
    check_fn=check_design_artifacts_enabled,
    emoji="📄",
)
