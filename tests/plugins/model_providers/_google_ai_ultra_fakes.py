"""Offline fakes for the ``google-ai-ultra`` provider tests: the Nous Portal's desktop-config route,
Google's token and revoke endpoints, and a home with no OS keychain. Nothing here talks to a
network; every "secret" is a made-up test value."""

from __future__ import annotations

import base64
import importlib
import json
import time
from urllib.parse import parse_qs, urlsplit

FAKE_CLIENT_ID = "fake-desktop-client.apps.example.test"
FAKE_CLIENT_SECRET = "GOCSPX-fake-client-secret-for-tests"
FAKE_ACCESS = "ya29.fake-access-token-for-tests"
FAKE_REFRESH = "1//fake-refresh-token-for-tests"
FAKE_CODE = "4/fake-authorization-code-for-tests-0123456789"
FAKE_SUB = "100000000000000000042"
FAKE_EMAIL = "owner@example.test"


def plugin(submodule: str = ""):
    """The bundled plugin package (or one of its modules), imported the way discovery imports it."""
    import providers
    assert providers.get_provider_profile("google-ai-ultra") is not None
    name = "plugins.model_providers.google_ai_ultra"
    return importlib.import_module(f"{name}.{submodule}" if submodule else name)


def _b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


class FakeResponse:
    def __init__(self, status_code: int, body: dict | None = None, headers: dict | None = None):
        self.status_code, self._body, self.headers = status_code, body or {}, headers or {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class FakeGoogle:
    """Stands in for the Portal config route and Google's OAuth endpoints. Records every call."""

    def __init__(self):
        self.gets: list[str] = []
        self.posts: list[tuple[str, dict, dict]] = []
        self.revoked: list[str] = []
        self.nonce = ""
        self.config_status = 200

    def http_get(self, url, *, headers, timeout):
        self.gets.append(url)
        if self.config_status != 200:
            return FakeResponse(self.config_status)
        return FakeResponse(200, {"client_id": FAKE_CLIENT_ID, "client_secret": FAKE_CLIENT_SECRET},
                            {"Cache-Control": "max-age=300"})

    def http_post(self, url, *, data, headers, timeout):
        self.posts.append((url, dict(data), dict(headers)))
        if url.endswith("/revoke"):
            self.revoked.append(data["token"])
            return FakeResponse(200, {})
        dpop = plugin("dpop")
        body = {"access_token": f"{FAKE_ACCESS}-{len(self.posts)}", "expires_in": 3599, "token_type": "Bearer",
                "scope": f"openid email profile {dpop.PER_USER_QUOTA_SCOPE}"}
        if data.get("grant_type") == "authorization_code":
            claims = {"iss": "https://accounts.google.com", "aud": data["client_id"], "sub": FAKE_SUB,
                      "email": FAKE_EMAIL, "email_verified": True, "exp": int(time.time()) + 3600,
                      "nonce": self.nonce}
            body.update(refresh_token=FAKE_REFRESH, refresh_token_expires_in=604_800,
                        id_token=f"{_b64({'alg': 'RS256'})}.{_b64(claims)}.c2ln")
        return FakeResponse(200, body)

    def secrets_seen(self) -> list[str]:
        """Every secret value that crossed the fakes: tokens, code, client secret, DPoP proofs."""
        found = [FAKE_CLIENT_SECRET, FAKE_REFRESH, FAKE_CODE, FAKE_ACCESS]
        for _url, _data, headers in self.posts:
            if headers.get("DPoP"):
                found.append(headers["DPoP"])
        return found

    def callback_url(self, started: dict, *, state: str | None = None, code: str = FAKE_CODE) -> str:
        """The URL Google would redirect the browser to for a sign-in started with *started*."""
        query = parse_qs(urlsplit(started["auth_url"]).query)
        self.nonce = query["nonce"][0]
        return f"{query['redirect_uri'][0]}?code={code}&state={state or started['state']}"


def install(monkeypatch, home, *, enabled: bool = True) -> FakeGoogle:
    """Point the plugin at the fakes, take the OS keychain away, and write the owner's switch."""
    auth, store = plugin("account_auth"), plugin("account_store")
    fake = FakeGoogle()
    monkeypatch.setattr(auth, "_default_http_get", fake.http_get)
    monkeypatch.setattr(auth, "_default_http_post", fake.http_post)
    monkeypatch.setattr(auth, "DEFAULT_GOOGLE_DESKTOP_CLIENT_ID", "")
    monkeypatch.setattr(auth, "_DESKTOP_CONFIG_CACHE", None)

    def no_keychain():
        raise store.KeychainUnavailable("tests never touch the OS keychain")
    monkeypatch.setattr(store, "detect_os_keychain", no_keychain)
    for var in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "HERMES_GOOGLE_DESKTOP_CONFIG_URL"):
        monkeypatch.delenv(var, raising=False)
    set_enabled(home, enabled)
    return fake


def set_enabled(home, enabled: bool) -> None:
    (home / "config.yaml").write_text(f"google_ai_ultra:\n  enabled: {'true' if enabled else 'false'}\n")
