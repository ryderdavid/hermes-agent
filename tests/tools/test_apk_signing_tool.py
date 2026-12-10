"""``sign_apk`` tool gating (OpenSpec change ``apk-signing-helper``): scope, approval bypass, denial.

The signer itself is stubbed; ``tests/agent/test_apk_signer.py`` covers real signing.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent import apk_signer as S
from tools import apk_signing_tool as T

CFG = S.SigningConfig(keys={"release": S.KeyConfig("release", Path("/k.jks"), "a", "svc")},
                      apps={"com.a": "release"})


class StubSigner:
    instances: list[StubSigner] = []

    def __init__(self, cfg):
        self.prepared = self.signed = self.discarded = False
        StubSigner.instances.append(self)

    def prepare(self, path):
        self.prepared = True
        return S.Prepared(source=Path(path), output=S.signed_output_path(Path(path)), workdir=Path("/nonexistent"),
                          copy=Path(path), info=S.ApkInfo("com.a", 9, "1.9"), key_name="release",
                          input_sha256="f" * 64, size=1024, resign=False)

    def discard(self, prepared):
        self.discarded = True

    def sign(self, prepared, *, origin, session=""):
        self.signed = True
        return {"package": "com.a", "version_code": 9, "version_name": "1.9", "output": str(prepared.output),
                "apk_sha256": "a" * 64, "cert_sha256": "b" * 64, "resign": False}


@pytest.fixture
def wired(monkeypatch, tmp_path):
    from tools import approval
    from tools import scope_broker

    StubSigner.instances.clear()
    monkeypatch.setattr(S, "load_signing_config", lambda: CFG)
    monkeypatch.setattr(S, "ApkSigner", StubSigner)
    monkeypatch.setattr(T, "_approvals_bypassed", lambda: False)
    monkeypatch.setattr(scope_broker, "enforce_path_access", lambda *a, **k: (None, None))
    asked = []
    monkeypatch.setattr(approval, "request_tool_approval",
                        lambda name, reason, **k: asked.append((name, reason, k)) or {"approved": True})
    return type("W", (), {"asked": asked, "apk": str(tmp_path / "app-release-unsigned.apk"),
                          "monkeypatch": monkeypatch})


def test_signs_after_approval(wired):
    out = json.loads(T._handle({"path": wired.apk}))
    assert out["success"] is True and out["output"].endswith("app-release-unsigned-signed.apk")
    (name, reason, kwargs), = wired.asked
    assert name == "sign_apk" and "com.a" in reason and "versionCode 9" in reason
    assert "f" * 16 in kwargs["rule_key"]  # an approval covers this exact file only
    assert StubSigner.instances[0].signed


def test_path_outside_scope_refused_before_reading(wired):
    from tools import scope_broker

    wired.monkeypatch.setattr(scope_broker, "enforce_path_access",
                              lambda *a, **k: (None, json.dumps({"success": False, "error": "outside scope"})))
    out = json.loads(T._handle({"path": "/elsewhere/x.apk"}))
    assert out["error"] == "outside scope"
    assert StubSigner.instances == [] and wired.asked == []


def test_refused_when_approvals_bypassed(wired):
    wired.monkeypatch.setattr(T, "_approvals_bypassed", lambda: True)
    out = json.loads(T._handle({"path": wired.apk}))
    assert out == {"success": False, "error": T._BYPASS_REFUSAL}
    assert StubSigner.instances == [] and wired.asked == []


def test_denied_approval_signs_nothing(wired):
    from tools import approval

    wired.monkeypatch.setattr(approval, "request_tool_approval",
                              lambda *a, **k: {"approved": False, "message": "BLOCKED: denied"})
    out = json.loads(T._handle({"path": wired.apk}))
    assert out["success"] is False and out["error"] == "signing was not approved"
    stub = StubSigner.instances[0]
    assert stub.discarded and not stub.signed


def test_not_configured(wired):
    wired.monkeypatch.setattr(S, "load_signing_config", lambda: None)
    assert json.loads(T._handle({"path": wired.apk}))["error"] == "APK signing is not configured"


def test_bypass_detection_covers_yolo_off_and_cron(monkeypatch):
    from tools import approval
    from tools import approval_context

    monkeypatch.setattr(approval, "_yolo_active", lambda: False)
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval_context, "_is_cron_approval_context", lambda: False)
    monkeypatch.setattr(approval_context, "_is_unattended_platform_approval_context", lambda: False)
    assert T._approvals_bypassed() is False
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "off")
    assert T._approvals_bypassed() is True
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval, "_yolo_active", lambda: True)
    assert T._approvals_bypassed() is True
    monkeypatch.setattr(approval, "_yolo_active", lambda: False)
    monkeypatch.setattr(approval_context, "_is_cron_approval_context", lambda: True)
    assert T._approvals_bypassed() is True
