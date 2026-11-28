"""Images placed on a canvas (docs/ui-surfaces.md, part "Canvas").

Stored as files under the gateway's home, one directory per conversation and canvas:
``<home>/canvas_images/<conversation>/<surface_id>/<image_id>.<ext>``. The type is decided by the file's
first bytes, never by a name or a declared type, and only PNG, JPEG and WebP are kept. An id is issued
here (``img_`` and 16 hex digits of the content's SHA-256), so storing the same bytes twice gives the same id.
"""

from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path
from typing import Iterable

from . import canvas
from .limits import CANVAS_MAX_IMAGE_BYTES, CANVAS_MAX_IMAGES, IMAGE_ID_RE, SURFACE_ID_RE

DIRECTORY = "canvas_images"
# An unplaced image this young is an upload whose ``create`` has not arrived yet: it is not pruned.
UNPLACED_GRACE_SECONDS = 600.0
_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
_SAFE_SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,95}")


def sniff(data: bytes) -> str | None:
    """The image type *data* really is, or ``None`` when it is not one a canvas keeps."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def image_directory(home: Path, conversation: str, surface_id: str) -> Path:
    """Where one canvas keeps its images. A conversation id that is not a plain file name is hashed."""
    if not SURFACE_ID_RE.fullmatch(surface_id):
        raise ValueError("not a surface id")
    segment = conversation if _SAFE_SEGMENT.fullmatch(conversation) else \
        "h_" + hashlib.sha256(conversation.encode("utf-8")).hexdigest()[:32]
    return Path(home) / DIRECTORY / segment / surface_id


class ImageStore:
    """The images of one canvas."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def _find(self, image_id: str) -> Path | None:
        if not isinstance(image_id, str) or not IMAGE_ID_RE.fullmatch(image_id) or not self._directory.is_dir():
            return None
        return next((path for path in sorted(self._directory.glob(f"{image_id}.*")) if path.is_file()), None)

    def ids(self) -> list[str]:
        if not self._directory.is_dir():
            return []
        return sorted({path.stem for path in self._directory.iterdir() if IMAGE_ID_RE.fullmatch(path.stem)})

    def exists(self, image_id: str) -> bool:
        return self._find(image_id) is not None

    def get(self, image_id: str) -> tuple[bytes, str] | None:
        """``(bytes, content type)`` of a stored image; the type is sniffed again from what is on disk."""
        if (path := self._find(image_id)) is None:
            return None
        data = path.read_bytes()
        kind = sniff(data)
        return (data, kind) if kind else None

    def delete(self, image_id: str) -> None:
        if (path := self._find(image_id)) is not None:
            path.unlink(missing_ok=True)

    def _prune_unplaced(self, placed: Iterable[str]) -> None:
        keep, cutoff = set(placed), time.time() - UNPLACED_GRACE_SECONDS
        for image_id in self.ids():
            path = self._find(image_id)
            if image_id not in keep and path is not None and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)

    def put(self, data: bytes, placed: Iterable[str] = ()) -> tuple[str, str, bool]:
        """Store *data*; returns ``(image_id, content type, newly stored)``. *placed* are the image ids
        the canvas document uses now: at the limit, older stored images it no longer uses make room.
        Raises :class:`canvas.CanvasRefused` (``limit_exceeded``) for a size, type or count over the limit."""
        if len(data) > CANVAS_MAX_IMAGE_BYTES:
            raise canvas.limit_exceeded("image bytes")
        if (kind := sniff(data)) is None:
            raise canvas.limit_exceeded("image types")
        image_id = "img_" + hashlib.sha256(data).hexdigest()[:16]
        if self.exists(image_id):
            return image_id, kind, False
        if len(self.ids()) >= CANVAS_MAX_IMAGES:
            self._prune_unplaced(placed)
        if len(self.ids()) >= CANVAS_MAX_IMAGES:
            raise canvas.limit_exceeded("images per canvas")
        self._directory.mkdir(parents=True, exist_ok=True)
        target = self._directory / f"{image_id}.{_EXTENSIONS[kind]}"
        partial = target.with_name(target.name + ".part")
        partial.write_bytes(data)
        partial.replace(target)
        return image_id, kind, True


def remove_directory(home: Path, conversation: str, surface_id: str) -> bool:
    """Delete every image of one canvas, and its conversation's directory once that is empty. ``True`` when
    files were removed. For a canvas whose session was deleted (``SurfaceStore.deleted``)."""
    import shutil
    try:
        directory = image_directory(home, conversation, surface_id)
    except ValueError:
        return False
    existed = directory.is_dir()
    shutil.rmtree(directory, ignore_errors=True)
    try:
        directory.parent.rmdir()  # only when no other canvas of the conversation keeps images
    except OSError:
        pass
    return existed

