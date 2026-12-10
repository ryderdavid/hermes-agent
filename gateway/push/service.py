"""One push service per Hermes home: what is available, the device registry, and the send that
follows a self-build run change. A send never fails or delays the run that caused it."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Optional

from gateway.push.fcm import SENT, UNREGISTERED, Fcm
from gateway.push.registry import BadDevice, Registry, public, signature_for

logger = logging.getLogger(__name__)


class Unavailable(RuntimeError):
    """The provider is not set up on this gateway (HTTP 409)."""


def _configured_account() -> Optional[str]:
    try:
        from hermes_cli.config_effective import load_user_config_effective
        loaded = load_user_config_effective()
        section = (loaded.get("push") or {}).get("fcm") if isinstance(loaded, dict) else None
        value = section.get("service_account") if isinstance(section, dict) else None
        return str(value) if value else None
    except Exception:
        logger.debug("push: config unreadable", exc_info=True)
        return None


class PushService:
    def __init__(self, home: Path, fcm: Optional[Fcm] = None):
        self.registry = Registry(home)
        self._fcm = fcm

    @property
    def fcm(self) -> Fcm:
        # Read per use: the service account can be configured without a restart.
        return self._fcm if self._fcm is not None else Fcm(_configured_account())

    def info(self) -> dict:
        fcm = self.fcm
        available = fcm.available()
        return {"providers": {"fcm": {"available": available,
                                      "project_id": fcm.project_id() if available else None}},
                "devices": [public(d) for d in self.registry.devices()]}

    def register(self, device_id: str, body: Any) -> dict:
        if not isinstance(body, dict):
            raise BadDevice("The body must be an object")
        provider = str(body.get("provider") or "")
        if provider == "fcm":
            fcm = self.fcm
            if not fcm.available():
                raise Unavailable("Firebase is not set up on this gateway")
            theirs = body.get("project_id")
            if theirs and str(theirs) != fcm.project_id():
                raise Unavailable("This app build uses a different Firebase project than the gateway")
        return public(self.registry.put(device_id, provider, str(body.get("token") or ""),
                                        str(body.get("app") or ""), str(body.get("name") or "")))

    def unregister(self, device_id: str) -> None:
        self.registry.delete(device_id)

    def run_changed(self, event: dict) -> Optional[threading.Thread]:
        """A self-build run listener. Sends at most once per run state that concerns the owner."""
        try:
            run = event.get("run") or {}
            signature = signature_for(run)
            if not run.get("id"):
                return None
            if signature is None:
                self.registry.forget(run["id"])
                return None
            devices = [d for d in self.registry.devices() if d.get("provider") == "fcm"]
            fcm = self.fcm
            if not devices or not fcm.available() or not self.registry.claim(run["id"], signature):
                return None
            data = {"type": "selfbuild.run", "run_id": run["id"], "state": run["state"]}
            thread = threading.Thread(target=self._send_all, args=(fcm, devices, data),
                                      name="push-send", daemon=True)
            thread.start()
            return thread
        except Exception:
            logger.warning("push: could not queue a send", exc_info=True)
            return None

    def _send_all(self, fcm: Fcm, devices: list, data: dict) -> None:
        for device in devices:
            result = fcm.send(device["token"], data)
            if result == UNREGISTERED:
                self.registry.drop_token(device["token"])
            elif result != SENT:
                logger.warning("push: %s not delivered to %s", data.get("type"), device.get("name") or device["id"])


_services: dict = {}
_lock = threading.Lock()


def get_push(home: Optional[Path] = None) -> PushService:
    if home is None:
        from hermes_constants import get_hermes_home
        home = get_hermes_home()
    home = Path(home).resolve()
    with _lock:
        service = _services.get(home)
        if service is None:
            service = _services[home] = PushService(home)
        return service
