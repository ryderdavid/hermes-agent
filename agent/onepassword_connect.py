"""A small 1Password Connect client: read one field by ``op://`` reference over Connect's REST API.

Not the ``op`` CLI (it can hang on desktop authorization prompts) and not
``agent/secret_sources/onepassword.py`` (that source caches resolved values in
``op_cache.json``). The value is returned to the caller and never logged, cached or put
in an error message here; errors say what failed, never what was read.

Reference forms: ``op://<vault>/<item>/<field>`` and ``op://<vault>/<item>/<section>/<field>``.
Vault and item may be names or Connect ids; a field matches by id or label (case-insensitive).
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import httpx

_CONNECT_ID = re.compile(r"^[a-z0-9]{26}$")
DEFAULT_CONNECT_HOST = "http://127.0.0.1:8083"
_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class ConnectError(Exception):
    """``kind``: ``not_configured``, ``insecure_token_file``, ``bad_reference``, ``unreachable``,
    ``unauthorized`` or ``not_found``. ``status`` is the HTTP status when Connect answered one."""

    def __init__(self, kind: str, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.kind = kind
        self.status = status


def parse_reference(ref: str) -> tuple[str, str, str]:
    """``(vault, item, field)`` of an ``op://`` reference; a section segment is accepted and ignored."""
    text = (ref or "").strip()
    if not text.startswith("op://"):
        raise ConnectError("bad_reference", "A 1Password reference starts with op://")
    parts = [p for p in text[len("op://"):].split("/")]
    if len(parts) not in (3, 4) or not all(p.strip() for p in parts):
        raise ConnectError("bad_reference", "A 1Password reference looks like op://<vault>/<item>/<field>")
    return parts[0], parts[1], parts[-1]


def read_token_file(path: Any) -> str:
    """The Connect bearer token stored in ``path``. Refused unless the file is a regular file owned by
    this user with no group or world permission bits (like ``chmod 600``). Errors name the path and
    the problem, never the file's contents."""
    text = str(path or "").strip()
    if not text:
        raise ConnectError("not_configured", "No 1Password Connect token file is configured")
    token_path = Path(text).expanduser()
    try:
        info = token_path.stat()
    except FileNotFoundError:
        raise ConnectError("not_configured", f"1Password Connect token file {str(token_path)!r} does not exist") from None
    except OSError as exc:
        raise ConnectError("not_configured",
                           f"Cannot inspect 1Password Connect token file {str(token_path)!r} ({type(exc).__name__})") from None
    if not stat.S_ISREG(info.st_mode):
        raise ConnectError("not_configured", f"1Password Connect token file {str(token_path)!r} is not a regular file")
    if os.name != "nt":
        if info.st_mode & 0o077:
            raise ConnectError("insecure_token_file",
                               f"1Password Connect token file {str(token_path)!r} must be owner-only "
                               f"(mode {stat.S_IMODE(info.st_mode):03o}; run chmod 600)")
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            raise ConnectError("insecure_token_file",
                               f"1Password Connect token file {str(token_path)!r} is not owned by this user")
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConnectError("not_configured",
                           f"Cannot read 1Password Connect token file {str(token_path)!r} ({type(exc).__name__})") from None
    if not token:
        raise ConnectError("not_configured", f"1Password Connect token file {str(token_path)!r} is empty")
    return token


def is_reference(value: Any) -> bool:
    try:
        parse_reference(str(value or ""))
    except ConnectError:
        return False
    return True


class ConnectClient:
    """Bearer-token client for one Connect server. ``http`` is injectable for tests."""

    def __init__(self, host: str, token: str, *, http: Optional[httpx.Client] = None):
        if not (host or "").strip() or not (token or "").strip():
            raise ConnectError("not_configured", "1Password Connect is not configured (OP_CONNECT_HOST and OP_CONNECT_TOKEN)")
        self._base = host.strip().rstrip("/")
        self._token = token.strip()
        self._http = http

    def _get(self, path: str, params: Optional[dict] = None) -> Any:
        return self.request("GET", path, params=params)

    def request(self, method: str, path: str, *, params: Optional[dict] = None, json: Any = None) -> Any:
        """One Connect REST call. ``None`` for HTTP 404 and for an empty success (a delete's 204).
        Errors name the status, never a body (a write body carries the value)."""
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        kwargs: dict[str, Any] = {"params": params, "headers": headers}
        if json is not None:
            kwargs["json"] = json
        try:
            if self._http is not None:
                response = self._http.request(method, self._base + path, timeout=_TIMEOUT, **kwargs)
            else:
                # trust_env=False: the bearer token must never go through an HTTP(S)_PROXY.
                with httpx.Client(timeout=_TIMEOUT, trust_env=False) as http:
                    response = http.request(method, self._base + path, **kwargs)
        except httpx.HTTPError as exc:
            raise ConnectError("unreachable", f"Cannot reach 1Password Connect ({type(exc).__name__})") from None
        if response.status_code in (401, 403):
            raise ConnectError("unauthorized", "1Password Connect refused the token", response.status_code)
        if response.status_code == 404:
            return None
        if response.status_code == 204 or (200 <= response.status_code < 300 and not response.content):
            return None
        if response.status_code not in (200, 201):
            raise ConnectError("unreachable", f"1Password Connect answered HTTP {response.status_code}",
                               response.status_code)
        try:
            return response.json()
        except ValueError:
            raise ConnectError("unreachable", "1Password Connect sent a reply that is not JSON") from None

    def _find(self, collection: str, by_id: str, filter_field: str, wanted: str) -> tuple[str, Optional[dict]]:
        """``(id, full object or None)`` of a vault or item named ``wanted``; an id is tried first when
        it looks like one, and that lookup already returns the full object."""
        if _CONNECT_ID.match(wanted):
            found = self._get(f"{collection}/{quote(wanted, safe='')}")
            if isinstance(found, dict) and found.get("id"):
                return str(found["id"]), found
        escaped = wanted.replace('"', '\\"')
        rows = self._get(collection, params={"filter": f'{filter_field} eq "{escaped}"'}) or []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("id"):
                return str(row["id"]), None
        raise ConnectError("not_found", f"1Password {by_id} {wanted!r} was not found")

    def read(self, ref: str) -> str:
        """The field value the reference names. Raises :class:`ConnectError`, never with the value."""
        vault, item, field = parse_reference(ref)
        vault_id, _ = self._find("/v1/vaults", "vault", "name", vault)
        items = f"/v1/vaults/{quote(vault_id, safe='')}/items"
        item_id, full = self._find(items, "item", "title", item)
        if full is None or "fields" not in full:
            full = self._get(f"{items}/{quote(item_id, safe='')}")
        wanted = field.lower()
        for entry in (full or {}).get("fields") or []:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("id") or "").lower() == wanted or str(entry.get("label") or "").lower() == wanted:
                value = entry.get("value")
                if isinstance(value, str) and value:
                    return value
                raise ConnectError("not_found", f"1Password field {field!r} is empty")
        raise ConnectError("not_found", f"1Password field {field!r} was not found on the item")
