"""Firebase Cloud Messaging, HTTP v1: one data-only, high-priority message to one token.

``google-auth`` is an optional dependency; without it, or without a readable service account,
the provider is simply unavailable.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
SENT, UNREGISTERED, FAILED = "sent", "unregistered", "failed"


class Fcm:
    def __init__(self, service_account: Optional[str], *, post: Optional[Callable[..., Any]] = None,
                 token: Optional[Callable[[], str]] = None):
        self.path = Path(service_account).expanduser() if service_account else None
        self._post, self._token_fn = post, token
        self._credentials, self._lock = None, threading.Lock()

    def project_id(self) -> Optional[str]:
        if self.path is None:
            return None
        try:
            value = json.loads(self.path.read_text()).get("project_id")
        except (OSError, ValueError, AttributeError):
            return None
        return str(value) if value else None

    def available(self) -> bool:
        if self.project_id() is None:
            return False
        if self._token_fn is not None:
            return True
        try:
            import google.oauth2.service_account
        except Exception:
            return False
        return True

    def _access_token(self) -> str:
        if self._token_fn is not None:
            return self._token_fn()
        from google.auth.transport.requests import Request
        from google.oauth2 import service_account
        with self._lock:
            if self._credentials is None:
                self._credentials = service_account.Credentials.from_service_account_file(
                    str(self.path), scopes=[SCOPE])
            if not self._credentials.valid:
                self._credentials.refresh(Request())
            return self._credentials.token

    def send(self, token: str, data: dict) -> str:
        """SENT, UNREGISTERED (drop the token) or FAILED. Never raises."""
        try:
            post = self._post
            if post is None:
                import requests
                post = requests.post
            response = post(
                URL.format(project=self.project_id()),
                headers={"Authorization": f"Bearer {self._access_token()}"},
                json={"message": {"token": token, "data": {k: str(v) for k, v in data.items()},
                                  "android": {"priority": "HIGH"}}},
                timeout=15)
            if response.status_code == 200:
                return SENT
            body = response.text or ""
            if (response.status_code == 404 or "UNREGISTERED" in body
                    or "not a valid FCM registration token" in body):
                return UNREGISTERED
            logger.warning("push: FCM answered %s: %s", response.status_code, body[:300])
        except Exception:
            logger.warning("push: FCM send failed", exc_info=True)
        return FAILED
