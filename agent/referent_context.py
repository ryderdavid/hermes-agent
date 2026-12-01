"""The ``[viewing artifact]`` / ``[viewing surface]`` block the Android app appends to a sent message.

openspec ``contextual-visual-replies`` D5: the app sends ``<owner's words>\\n\\n[viewing artifact]\\n
project: …\\nartifact: …\\nrevision: N\\nhead: yes|no`` so the model knows what was on screen. The block
is model-facing context, not something the owner typed, so automatic titles and list previews must use
the owner's exact words. The pattern mirrors the app's ``stripReferentContext``
(``lib/core/artifacts/design_artifact.dart``, gen60) exactly: only a trailing, well-formed block is removed,
and the words before it are returned byte-for-byte.
"""

from __future__ import annotations

import re

_HEADERS = ("[viewing artifact]", "[viewing surface]")
# Only the fields the app writes; a block with any other field is the owner's own words and is kept.
_KEYS = ("project", "artifact", "revision", "head", "surface")
_KEY = "(?:" + "|".join(_KEYS) + ")"
# App: '\n\n\[viewing (?:artifact|surface)\]\n(?:<keys>: [^\n]*(?:\n|$)){1,4}$' (Dart $ = end of input).
_TRAILING_BLOCK = re.compile(r"\n\n\[viewing (?:artifact|surface)\]\n(?:" + _KEY + r": [^\n]*(?:\n|\Z)){1,4}\Z")
# A head-truncated block body: complete known-field lines, then at most a partial one.
_PARTIAL_LINES = re.compile(r"(?:" + _KEY + r": [^\n]*\n){0,3}")
_PARTIAL_LAST = re.compile(r"(?:" + _KEY + r":(?: [^\n]*)?)?")


def _partial_body(body: str) -> bool:
    lines = _PARTIAL_LINES.match(body)
    rest = body[lines.end():]
    if "\n" in rest:
        return False
    return bool(_PARTIAL_LAST.fullmatch(rest)) or any(key.startswith(rest) for key in _KEYS)


def strip_referent_context(text: str) -> str:
    """*text* without a trailing referent block; unchanged when it has none."""
    if not isinstance(text, str) or "\n\n[viewing " not in text:
        return text
    match = _TRAILING_BLOCK.search(text)
    return text[:match.start()] if match else text


def strip_truncated_referent_context(text: str) -> str:
    """Like :func:`strip_referent_context` for a HEAD of a message cut at a fixed length, where the block
    may itself be cut short. Only a tail that is a prefix of a well-formed block is removed."""
    if not isinstance(text, str):
        return text
    full = strip_referent_context(text)
    if full != text:
        return full
    start = text.rfind("\n\n[")
    if start < 0:
        return text
    tail = text[start + 2:]
    for header in _HEADERS:
        if len(tail) >= 2 and header.startswith(tail):  # cut inside the header itself
            return text[:start]
        if tail.startswith(header + "\n") and _partial_body(tail[len(header) + 1:]):
            return text[:start]
    return text
