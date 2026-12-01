"""Durable design-artifact revisions: identity, standalone check, meta injection and the write-once store.

Library half of the ``design_artifact_export`` tool (openspec ``contextual-visual-replies``, design D3, D4,
D9, D10). Pure Python with no Hermes imports beyond the home lookup, so every rule is unit-testable.

Layout (D3)::

    <HERMES_HOME>/artifacts/design/<project-id>/<artifact-id>/<slug>.r<N>.html
    <HERMES_HOME>/artifacts/design/<project-id>/<artifact-id>/manifest.json

The directory is outside ``cache/`` and every other pruned location. Nothing here deletes or rewrites a
revision file: a revision is linked into place once (``os.link`` refuses an existing name) and the
manifest is replaced atomically after it. A rejected export writes nothing.
"""

from __future__ import annotations

import contextlib
import hashlib
import html
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

# --- identity rules (D4; mirrored by the app's lib/core/artifacts/design_artifact.dart) ----------------

ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SLUG_PATTERN = re.compile(r"^[a-z0-9-]{1,48}$")
FILE_PATTERN = re.compile(r"^([a-z0-9-]{1,48})\.r([1-9][0-9]{0,8})\.html$")
TITLE_MAX = 120
META_CONTENT_MAX = 512
# The app splits the meta content only before a known field name, so a title must not contain one.
_FIELD_BREAK = re.compile(r";\s*(?:project|artifact|revision|n|title|parent)=", re.IGNORECASE)
# Matches the app's preview cap (lib/core/utils/html_artifact_preview.dart).
MAX_BYTES = 5 * 1024 * 1024
# The app reads the identity meta only from the first 64 KiB of the file.
META_SEARCH_BYTES = 64 * 1024
# Open Design entry files: a relative path of safe segments ending in .html/.htm.
ENTRY_PATTERN = re.compile(r"^(?:[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}/){0,4}[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\.html?$")

AUTHORING_HERMES = "hermes-authored-project-file"
AUTHORING_OD_AGENT = "open-design-agent-run"


class ExportRejected(Exception):
    """A refusal the agent reports in text. ``code`` is stable; ``details`` is JSON-safe."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def validate_id(name: str, value: Any) -> str:
    text = str(value or "")
    if not ID_PATTERN.fullmatch(text):
        raise ExportRejected("bad_id", f"{name} must be 1-64 letters, digits, '_' or '-'", field=name)
    return text


def validate_slug(value: Any) -> str:
    text = str(value or "")
    if not SLUG_PATTERN.fullmatch(text):
        raise ExportRejected("bad_slug", "slug must be 1-48 lowercase letters, digits or '-'", field="slug")
    return text


def validate_entry(value: Any) -> str:
    text = str(value or "index.html")
    if ".." in text.split("/") or not ENTRY_PATTERN.fullmatch(text):
        raise ExportRejected("bad_entry", "entry must be a relative .html path inside the Open Design project",
                             field="entry")
    return text


def validate_title(value: Any) -> str:
    text = " ".join(str(value or "").split())  # plain text on one line
    if not text:
        raise ExportRejected("bad_title", "title is required", field="title")
    if any(ord(ch) < 32 for ch in text) or "<" in text or ">" in text:
        raise ExportRejected("bad_title", "title must be plain text", field="title")
    if _FIELD_BREAK.search(text):
        raise ExportRejected("bad_title", "title must not contain '; <field>=' sequences", field="title")
    if len(_meta_escape(text)) > TITLE_MAX:
        raise ExportRejected("bad_title", f"title must be at most {TITLE_MAX} characters", field="title")
    return text


# --- standalone check (D9 step 3) ----------------------------------------------------------------------

_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_TAG = re.compile(r"<([A-Za-z][A-Za-z0-9:-]*)((?:\s+[^\s=/>]+(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+))?)*)\s*/?>",
                  re.DOTALL)
_ATTR = re.compile(r"([^\s=/>]+)(?:\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+))?", re.DOTALL)
_STYLE_BLOCK = re.compile(r"<style\b[^>]*>(.*?)</style\s*>", re.DOTALL | re.IGNORECASE)
_CSS_URL = re.compile(r"url\(\s*(\"[^\"]*\"|'[^']*'|[^)]*?)\s*\)", re.IGNORECASE)
_CSS_IMPORT = re.compile(r"@import\s+(?:url\(\s*)?(\"[^\"]*\"|'[^']*'|[^\s;)]+)", re.IGNORECASE)
_URL_ATTRS = frozenset({"src", "href", "xlink:href", "poster", "data", "action", "formaction", "background",
                        "manifest", "icon", "ping", "longdesc", "cite", "codebase", "archive"})
_NAV_TAGS = frozenset({"a", "area"})  # links the app's preview refuses to follow anyway
_NAV_SCHEMES = ("mailto:", "tel:", "sms:")


@dataclass
class StandaloneReport:
    problems: list[dict[str, str]] = field(default_factory=list)

    def add(self, kind: str, where: str, value: str) -> None:
        if len(self.problems) < 20:
            self.problems.append({"kind": kind, "where": where, "value": value[:160]})

    @property
    def ok(self) -> bool:
        return not self.problems


def _unquote(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1]
    return html.unescape(raw).strip()


def _classify(value: str, *, navigation: bool) -> Optional[str]:
    """``None`` when *value* needs nothing outside the document, else the problem kind."""
    v = "".join(value.split()).lower()  # browsers drop embedded whitespace in schemes
    if not v or v.startswith("#"):
        return None
    if v.startswith("data:"):
        return None
    if v.startswith(("http:", "https:", "//", "\\\\", "/\\", "\\/")) or re.match(r"^(?:https?|wss?|ftp):", v):
        return "external_reference"
    if navigation and v.startswith(_NAV_SCHEMES):
        return None
    if v.startswith("javascript:") and navigation:
        return None  # navigation is refused by the preview; nothing is loaded
    if re.match(r"^[a-z][a-z0-9+.-]*:", v):
        return "forbidden_scheme"
    return "unresolved_asset"  # a relative file the single delivered document cannot carry


def _check_css(css: str, where: str, report: StandaloneReport) -> None:
    for match in _CSS_IMPORT.finditer(css):
        value = _unquote(match.group(1))
        if not value.lower().startswith("data:"):
            report.add("css_import", where, value)
    for match in _CSS_URL.finditer(css):
        value = _unquote(match.group(1))
        if (kind := _classify(value, navigation=False)) is not None:
            report.add(kind, f"{where} url()", value)


def check_standalone(document: str) -> StandaloneReport:
    """Every reference the document would load from outside itself (D9 step 3)."""
    report = StandaloneReport()
    text = _COMMENT.sub("", document)
    for match in _STYLE_BLOCK.finditer(text):
        _check_css(match.group(1), "<style>", report)
    for tag_match in _TAG.finditer(text):
        tag = tag_match.group(1).lower()
        attrs: dict[str, str] = {}
        for attr in _ATTR.finditer(tag_match.group(2) or ""):
            attrs.setdefault(attr.group(1).lower(), _unquote(attr.group(2) or ""))
        where = f"<{tag}>"
        if tag == "base":
            report.add("base_element", where, attrs.get("href", ""))
        if tag == "meta" and attrs.get("http-equiv", "").lower() == "refresh" and "url=" in attrs.get(
                "content", "").lower():
            report.add("meta_refresh", where, attrs.get("content", ""))
        if tag == "link" and attrs.get("href") and not attrs["href"].lower().startswith(("data:", "#")):
            rel = attrs.get("rel", "").lower()
            report.add("external_reference" if _classify(attrs["href"], navigation=False) == "external_reference"
                       else "link_element", f"<link rel={rel or '?'}>", attrs["href"])
            continue
        for name, value in attrs.items():
            if name in _URL_ATTRS:
                kind = _classify(value, navigation=(tag in _NAV_TAGS and name == "href"))
                if kind is not None:
                    report.add(kind, f"{where} {name}", value)
            elif name in ("srcset", "imagesrcset"):
                for candidate in value.split(","):
                    url = candidate.strip().split(" ")[0] if candidate.strip() else ""
                    if (kind := _classify(url, navigation=False)) is not None:
                        report.add(kind, f"{where} {name}", url)
            elif name == "style":
                _check_css(value, f"{where} style", report)
    return report


# --- meta injection (D9 step 5) ------------------------------------------------------------------------

_HERMES_META = re.compile(r"<meta\b[^>]*\bname\s*=\s*[\"']?hermes-(?:artifact|color-scheme)[\"']?[^>]*>\s*",
                          re.IGNORECASE)
_HEAD_OPEN = re.compile(r"<head\b[^>]*>", re.IGNORECASE)
_HTML_OPEN = re.compile(r"<html\b[^>]*>", re.IGNORECASE)
_DOCTYPE = re.compile(r"^\s*(?:<\?xml[^>]*>\s*)?<!doctype[^>]*>", re.IGNORECASE)


def _meta_escape(value: str) -> str:
    return (value.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
            .replace("'", "&#39;"))


def artifact_meta_content(*, project_id: str, artifact_id: str, revision_id: str, n: int, title: str,
                          parent_n: Optional[int] = None) -> str:
    parts = [f"project={project_id}", f"artifact={artifact_id}", f"revision={revision_id}", f"n={n}"]
    if parent_n is not None:
        parts.append(f"parent={parent_n}")
    parts.append(f"title={_meta_escape(title)}")
    content = ";".join(parts)
    if len(content) > META_CONTENT_MAX:
        raise ExportRejected("bad_title", "identity meta would exceed 512 characters", field="title")
    return content


def inject_meta(document: str, meta_content: str) -> str:
    """*document* with exactly one ``hermes-artifact`` and one adaptive ``hermes-color-scheme`` meta,
    placed first in the head so the app finds them in the first 64 KiB."""
    body = _HERMES_META.sub("", document)
    tags = (f'<meta name="hermes-artifact" content="{meta_content}">'
            '<meta name="hermes-color-scheme" content="adaptive">')
    if head := _HEAD_OPEN.search(body):
        return body[:head.end()] + tags + body[head.end():]
    if root := _HTML_OPEN.search(body):
        return body[:root.end()] + f"<head>{tags}</head>" + body[root.end():]
    if doctype := _DOCTYPE.search(body):
        return body[:doctype.end()] + f"<head>{tags}</head>" + body[doctype.end():]
    return f"<head>{tags}</head>" + body


# --- the store (D3, D9 step 6) -------------------------------------------------------------------------

def design_root(home: Optional[Path] = None) -> Path:
    if home is None:
        from hermes_constants import get_hermes_home
        home = get_hermes_home()
    return Path(home) / "artifacts" / "design"


@dataclass
class Revision:
    n: int
    revision_id: str
    parent_n: Optional[int]
    sha256: str
    bytes: int
    created_at: str
    file: str
    title: str
    od_version: int | None = None
    od_version_source: str = ""
    authoring: str = AUTHORING_HERMES
    od_content_digest: str = ""
    # Fingerprint of every other project file when this revision was exported. Open Design's export
    # inlines the entry's local CSS/JS/images from their CURRENT state, so restoring only an older entry
    # version is faithful only while these files are unchanged.
    assets_sha256: str = ""
    assets: Optional[dict[str, list]] = None

    def as_json(self) -> dict[str, Any]:
        return dict(self.__dict__)


class ArtifactStore:
    """One artifact's directory and manifest. Every mutation runs under :meth:`locked`."""

    def __init__(self, root: Path, project_id: str, artifact_id: str) -> None:
        self.project_id = validate_id("project_id", project_id)
        self.artifact_id = validate_id("artifact_id", artifact_id)
        self.root = Path(root)
        self.dir = self.root / self.project_id / self.artifact_id
        self.manifest_path = self.dir / "manifest.json"

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """Exclusive lock over the whole Open Design project namespace: every artifact bound to the same
        project shares one daemon file tree, so binding, restore and export are serialized together."""
        import fcntl  # POSIX only; the Mac gateway is the deployment target

        self.dir.mkdir(parents=True, exist_ok=True)
        resolved = self.dir.resolve()
        if not str(resolved).startswith(str(self.root.resolve()) + os.sep):
            raise ExportRejected("bad_path", "artifact directory escapes the design root")
        with open(self.dir.parent / ".lock", "a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def read_manifest(self) -> Optional[dict[str, Any]]:
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise ExportRejected("manifest_unreadable", f"manifest is unreadable: {exc}") from exc
        if not isinstance(data, dict) or data.get("project_id") != self.project_id or data.get(
                "artifact_id") != self.artifact_id:
            raise ExportRejected("manifest_unreadable", "manifest does not describe this artifact")
        return data

    def entry_bound_elsewhere(self, entry: str) -> Optional[str]:
        """The other artifact id in this project already bound to *entry*, if any. Caller holds the lock."""
        with contextlib.suppress(FileNotFoundError):
            for sibling in os.scandir(self.dir.parent):
                if not sibling.is_dir() or sibling.name == self.artifact_id:
                    continue
                try:
                    data = json.loads((Path(sibling.path) / "manifest.json").read_text(encoding="utf-8-sig"))
                except FileNotFoundError:
                    continue
                except (OSError, ValueError):
                    return sibling.name  # unreadable: cannot prove it is not bound; refuse
                if isinstance(data, dict) and (data.get("open_design") or {}).get("entry") == entry:
                    return sibling.name
        return None

    def update_manifest(self, manifest: dict[str, Any]) -> None:
        """Replace the manifest atomically. Caller holds :meth:`locked`."""
        self._replace_manifest(manifest)

    def revisions(self, manifest: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted((manifest or {}).get("revisions") or [], key=lambda r: int(r.get("n", 0)))

    def _highest_on_disk(self) -> int:
        top = 0
        with contextlib.suppress(FileNotFoundError):
            for entry in os.scandir(self.dir):
                if match := FILE_PATTERN.fullmatch(entry.name):
                    top = max(top, int(match.group(2)))
        return top

    def next_n(self, manifest: Optional[dict[str, Any]]) -> int:
        """Highest manifest N + 1; an orphan file from an interrupted write is skipped, never reused."""
        highest = max((int(r["n"]) for r in self.revisions(manifest)), default=0)
        return max(highest, self._highest_on_disk()) + 1

    def path_for(self, slug: str, n: int) -> Path:
        return self.dir / f"{slug}.r{n}.html"

    def write_revision(self, manifest_base: dict[str, Any], revision: Revision, data: bytes) -> Path:
        """Write the file once, then append it to the manifest. Caller holds :meth:`locked`."""
        target = self.dir / revision.file
        if target.exists():
            raise ExportRejected("revision_exists", f"{revision.file} already exists; revision files are "
                                 "never overwritten")
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".html", dir=self.dir)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o444)
            try:
                os.link(tmp, target)  # atomic and refuses an existing name
            except FileExistsError as exc:
                raise ExportRejected("revision_exists", f"{revision.file} already exists") from exc
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
        try:
            manifest = dict(manifest_base)
            manifest.pop("pending_restore", None)  # the restored base is now consumed by this revision
            manifest["revisions"] = [*manifest_base.get("revisions", []), revision.as_json()]
            manifest["updated_at"] = revision.created_at
            self._replace_manifest(manifest)
        except BaseException:
            # No history entry, so no file either (spec: a failed export leaves neither).
            with contextlib.suppress(FileNotFoundError):
                os.chmod(target, 0o644)
                os.unlink(target)
            raise
        return target

    def _replace_manifest(self, manifest: dict[str, Any]) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".manifest-", suffix=".json", dir=self.dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(manifest, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.manifest_path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)


ASSET_MAP_MAX = 2000


def assets_fingerprint(files: Any, entry: str) -> tuple[str, Optional[dict[str, list]]]:
    """``(sha256, map)`` over every project file except *entry*: name -> [size, mtime ms]. The map is
    kept for diagnostics only when small; the digest is what is compared."""
    table = {f.name: [int(f.size), round(float(f.mtime), 3)] for f in files if f.name != entry}
    digest = hashlib.sha256(json.dumps(table, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return digest, (table if len(table) <= ASSET_MAP_MAX else None)


def changed_assets(old: Optional[dict[str, list]], new: Optional[dict[str, list]]) -> list[str]:
    if old is None or new is None:
        return []
    return sorted(name for name in set(old) | set(new) if old.get(name) != new.get(name))[:20]


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
