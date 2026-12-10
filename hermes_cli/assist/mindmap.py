"""Mind maps: notes in the wiki's mind-map folder, plus the two model helpers that grow them.

A mind map is a Markdown note: frontmatter with ``hermes-mindmap: 1`` (and optional ``fold`` / ``side``
maps keyed by node path), an ``# H1`` root and a nested ``- `` bullet list. A note's ``hash`` is the
SHA-256 of its content; ``nodes`` is its bullet lines plus one for the root.

Files live in ``<wiki>/<assist.mindmap.folder>`` only. A put replaces a note only when the caller's
``base_hash`` matches what is on disk, and never touches a file that is not a mind map. A delete moves
the file to the vault's ``.trash`` folder (the vault is the nearest folder at or above the wiki that
holds ``.obsidian``; without one, the wiki itself).
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from . import llm, transcript, wiki
from .models import WRITE_TASK

KIND = "mindmap"
MARKER = "hermes-mindmap"
MAX_CONTENT_BYTES = 1024 * 1024
MAX_NODES = 40
MAX_LEVELS = 4
NODE_CHARS = 80
_MARKER_LINE = re.compile(rf"^{MARKER}\s*:\s*\S", re.MULTILINE)
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*\S)\s*$")
_NAME_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')

_EXPAND_SYSTEM = """You help grow a mind map. Given the map's root, the path to one node, that node's siblings and its current children, propose new children for the node. Reply with one JSON object and nothing else:

{"children": [{"text": "a short phrase, at most 6 words", "note": "optional: one sentence of detail"}]}

Give 3 to 6 children. Each must be a distinct idea that belongs under the node. Never repeat or rephrase a sibling or an existing child. No numbering, no trailing punctuation."""

_FROM_CHAT_SYSTEM = """Turn a chat into a mind map outline. Reply with one JSON object and nothing else:

{"title": "at most 8 words naming the map's root", "nodes": [{"text": "short phrase", "children": [{"text": "…", "children": []}]}]}

At most 40 nodes in total and at most 3 levels under the root. Short phrases, not sentences. Group by topic, not by the order things were said. Leave out chit-chat."""


class NoteError(ValueError):
    """A notes request that cannot be served; ``code`` is the RPC error code."""

    def __init__(self, message: str, code: int = 4002):
        super().__init__(message)
        self.code = code


class NoteConflict(Exception):
    """``base_hash`` no longer matches (or names a note that changed hands); carries the current note."""

    def __init__(self, content: str, content_hash: str):
        super().__init__("the note changed since it was read")
        self.content, self.hash = content, content_hash


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def is_mindmap(content: str) -> bool:
    front, _body = wiki.split_frontmatter(content)
    return bool(_MARKER_LINE.search(front))


def node_count(content: str) -> int:
    _front, body = wiki.split_frontmatter(content)
    return 1 + sum(1 for line in body.splitlines() if _BULLET.match(line))


def check_kind(kind: Any) -> None:
    if kind != KIND:
        raise NoteError('kind must be "mindmap"')


def note_name(value: Any) -> str:
    """A note name (the file name without ``.md``): one path segment, no dot prefix, no reserved characters."""
    name = str(value or "").strip()
    if name.lower().endswith(".md"):
        name = name[:-3].rstrip()
    if not name or len(name) > 120 or name.startswith(".") or _NAME_BAD.search(name) or name in (".", ".."):
        raise NoteError("name must be a plain note name (no slashes, no leading dot)")
    return name


def folder_path(root: Optional[Path], folder: str) -> Path:
    if root is None:
        raise NoteError("no wiki is configured (assist.capture.wiki_path)", 4004)
    path = root / folder
    if path.is_symlink() or not wiki.inside(root, path):
        raise NoteError("the mind map folder must be a folder inside the wiki", 4004)
    return path


def _note_path(root: Optional[Path], folder: str, name: Any) -> Path:
    path = folder_path(root, folder) / f"{note_name(name)}.md"
    if path.is_symlink():
        raise NoteError("no such mind map", 4004)
    return path


def _read(path: Path) -> Optional[str]:
    try:
        if path.stat().st_size > MAX_CONTENT_BYTES:
            return None
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None


def list_notes(root: Optional[Path], folder: str) -> list[dict[str, Any]]:
    """Mind maps in the folder, newest first: ``{name, title, modified_at, hash, nodes}``
    (``modified_at`` in Unix seconds)."""
    path = folder_path(root, folder)
    notes = []
    for entry in sorted(path.glob("*.md")) if path.is_dir() else []:
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_file():
            continue
        content = _read(entry)
        if content is None or not is_mindmap(content):
            continue
        notes.append({"name": entry.stem, "title": wiki.note_title(content, entry.stem),
                      "modified_at": entry.stat().st_mtime, "hash": content_hash(content),
                      "nodes": node_count(content)})
    notes.sort(key=lambda note: -note["modified_at"])
    return notes


def get_note(root: Optional[Path], folder: str, name: Any) -> dict[str, Any]:
    path = _note_path(root, folder, name)
    content = _read(path) if path.is_file() else None
    if content is None or not is_mindmap(content):
        raise NoteError("no such mind map", 4004)
    return {"name": path.stem, "content": content, "hash": content_hash(content)}


def put_note(root: Optional[Path], folder: str, name: Any, content: Any, base_hash: Optional[str] = None) -> dict[str, Any]:
    """Create or replace a mind map. Without ``base_hash`` the note must not exist yet; with it, the note
    on disk must still have that hash. Otherwise :class:`NoteConflict` and nothing is written."""
    if not isinstance(content, str) or len(content.encode("utf-8")) > MAX_CONTENT_BYTES:
        raise NoteError("content must be text of at most 1 MiB")
    if not is_mindmap(content):
        raise NoteError(f"content must be a mind map note (frontmatter with {MARKER}: 1)")
    path = _note_path(root, folder, name)
    current = _read(path) if path.is_file() else None
    if path.exists() and (current is None or not is_mindmap(current)):
        raise NoteError("a note with that name exists and is not a mind map", 4009)
    if current is not None and base_hash != content_hash(current):
        raise NoteConflict(current, content_hash(current))
    if current is None and base_hash:
        raise NoteConflict("", "")  # the note the caller edited is gone
    path.parent.mkdir(exist_ok=True)
    if current is None:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            other = _read(path) or ""
            raise NoteConflict(other, content_hash(other)) from None
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
    else:
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".mindmap-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            os.replace(temp, path)
        except BaseException:
            with_suppress_unlink(temp)
            raise
    return {"name": path.stem, "hash": content_hash(content)}


def with_suppress_unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def vault_root(root: Path) -> Path:
    """The Obsidian vault holding the wiki: the nearest folder at or above *root* with ``.obsidian``."""
    for folder in (root, *root.parents):
        if (folder / ".obsidian").is_dir():
            return folder
    return root


def delete_note(root: Optional[Path], folder: str, name: Any) -> Path:
    """Move a mind map to the vault's ``.trash`` (a free name there); returns where it went."""
    path = _note_path(root, folder, name)
    content = _read(path) if path.is_file() else None
    if content is None or not is_mindmap(content):
        raise NoteError("no such mind map", 4004)
    trash = vault_root(root) / ".trash"  # type: ignore[arg-type]
    trash.mkdir(exist_ok=True)
    for number in range(1, 1000):
        target = trash / (path.name if number == 1 else f"{path.stem} {number}.md")
        if not target.exists():
            os.rename(path, target)
            return target
    raise NoteError("the trash folder has too many notes with that name", 5008)


# ── model helpers ────────────────────────────────────────────────────────────────────────────

def _phrase(value: Any) -> str:
    return transcript.clip(str(value or "").strip().lstrip("-*+ ").rstrip(".;,"), NODE_CHARS)


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def expand(root_text: str, path: list[str], siblings: list[str], children: list[str], *, chat: str = "",
           route: Optional[Mapping[str, str]] = None, can_write: bool = True,
           deadline_s: float = llm.WRITE_DEADLINE_S, call: Optional[Callable[..., Any]] = None) -> list[dict[str, str]]:
    """Up to 6 new children for the node at *path*, none repeating a sibling or child. ``[]`` when the
    model did not answer."""
    if not can_write:
        return []
    user = (f"Root: {transcript.clip(root_text, 200)}\nPath to the node: {' > '.join(_phrase(p) for p in path) or '(the root)'}\n"
            f"Siblings: {'; '.join(_phrase(s) for s in siblings[:40]) or '(none)'}\n"
            f"Current children: {'; '.join(_phrase(c) for c in children[:40]) or '(none)'}")
    if chat:
        user += f"\n\nThe chat this map belongs to, for context:\n{chat}"
    reply = llm.json_object(llm.ask(WRITE_TASK, route, _EXPAND_SYSTEM, user, deadline_s=deadline_s, max_tokens=500, call=call))
    taken = {_key(text) for text in (*siblings, *children, *(path[-1:] or [root_text]))}
    out: list[dict[str, str]] = []
    for value in (reply or {}).get("children") or []:
        text = _phrase(value.get("text") if isinstance(value, Mapping) else value)
        if not text or _key(text) in taken:
            continue
        taken.add(_key(text))
        child = {"text": text}
        if isinstance(value, Mapping) and (note := transcript.clip(str(value.get("note") or ""), 240)):
            child["note"] = note
        out.append(child)
        if len(out) == 6:
            break
    return out


def _outline(nodes: Any, level: int, budget: list[int]) -> list[str]:
    lines: list[str] = []
    for node in nodes if isinstance(nodes, list) else []:
        if budget[0] <= 0:
            break
        text = _phrase(node.get("text") if isinstance(node, Mapping) else node)
        if not text:
            continue
        budget[0] -= 1
        lines.append(f"{'  ' * (level - 1)}- {text}")
        if isinstance(node, Mapping) and level < MAX_LEVELS - 1:
            lines.extend(_outline(node.get("children"), level + 1, budget))
    return lines


def note_markdown(title: str, bullet_lines: list[str]) -> str:
    return "\n".join(["---", f"{MARKER}: 1", "---", "", f"# {title}", "", *bullet_lines, ""])


def from_chat(turns: list[dict[str, Any]], *, title: str = "", route: Optional[Mapping[str, str]] = None,
              can_write: bool = True, deadline_s: float = llm.WRITE_DEADLINE_S,
              call: Optional[Callable[..., Any]] = None) -> dict[str, str]:
    """``{title, markdown}``: the chat as a mind map note of at most 40 nodes on at most 4 levels (the
    root is level 1). Fallback: the root with the user's prompts as its children."""
    reply = None
    if can_write and turns:
        user = (f"Chat title: {transcript.clip(title, 120) or '(untitled)'}\n\nChat:\n"
                f"{transcript.render(turns, max_chars=16000, per_turn=2000)}")
        reply = llm.json_object(llm.ask(WRITE_TASK, route, _FROM_CHAT_SYSTEM, user, deadline_s=deadline_s,
                                        max_tokens=1500, call=call))
    root = _phrase((reply or {}).get("title")) or _phrase(title) or "Chat"
    lines = _outline((reply or {}).get("nodes"), 1, [MAX_NODES - 1])
    if not lines:
        prompts = [turn["text"] for turn in turns if turn["role"] == "user"][:12]
        lines = [f"- {_phrase(prompt.splitlines()[0])}" for prompt in prompts if prompt.strip()]
    return {"title": root, "markdown": note_markdown(root, lines)}
