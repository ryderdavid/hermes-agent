"""Which model actually answered an Antigravity ACP turn, from agy's own conversation store.

``agy acp`` reports no served model on the wire: ``session/prompt`` results and ``session/update``
notifications carry only what was configured. agy does record it, per reply, in its conversation database
``<conversations>/<sessionId>.db`` (the ACP ``sessionId`` is the conversation id):

- ``gen_metadata.data`` field 1 holds the base model (1.19, ``gemini-4-carbon``) and its label
  (1.21, ``Gemini 4 Carbon (Medium)``); field 3.28 the configured combined ID.
- ``steps.metadata`` field 20.3 names the ``gen_metadata`` row a step came from; a step without it keeps
  the previous step's row (0 before any).

A turn's replies are the ``gen_metadata`` rows its new steps point at and no earlier step did, so earlier
turns in a long-lived session never count. The database is opened read-only: agy keeps it (and its WAL) open between turns.

The conversations folder follows the ``agy acp`` child's environment: ``ANTIGRAVITY_CLI_CONFIG_DIR`` /
``ANTIGRAVITY_CONFIG_DIR`` (the app-data folder itself), else ``GEMINI_HOME``, else ``HOME/.gemini``, under
``antigravity-cli`` (the standalone CLI) or ``antigravity-acp`` (the registry ACP server).

``scan_log`` reads the session's own ``--log-file`` for capacity and retry lines agy keeps off the
JSON-RPC stream. Display only: nothing here reaches a model's context.
"""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

APP_DIRS = ("antigravity-cli", "antigravity-acp")
_SESSION_ID = re.compile(r"[0-9A-Za-z-]{8,64}")
_EFFORT = re.compile(r"\((low|medium|high|xhigh)\)\s*$", re.IGNORECASE)
# glog severity E (error) / W (warning) lines that say the backend refused, throttled or retried. A guess
# from agy's message wording ("No capacity available for model ..."); unmatched errors are not reported.
_LOG_LINE = re.compile(r"^[EW]\d{4} ")
_LOG_TROUBLE = re.compile(r"no capacity|resource.?exhausted|quota|rate.?limit|\b(429|503)\b|unavailable|retry",
                          re.IGNORECASE)
_LOG_PREFIX = re.compile(r"^[EW][\d :.]+\d+ [\w./-]+:\d+\] ")
MAX_LOG_WARNINGS = 3


# --- protobuf (just enough to read agy's records) ---------------------------------------------------

def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = value = 0
    while True:
        if i >= len(buf):
            raise ValueError("truncated varint")
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            return value, i


def _length_delimited(buf: bytes, i: int) -> tuple[bytes, int]:
    size, i = _varint(buf, i)
    if i + size > len(buf):
        raise ValueError("truncated field")
    return buf[i:i + size], i + size


# Wire type -> reader returning (value or None to skip, next offset).
_READERS: dict[int, Callable[[bytes, int], tuple[Any, int]]] = {
    0: _varint, 1: lambda buf, i: (None, i + 8), 2: _length_delimited, 5: lambda buf, i: (None, i + 4),
}


def pb_fields(buf: bytes) -> dict[int, list]:
    """One protobuf message's fields: number -> values (ints for varints, bytes for length-delimited).
    Fixed-width fields are skipped. Raises ValueError on bytes that are not a message."""
    fields: dict[int, list] = {}
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        number, reader = key >> 3, _READERS.get(key & 7)
        if number == 0 or reader is None:
            raise ValueError(f"not a message (field {number}, wire {key & 7})")
        value, i = reader(buf, i)
        if value is not None:
            fields.setdefault(number, []).append(value)
    return fields


def pb_message(fields: dict[int, list], number: int) -> dict[int, list]:
    """The first sub-message at ``number`` (empty when absent or not a message)."""
    for value in fields.get(number, []):
        if isinstance(value, bytes):
            with suppress(ValueError):
                return pb_fields(value)
    return {}


def pb_str(fields: dict[int, list], number: int) -> Optional[str]:
    for value in fields.get(number, []):
        if isinstance(value, bytes):
            try:
                return value.decode("utf-8")
            except UnicodeDecodeError:
                return None
    return None


def pb_int(fields: dict[int, list], number: int) -> Optional[int]:
    return next((v for v in fields.get(number, []) if isinstance(v, int)), None)


# --- where the store is -----------------------------------------------------------------------------

def conversation_dirs(env: Mapping[str, str]) -> list[Path]:
    """Candidate ``conversations`` folders for an ``agy acp`` child started with ``env``, most specific first."""
    roots: list[Path] = []
    for key in ("ANTIGRAVITY_CLI_CONFIG_DIR", "ANTIGRAVITY_CONFIG_DIR"):
        if value := (env.get(key) or "").strip():
            roots.append(Path(value).expanduser())
    gemini = (env.get("GEMINI_HOME") or "").strip()
    home = (env.get("HOME") or "").strip() or str(Path.home())
    for base in ([Path(gemini).expanduser()] if gemini else []) + [Path(home) / ".gemini"]:
        roots += [base / name for name in APP_DIRS]
    seen: list[Path] = []
    for root in roots:
        if (folder := root / "conversations") not in seen:
            seen.append(folder)
    return seen


def find_store(session_id: Optional[str], dirs: Iterable[Path]) -> Optional[Path]:
    if not session_id or not _SESSION_ID.fullmatch(session_id):
        return None
    return next((d / f"{session_id}.db" for d in dirs if (d / f"{session_id}.db").is_file()), None)


# --- reading one turn -------------------------------------------------------------------------------

@dataclass
class TurnModels:
    """The models agy recorded for one turn's replies (``served`` empty when it recorded none)."""

    served: list[str] = field(default_factory=list)
    label: Optional[str] = None
    configured: Optional[str] = None


def _gen_row(data: Any) -> tuple[Optional[str], Optional[str], Optional[str]]:
    try:
        top = pb_fields(bytes(data or b""))
    except ValueError:
        return None, None, None
    gen = pb_message(top, 1)
    return pb_str(gen, 19), pb_str(gen, 21), pb_str(pb_message(top, 3), 28)


def _step_gen(metadata: Any) -> Optional[int]:
    try:
        return pb_int(pb_message(pb_fields(bytes(metadata or b"")), 20), 3)
    except ValueError:
        return None


def step_mark(db: Optional[Path]) -> int:
    """The highest step index in the store (-1 when there is no store or no step): the next turn's floor."""
    if db is None:
        return -1
    with suppress(sqlite3.Error):
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5) as conn:
            row = conn.execute("SELECT MAX(idx) FROM steps").fetchone()
            return int(row[0]) if row and row[0] is not None else -1
    return -1


def read_turn(db: Path, after_step: int) -> tuple[TurnModels, int]:
    """The models behind steps with ``idx > after_step``, and the new step mark. Unreadable -> nothing."""
    turn = TurnModels()
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5) as conn:
            steps = conn.execute("SELECT idx, metadata FROM steps ORDER BY idx").fetchall()
            gens = {idx: _gen_row(data) for idx, data in conn.execute("SELECT idx, data FROM gen_metadata")}
    except sqlite3.Error:
        return turn, after_step
    current, wanted, earlier, mark = 0, [], set(), after_step
    for idx, metadata in steps:
        current = g if (g := _step_gen(metadata)) is not None else current
        if idx <= after_step:
            earlier.add(current)
            continue
        mark = max(mark, idx)
        if current not in wanted:
            wanted.append(current)
    # A new turn's first steps (the user's message) inherit the previous turn's row: never count it again.
    wanted = [g for g in wanted if g not in earlier] or wanted
    labels: list[str] = []
    for g in wanted:
        base, label, configured = gens.get(g, (None, None, None))
        if base and base not in turn.served:
            turn.served.append(base)
        if label and label not in labels:
            labels.append(label)
        turn.configured = configured or turn.configured
    turn.label = labels[-1] if labels else None
    return turn, mark


def effort_of(label: Optional[str]) -> Optional[str]:
    found = _EFFORT.search(label or "")
    return found.group(1).lower() if found else None


def mismatch(served: list[str], label: Optional[str], model: Optional[str], effort: Optional[str]) -> Optional[bool]:
    """True when agy recorded another base model, or another thinking level than the confirmed one; None
    without a record or without a confirmed model to compare."""
    if not served or not model:
        return None
    recorded_effort = effort_of(label)
    return any(m != model for m in served) or bool(effort and recorded_effort and recorded_effort != effort.lower())


# --- agy's log --------------------------------------------------------------------------------------

def scan_log(path: Optional[Path], offset: int) -> tuple[list[str], int]:
    """Capacity and retry lines agy logged after ``offset`` (deduplicated, at most three, prefix stripped)
    and the new offset. A missing log reports nothing."""
    if path is None:
        return [], offset
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read(2_000_000)
            offset = fh.tell()
    except OSError:
        return [], offset
    found: list[str] = []
    for raw in chunk.decode("utf-8", "replace").splitlines():
        if _LOG_LINE.match(raw) and _LOG_TROUBLE.search(raw):
            text = _LOG_PREFIX.sub("", raw).strip()[:240]
            if text and text not in found:
                found.append(text)
    return found[:MAX_LOG_WARNINGS], offset


def log_path_for(directory: Path, pid_hint: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(directory, 0o700)
    return directory / f"agy-acp-{pid_hint}.log"
