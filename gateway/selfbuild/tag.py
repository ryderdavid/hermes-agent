"""The ``@Hermes`` mention that starts a self-build run (``docs/self-build-protocol.md`` §1).

Pure text logic. A message is a request only when, after trimming, it *starts with* ``@Hermes``
followed by end of text, whitespace, ``,`` or ``:``. A mention anywhere else is ordinary text,
and so is one inside a code fence.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

_MENTION = re.compile(r"@hermes(?=$|[\s,:])", re.IGNORECASE)
_HINTS = {
    "app": "app", "android": "app", "compose": "app",
    "gateway": "gateway", "server": "gateway", "agent": "gateway", "dashboard": "gateway",
}
_HINT = re.compile(r"([A-Za-z]+)(?=$|[\s,:])")
_FENCE = re.compile(r"^\s*(```|~~~)")


@dataclass(frozen=True)
class TagRequest:
    """A parsed tag: ``text`` is the whole trimmed message, ``body`` what follows the mention
    (and the routing hint), ``hint`` the target the owner named, if any."""

    text: str
    body: str
    hint: Optional[str]


def parse_tag(text: object) -> Optional[TagRequest]:
    """The self-build request *text* makes, or ``None`` for ordinary text."""
    if not isinstance(text, str):
        return None
    trimmed = text.strip()
    if not trimmed or _FENCE.match(trimmed) or trimmed.startswith("`"):
        return None
    mention = _MENTION.match(trimmed)
    if mention is None:
        return None
    rest = trimmed[mention.end():].lstrip(" \t,:").lstrip()
    hint = None
    word = _HINT.match(rest)
    if word is not None and word.group(1).lower() in _HINTS:
        after = rest[word.end():]
        # "@Hermes app: ..." and "@Hermes gateway" name a target. "@Hermes app crashes on
        # rotate" also does: the word still says which side, and stays out of the title.
        hint = _HINTS[word.group(1).lower()]
        rest = after.lstrip(" \t,:").lstrip()
    return TagRequest(text=trimmed, body=rest.strip(), hint=hint)
