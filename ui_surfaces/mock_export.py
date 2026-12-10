"""Standalone export of a mock, on the owner's request only (openspec mock-studio MS9, tasks 2.8).

One self-contained HTML file: the sanitized fragment serialized again, the target pack's CSS inlined from the
bundled Studio packs, the model stylesheet, a content policy with ``script-src 'none'`` and no script at all.
It shows the populated state. It is written under the Hermes home's document cache and delivered as an
ordinary HTML artifact through a ``MEDIA:`` line. It is derived from the stored revision and can be rebuilt.
"""

from __future__ import annotations

import html as html_lib
import re
from pathlib import Path

from . import mock
from .mock_posters import BUNDLE_DIR

CSP = ("default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; "
       "form-action 'none'")
# Content of another state hides, as the Studio's populated view shows it.
_STATE_CSS = '[data-state]:not([data-state="populated"]) { display: none !important; }'


def pack_css(pack: str, bundle: Path | None = None) -> str | None:
    """The bundled pack's stylesheet, or ``None`` when this gateway carries no Studio bundle."""
    path = (BUNDLE_DIR if bundle is None else bundle) / "packs" / mock.PACKS[pack]
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _style_text(css: str) -> str:
    # Inside <style> only "</style" could end the element early; "<" as a CSS escape keeps every value.
    return css.replace("<", "\\3c ")


def standalone_html(*, title: str, payload: dict, bundle: Path | None = None) -> tuple[str, bool]:
    """``(document, pack css included)``."""
    pack = payload.get("pack") or "android-m3e"
    packed = pack_css(pack, bundle)
    css = "\n".join(part for part in (packed or "", mock.serialize_css(payload.get("rules") or []), _STATE_CSS) if part)
    document = (
        "<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<meta http-equiv=\"Content-Security-Policy\" content=\"{CSP}\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html_lib.escape(title)}</title><style>\n{_style_text(css)}\n</style></head>"
        f"<body class=\"pk-root\" data-pack=\"{html_lib.escape(pack)}\" data-width-class=\"compact\">"
        f"{mock.serialize_html(payload.get('tree') or [])}</body></html>\n")
    return document, packed is not None


def export_path(home: Path, name: str, revision: int) -> Path:
    safe = re.sub(r"[^a-z0-9_-]", "-", name)
    return home / "cache" / "documents" / "mocks" / f"{safe}-r{revision}.html"


def export(surface, home: Path, bundle: Path | None = None) -> dict:
    """Write the export of *surface*'s current revision; the tool result's ``path``, ``media`` and a note
    when the pack CSS could not be inlined."""
    document, packed = standalone_html(title=surface.title, payload=surface.payload, bundle=bundle)
    path = export_path(home, surface.name, surface.revision)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(document, encoding="utf-8")
    out = {"path": str(path), "media": f"MEDIA:{path}", "export_bytes": len(document.encode("utf-8"))}
    if not packed:
        out["export_note"] = "This gateway carries no Studio pack styles, so the file has the mock's own styles only."
    return out
