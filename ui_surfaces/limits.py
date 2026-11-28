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

NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
SURFACE_ID_RE = re.compile(r"s_[0-9a-f]{12}")
