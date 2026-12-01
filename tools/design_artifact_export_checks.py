"""Validation phases of ``design_artifact_export.export_revision``: manifest binding, D10 base/parent
checks and the Open Design version guard. Every function only reads or raises ``ExportRejected``."""

from __future__ import annotations

from typing import Any, Optional

from tools.design_artifact_store import (
    ExportRejected, utc_now, validate_entry, validate_slug, validate_title,
)


def _find_version(versions, version_id: str):
    return next((v for v in versions if v.id == version_id), None)


def _restores_after(versions, version: Optional[int], *, skip_id: str = "") -> list[str]:
    """Open Design ``restore`` versions newer than *version* (other than *skip_id*)."""
    if version is None:
        return []
    return [v.id for v in versions if v.version > int(version) and v.source == "restore" and v.id != skip_id]


def new_manifest(args: dict[str, Any], store, project_id: str, artifact_id: str, owner: str,
                 base_n: Optional[int], parent_n: Optional[int]):
    """First export of an artifact: validate the binding and build its manifest.
    Returns ``(manifest, entry, slug, title)``."""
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
    return manifest, entry, slug, title


def check_existing(args: dict[str, Any], manifest: dict[str, Any], revisions: list, artifact_id: str,
                   owner: str, base_n: Optional[int], parent_n: Optional[int]):
    """A later export: ownership, binding and D10 base/parent checks against the manifest.
    Returns ``(entry, slug, title, parent_n, pending)``."""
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
    return entry, slug, title, parent_n, pending


def check_current_version(client, project_id: str, entry: str, requested_rev: str, revisions: list,
                          pending: Optional[dict[str, Any]]):
    """The Open Design version to export: the requested one, current, changed since the head and
    not silently restored. Returns it."""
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
    return current
