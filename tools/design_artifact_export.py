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
    artifact_meta_content, check_standalone, design_root, inject_meta, sha256_hex, utc_now, validate_entry,
    validate_id, validate_slug, validate_title,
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
    requested_rev = args.get("revision_id")
    if requested_rev not in (None, ""):
        requested_rev = validate_id("revision_id", requested_rev)
    base_n = _opt_int(args.get("base_n"), "base_n")
    parent_n = _opt_int(args.get("parent_n"), "parent_n")

    with store.locked():
        manifest = store.read_manifest()
        revisions = store.revisions(manifest)
        if manifest is None:
            if base_n is not None or parent_n is not None:
                raise ExportRejected("no_such_revision", "this artifact has no revisions yet; omit base_n/parent_n")
            entry = validate_entry(args.get("entry"))
            slug = validate_slug(args.get("slug"))
            title = validate_title(args.get("title"))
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

        versions = client.versions(project_id, entry)
        current = next((v for v in versions if v.current), None)
        if current is None:
            raise ExportRejected("open_design_error", f"Open Design has no current version of {entry}")
        if requested_rev and requested_rev != current.id:
            raise ExportRejected("revision_not_current", "the Open Design file changed after that write; "
                                 "export its current version or write again", current_revision_id=current.id)
        if revisions and current.id == revisions[-1]["revision_id"]:
            raise ExportRejected("no_change", f"Open Design still holds the content of r{revisions[-1]['n']}; "
                                 "edit the file before exporting a new revision")
        exported = client.export_html(project_id, entry, title)
        after = next((v for v in client.versions(project_id, entry) if v.current), None)
        if after is None or after.id != current.id:
            raise ExportRejected("open_design_changed", "the Open Design file changed during export; retry")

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
            authoring=AUTHORING_OD_AGENT if current.source in _OD_AGENT_SOURCES else AUTHORING_HERMES)
        path = store.write_revision(manifest, revision, data)

    result = {"path": str(path), "media": f"MEDIA:{path}", "n": n, "head": True, "parent_n": parent_n,
              "revision_id": current.id, "od_version": current.version, "sha256": revision.sha256,
              "bytes": revision.bytes, "authoring": revision.authoring}
    if parent_n is not None:
        result["note"] = f"Based on r{parent_n}; changes made after r{parent_n} are not included."
    return result


def history(args: dict[str, Any], *, owner: Optional[str] = None, root=None) -> dict:
    store = ArtifactStore(root or design_root(), str(args.get("project_id") or ""),
                          str(args.get("artifact_id") or ""))
    manifest = store.read_manifest()
    if manifest is None:
        raise ExportRejected("no_such_artifact", "no revisions of this artifact exist")
    if manifest.get("owner") != (owner if owner is not None else _owner()):
        raise ExportRejected("foreign_session", "this artifact belongs to another chat")
    revisions = store.revisions(manifest)
    head_n = int(revisions[-1]["n"]) if revisions else 0
    return {"project_id": store.project_id, "artifact_id": store.artifact_id, "slug": manifest["slug"],
            "open_design": manifest["open_design"], "head_n": head_n,
            "revisions": [_public_revision(store, r, head_n) for r in revisions]}


def restore_base(args: dict[str, Any], *, client=None, owner: Optional[str] = None, root=None) -> dict:
    """D10 'start from rN': copy rN's Open Design version back to a new current version of the entry."""
    info = history(args, owner=owner, root=root)
    n = _opt_int(args.get("base_n"), "base_n")
    rev = next((r for r in info["revisions"] if r["n"] == n), None)
    if rev is None:
        raise ExportRejected("no_such_revision", f"r{n} does not exist", head_n=info["head_n"])
    client = client or _client()
    client.check_scope(info["project_id"])
    restored = client.restore(info["open_design"]["project"], info["open_design"]["entry"], rev["revision_id"])
    return {"restored_from_n": n, "revision_id": restored.id, "od_version": restored.version,
            "head_n": info["head_n"],
            "next": f"Edit the entry file, then export with base_n={n} and parent_n={n}.",
            "dependency_note": "Only the entry file is restored; other project files (CSS, images) stay as they "
                               "are now."}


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
        "Publish the current Open Design entry file as an immutable, numbered revision file for the chat, "
        "or read an artifact's history, or restore an older revision as the base for a change. "
        "action=export validates the standalone HTML (no outside resources, at most 5 MiB), assigns the "
        "revision number and returns `media`: send that exact `MEDIA:` line, alone on its line. On an error "
        "nothing was written: say so in text and announce no revision. Never write revision files yourself."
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
                "Open Design version id returned by your last write of the entry file; the export is refused "
                "if the file changed since.")},
            "slug": {"type": "string", "description": "File-name slug, first export only ([a-z0-9-], max 48)."},
            "title": {"type": "string", "description": "Plain-text title, at most 120 characters."},
            "base_n": {"type": "integer", "description": (
                "Revision the change was made from (the displayed revision). Required once r1 exists; for "
                "restore, the revision to start from.")},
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
