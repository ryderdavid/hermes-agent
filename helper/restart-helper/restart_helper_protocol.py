"""Request/result protocol shared by the restart helper daemon and its client.

Stdlib only and Python 3.9+ so it runs under the system python3 while the Hermes
environment itself is being replaced. Nothing here runs commands: it names the
spool layout, validates request documents and writes JSON files atomically.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

PROTOCOL_VERSION = 1
TARGETS = ("gateway", "dashboard", "both")
TERMINAL_STATES = frozenset({"succeeded", "failed", "rejected", "timed_out"})
MAX_REQUEST_BYTES = 4096
MAX_REASON_CHARS = 500
MAX_REQUESTED_BY_CHARS = 120
MAX_FUTURE_SKEW_SECONDS = 60.0

ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")

_REQUIRED_KEYS = frozenset({"version", "id", "target", "created_at"})
_OPTIONAL_KEYS = frozenset({"reason", "requested_by", "expected_sha", "expected_ref"})


class InvalidRequest(ValueError):
    """A request document that does not match the v1 schema."""


def default_hermes_home() -> Path:
    """HERMES_HOME, else the per-user default. The helper cannot import hermes_constants
    (it must run without the Hermes environment), so it mirrors that default here."""
    configured = os.environ.get("HERMES_HOME", "").strip()
    return Path(configured) if configured else Path.home() / ".hermes"  # health: allow HX001 -- stdlib-only helper cannot import hermes_constants


@dataclass(frozen=True)
class HelperPaths:
    """Every file the helper and its client touch, rooted at ``<HERMES_HOME>/restart-helper``."""

    root: Path

    @classmethod
    def for_home(cls, hermes_home: Path) -> HelperPaths:
        return cls(Path(hermes_home) / "restart-helper")

    @property
    def requests(self) -> Path:
        return self.root / "requests"

    @property
    def results(self) -> Path:
        return self.root / "results"

    @property
    def quarantine(self) -> Path:
        return self.root / "quarantine"

    @property
    def audit_log(self) -> Path:
        return self.root / "audit.jsonl"

    @property
    def state_file(self) -> Path:
        return self.root / "state.json"

    @property
    def config_file(self) -> Path:
        return self.root / "config.json"

    @property
    def lock_file(self) -> Path:
        return self.root / "daemon.lock"

    def result_path(self, request_id: str) -> Path:
        return self.results / f"{request_id}.json"


def ensure_private_dir(path: Path) -> None:
    """Create *path* (and parents) and force it to mode 0700."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_optional_string(data: dict[str, Any], key: str, limit: int) -> None:
    if key in data and (not isinstance(data[key], str) or len(data[key]) > limit):
        raise InvalidRequest(f"{key} must be a string of at most {limit} characters")


def _check_optional_pattern(data: dict[str, Any], key: str, pattern: re.Pattern[str], what: str) -> None:
    if key in data and not (isinstance(data[key], str) and pattern.match(data[key])):
        raise InvalidRequest(f"{key} must be {what}")


def validate_request(data: Any, *, file_stem: Optional[str] = None) -> dict[str, Any]:
    """Return *data* when it is a valid v1 request, else raise ``InvalidRequest``."""
    if not isinstance(data, dict):
        raise InvalidRequest("request must be a JSON object")
    keys = set(data)
    missing = _REQUIRED_KEYS - keys
    if missing:
        raise InvalidRequest(f"missing keys: {sorted(missing)}")
    unknown = keys - _REQUIRED_KEYS - _OPTIONAL_KEYS
    if unknown:
        raise InvalidRequest(f"unknown keys: {sorted(unknown)}")
    if data["version"] != PROTOCOL_VERSION or isinstance(data["version"], bool):
        raise InvalidRequest(f"version must be {PROTOCOL_VERSION}")
    if not isinstance(data["id"], str) or not ID_RE.match(data["id"]):
        raise InvalidRequest("id must be 8-64 characters of [A-Za-z0-9_-]")
    if file_stem is not None and data["id"] != file_stem:
        raise InvalidRequest("id does not match the request file name")
    if data["target"] not in TARGETS:
        raise InvalidRequest(f"target must be one of {list(TARGETS)}")
    if not _is_number(data["created_at"]):
        raise InvalidRequest("created_at must be a number (epoch seconds)")
    _check_optional_string(data, "reason", MAX_REASON_CHARS)
    _check_optional_string(data, "requested_by", MAX_REQUESTED_BY_CHARS)
    _check_optional_pattern(data, "expected_sha", SHA_RE, "a full 40-character lowercase hex SHA")
    _check_optional_pattern(data, "expected_ref", REF_RE, "a branch or tag name")
    return data


def new_request_id() -> str:
    return uuid.uuid4().hex


def build_request(
    target: str,
    *,
    created_at: float,
    reason: str = "",
    requested_by: str = "agent",
    expected_sha: Optional[str] = None,
    expected_ref: Optional[str] = None,
    request_id: Optional[str] = None,
) -> dict[str, Any]:
    """Assemble and validate a request document."""
    request: dict[str, Any] = {
        "version": PROTOCOL_VERSION,
        "id": request_id or new_request_id(),
        "target": target,
        "created_at": created_at,
        "reason": reason,
        "requested_by": requested_by,
    }
    if expected_sha:
        request["expected_sha"] = expected_sha
    if expected_ref:
        request["expected_ref"] = expected_ref
    return validate_request(request)


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_new_file(path: Path, data: bytes, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        os.write(fd, data)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        path.unlink()
        raise
    os.close(fd)


def atomic_write_json(path: Path, payload: dict[str, Any], *, mode: int = 0o600) -> None:
    """Replace *path* with *payload* so readers see either the old or the new document."""
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    _write_new_file(tmp, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"), mode)
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def submit_request(paths: HelperPaths, request: dict[str, Any]) -> Path:
    """Publish *request* into the spool: exclusive temp file, then a link that never clobbers."""
    validate_request(request)
    ensure_private_dir(paths.root)
    ensure_private_dir(paths.requests)
    final = paths.requests / f"{request['id']}.json"
    tmp = paths.requests / f".{request['id']}.tmp"
    _write_new_file(tmp, (json.dumps(request, sort_keys=True) + "\n").encode("utf-8"), 0o600)
    try:
        os.link(tmp, final)
    finally:
        tmp.unlink()
    _fsync_dir(paths.requests)
    return final


def read_json(path: Path) -> Optional[dict[str, Any]]:
    """Parse a JSON object file; ``None`` when it is missing or not a JSON object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_result(paths: HelperPaths, request_id: str) -> Optional[dict[str, Any]]:
    return read_json(paths.result_path(request_id))
