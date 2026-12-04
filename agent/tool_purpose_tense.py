"""The finished form of a tool purpose: "Reading gateway.log" becomes "Read gateway.log".

Clients show a running call's purpose ("Searching the web") and, once it finishes, the same row in the past
tense ("Searched the web"). Every purpose Hermes ships starts with an "-ing" word (``clean_purpose`` refuses
anything else), so only that first word changes. Irregular verbs come from a table; the rest drop "ing" and
add "ed", which also restores a silent "e" ("Updating" → "Updated"). A word the rules cannot place is kept
as it is: a present-tense label on a finished row is better than a wrong verb.

English only, like the purposes themselves.
"""

from __future__ import annotations

_IRREGULAR = {
    "being": "was", "beginning": "began", "betting": "bet", "bidding": "bid", "breaking": "broke",
    "bringing": "brought", "broadcasting": "broadcast", "building": "built", "buying": "bought",
    "casting": "cast", "catching": "caught", "choosing": "chose", "coming": "came", "costing": "cost",
    "cutting": "cut", "dealing": "dealt", "digging": "dug", "doing": "did", "drawing": "drew",
    "driving": "drove", "eating": "ate", "feeding": "fed", "feeling": "felt", "fighting": "fought",
    "finding": "found", "fitting": "fit", "forgetting": "forgot", "freezing": "froze", "getting": "got",
    "giving": "gave", "going": "went", "growing": "grew", "hanging": "hung", "hearing": "heard",
    "hiding": "hid", "hitting": "hit", "holding": "held", "keeping": "kept", "knowing": "knew",
    "laying": "laid", "leading": "led", "leaving": "left", "letting": "let", "lighting": "lit",
    "losing": "lost", "making": "made", "meaning": "meant", "meeting": "met", "outputting": "output",
    "overwriting": "overwrote", "paying": "paid", "putting": "put", "quitting": "quit", "reading": "read",
    "rebuilding": "rebuilt", "rereading": "reread", "rerunning": "reran", "resetting": "reset",
    "rewriting": "rewrote", "riding": "rode", "ringing": "rang", "rising": "rose", "running": "ran",
    "saying": "said", "seeing": "saw", "seeking": "sought", "selling": "sold", "sending": "sent",
    "setting": "set", "shaking": "shook", "shooting": "shot", "showing": "showed", "shutting": "shut",
    "singing": "sang", "sitting": "sat", "sleeping": "slept", "sliding": "slid", "speaking": "spoke",
    "spending": "spent", "splitting": "split", "spreading": "spread", "standing": "stood",
    "stealing": "stole", "sticking": "stuck", "striking": "struck", "swimming": "swam",
    "swinging": "swung", "taking": "took", "teaching": "taught", "telling": "told", "thinking": "thought",
    "throwing": "threw", "understanding": "understood", "undoing": "undid", "upholding": "upheld",
    "upsetting": "upset", "waking": "woke", "wearing": "wore", "winding": "wound", "winning": "won",
    "withdrawing": "withdrew", "writing": "wrote",
}
_VOWELS = set("aeiou")


def past_verb(word: str) -> str:
    """The past tense of one "-ing" word, keeping its leading capital; ``word`` itself when unsure."""
    lower = word.lower()
    if not (lower.isalpha() and lower.endswith("ing") and len(lower) > 4):
        return word
    done = _IRREGULAR.get(lower)
    if done is None:
        base = lower[:-3]
        if base.endswith("e"):                       # agreeing → agreed
            done = base + "d"
        elif base.endswith("y") and len(base) > 1 and base[-2] not in _VOWELS:
            done = base[:-1] + "ied"                 # copying → copied
        elif len(base) < 2:
            return word
        else:
            done = base + "ed"                       # checking → checked, updating → updated
    return done[0].upper() + done[1:] if word[0].isupper() else done


def past_tense(purpose: str) -> str:
    """``purpose`` with its first word in the past tense ("Searching the web" → "Searched the web")."""
    if not isinstance(purpose, str) or not purpose.strip():
        return ""
    first, sep, rest = purpose.partition(" ")
    return past_verb(first) + sep + rest


def with_done(fields: dict) -> dict:
    """``fields`` plus ``purpose_done`` when it carries a purpose."""
    purpose = fields.get("purpose") if isinstance(fields, dict) else None
    if not purpose:
        return fields
    done = past_tense(purpose)
    return {**fields, "purpose_done": done} if done else fields
