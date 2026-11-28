"""Which local files a canvas may look at (docs/ui-surfaces.md, part "Canvas").

Two things read a path the model or a document names: attaching an image to a canvas, and the facts of an
``artifact`` card. Both go through :func:`resolve_allowed`, which follows the rules local media already
has: no control characters in the path, never a credential file, and only inside the allowed roots: the
session's working directory (when the terminal runs on this host) and the gateway home's media caches.
"""

from __future__ import annotations

import os
from pathlib import Path


def allowed_roots(cwd: str | None) -> list[Path]:
    from tools.image_source import _is_local_terminal_backend, _media_cache_roots
    roots = list(_media_cache_roots())
    if cwd and _is_local_terminal_backend():
        roots.insert(0, Path(cwd))
    return roots


def resolve_allowed(path: str, cwd: str | None) -> Path | None:
    """The real path *path* names when it lies inside an allowed root and is not a credential file,
    else ``None``. Symlinks and ``..`` are followed before the check."""
    from agent.file_safety import get_read_block_error
    from tools.path_security import has_unsafe_path_chars
    if not isinstance(path, str) or not path.strip() or has_unsafe_path_chars(path):
        return None
    candidate = Path(os.path.expanduser(path.strip()))
    if not candidate.is_absolute():
        if not cwd:
            return None
        candidate = Path(cwd) / candidate
    try:
        real = candidate.resolve()
        inside = any(real.is_relative_to(root.resolve()) for root in allowed_roots(cwd))
    except (OSError, RuntimeError, ValueError):
        return None
    try:
        blocked = not inside or bool(get_read_block_error(str(real)))
    except (OSError, RuntimeError, ValueError):  # a guard that cannot answer does not open the file
        blocked = True
    return None if blocked else real


def read_image_file(path: str, cwd: str | None, cap: int) -> bytes | None:
    """The bytes of an allowed local file of at most *cap* bytes; ``None`` when the path is not allowed or
    is not a file. Raises ``tools.image_source.SourceTooLarge`` past the cap (checked while reading)."""
    from tools.image_source import _read_host_bytes_bounded
    real = resolve_allowed(path, cwd)
    if real is None or not real.is_file():
        return None
    return _read_host_bytes_bounded(real, str(real), cap)
