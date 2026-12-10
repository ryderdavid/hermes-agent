"""Read-only access to the configured wiki: search and read, both confined to the wiki folder.

The wiki is a folder of Markdown notes (``assist.capture.wiki_path``). Nothing here writes. A path is
served only when it resolves to a ``.md`` file inside the wiki root: no ``..``, no absolute paths, no
symlink that leaves the root, no dot folders (``.obsidian``, ``.trash``).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Iterator, Optional

MAX_FILES = 5000
MAX_FILE_BYTES = 512 * 1024
SNIPPET_CHARS = 220
READ_CHARS = 20000
MAX_LIMIT = 25
_FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)
_TITLE = re.compile(r"^title:\s*(.+?)\s*$", re.MULTILINE)
_H1 = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)


class WikiError(ValueError):
    """A wiki request that cannot be served (no wiki, a path outside it, not a note)."""


def split_frontmatter(content: str) -> tuple[str, str]:
    """``(frontmatter_text, body)``; the frontmatter is empty when the note has none."""
    match = _FRONTMATTER.match(content)
    return (match.group(1), content[match.end():]) if match else ("", content)


def note_title(content: str, fallback: str) -> str:
    front, body = split_frontmatter(content)
    for pattern, text in ((_TITLE, front), (_H1, body)):
        if (match := pattern.search(text)) and (title := match.group(1).strip().strip("\"'")):
            return title[:200]
    return fallback


def inside(root: Path, candidate: Path) -> bool:
    """Whether *candidate*, fully resolved, is *root* or under it."""
    try:
        candidate.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def resolve_note(root: Path, relative: str) -> Path:
    """The note at wiki-relative *relative*, or :class:`WikiError`."""
    text = str(relative or "").strip().replace("\\", "/")
    if not text or text.startswith("/") or "\x00" in text:
        raise WikiError("path must be a note path inside the wiki")
    parts = [part for part in text.split("/") if part]
    if any(part == ".." or part.startswith(".") for part in parts):
        raise WikiError("path must stay inside the wiki")
    path = root.joinpath(*parts)
    if path.suffix.lower() != ".md":
        path = path.with_name(path.name + ".md")
    if not inside(root, path) or not path.is_file():
        raise WikiError("no such note in the wiki")
    return path


def iter_notes(root: Path) -> Iterator[Path]:
    """Every ``.md`` file under *root*, skipping dot folders and anything that resolves outside it."""
    seen = 0
    for folder, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.startswith(".") or not name.lower().endswith(".md"):
                continue
            path = Path(folder) / name
            if path.is_symlink() and not inside(root, path):
                continue
            seen += 1
            if seen > MAX_FILES:
                return
            yield path


def _read(path: Path) -> str:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return ""
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""


def _snippet(body: str, terms: list[str]) -> str:
    lowered = body.lower()
    hits = [index for term in terms if (index := lowered.find(term)) != -1]
    start = max(0, min(hits) - 60) if hits else 0
    text = " ".join(body[start:start + SNIPPET_CHARS + 40].split())
    return ("…" if start else "") + text[:SNIPPET_CHARS] + ("…" if len(text) > SNIPPET_CHARS else "")


def search(root: Optional[Path], query: str, limit: int = 8) -> list[dict[str, Any]]:
    """``[{path, title, snippet}]`` best first. Every query word must appear in the note (title, path or
    body); title and path matches count most. ``path`` is relative to the wiki root."""
    if root is None:
        raise WikiError("no wiki is configured (assist.capture.wiki_path)")
    terms = [term for term in re.findall(r"[\w'-]+", str(query or "").lower()) if len(term) > 1][:12]
    if not terms:
        return []
    limit = max(1, min(int(limit or 8), MAX_LIMIT))
    scored = []
    for path in iter_notes(root):
        content = _read(path)
        if not content:
            continue
        relative = path.relative_to(root).as_posix()
        title = note_title(content, path.stem)
        _front, body = split_frontmatter(content)
        head, lowered = f"{title} {relative}".lower(), content.lower()
        if not all(term in lowered or term in head for term in terms):
            continue
        score = sum(10 * head.count(term) + min(lowered.count(term), 8) for term in terms)
        scored.append((-score, relative, title, _snippet(body, terms)))
    scored.sort()
    return [{"path": relative, "title": title, "snippet": snippet} for _score, relative, title, snippet in scored[:limit]]


def read(root: Optional[Path], relative: str, max_chars: int = READ_CHARS) -> dict[str, Any]:
    """``{path, title, content, truncated}`` for one note."""
    if root is None:
        raise WikiError("no wiki is configured (assist.capture.wiki_path)")
    path = resolve_note(root, relative)
    content = _read(path)
    limit = max(500, min(int(max_chars or READ_CHARS), READ_CHARS))
    return {"path": path.relative_to(root).as_posix(), "title": note_title(content, path.stem),
            "content": content[:limit], "truncated": len(content) > limit}
