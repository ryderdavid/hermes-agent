"""Limits of the surface contract (docs/ui-surfaces.md §8)."""

import re

SCHEMA = 1
MAX_PAYLOAD_BYTES = 262144
MAX_ACTION_CONTEXT_BYTES = 16384
MAX_REVISIONS_PER_SURFACE = 50
MAX_SURFACES_PER_CONVERSATION = 200
MAX_TITLE_CHARS = 200
MAX_FALLBACK_CHARS = 4000
# Remembered ``ui.surface.action`` request ids per conversation (idempotent retries).
MAX_ACTION_RECORDS_PER_CONVERSATION = 200
# Blocks in a surface's ``size_hint``; a surface that needs more is sent without one.
MAX_SIZE_HINT_BLOCKS = 64

NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
SURFACE_ID_RE = re.compile(r"s_[0-9a-f]{12}")

# Canvas (docs/ui-surfaces.md, part "Canvas"). The names in ``CANVAS_LIMIT_NAMES`` are the ``limit``
# values of a ``limit_exceeded`` refusal.
CANVAS_MAX_ELEMENTS = 500
CANVAS_MAX_DOCUMENT_BYTES = 262144
CANVAS_MAX_OPS_PER_BATCH = 200
CANVAS_MAX_IMAGES = 20
CANVAS_MAX_IMAGE_BYTES = 5242880
CANVAS_IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp")
CANVAS_MAX_LABEL_CHARS = 500
CANVAS_MAX_DATA_BYTES = 2048
CANVAS_MAX_CHANGED_IDS = 50
CANVAS_LIMITS = {
    "elements": CANVAS_MAX_ELEMENTS, "document bytes": CANVAS_MAX_DOCUMENT_BYTES,
    "operations per batch": CANVAS_MAX_OPS_PER_BATCH, "images per canvas": CANVAS_MAX_IMAGES,
    "image bytes": CANVAS_MAX_IMAGE_BYTES, "image types": list(CANVAS_IMAGE_TYPES),
    "surfaces per conversation": MAX_SURFACES_PER_CONVERSATION}
ELEMENT_ID_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
# The only image ids this gateway issues and stores: ``img_`` and the first 16 hex digits of the SHA-256.
IMAGE_ID_RE = re.compile(r"img_[0-9a-f]{16}")
