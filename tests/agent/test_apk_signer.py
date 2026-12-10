"""Host-side APK signer (OpenSpec change ``apk-signing-helper``).

Uses the real Android build tools and a throwaway keystore made by ``keytool``; skipped where the
SDK or a JDK is missing. Keychain is replaced by an in-memory password source.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from pathlib import Path

import pytest

from agent import apk_signer as S


def _newest(root: Path, need: tuple[str, ...]) -> Path | None:
    if not root.is_dir():
        return None
    dirs = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: S._version_key(p.name), reverse=True)
    return next((d for d in dirs if all((d / n).exists() for n in need)), None)


_SDK = Path(os.environ.get("ANDROID_HOME") or os.path.expanduser("~/Library/Android/sdk"))
_BUILD_TOOLS = _newest(_SDK / "build-tools", ("aapt2", "zipalign", "apksigner"))
_PLATFORM = _newest(_SDK / "platforms", ("android.jar",))
_JAVA = next((j for j in (Path(os.environ.get("JAVA_HOME", "/nonexistent")), S._STUDIO_JBR)
              if (j / "bin" / "keytool").exists()), None)

needs_sdk = pytest.mark.skipif(not (_BUILD_TOOLS and _PLATFORM and _JAVA),
                               reason="Android build-tools, platform or JDK not installed")

ALIAS = "upload-alias"
STORE_PW = "s3cret-store-pw"
KEY_PW = "s3cret-key-pw"
PACKAGE = "com.example.signtest"


def _tools() -> S.HostTools:
    return S.HostTools(_BUILD_TOOLS / "aapt2", _BUILD_TOOLS / "zipalign", _BUILD_TOOLS / "apksigner", _JAVA)


def _make_apk(folder: Path, *, package: str = PACKAGE, code: int = 7, name: str = "unsigned.apk") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / f"AndroidManifest-{package}-{code}.xml"
    manifest.write_text(
        '<manifest xmlns:android="http://schemas.android.com/apk/res/android" '
        f'package="{package}" android:versionCode="{code}" android:versionName="1.0.{code}">'
        '<application android:hasCode="false"/></manifest>')
    out = folder / name
    subprocess.run([str(_BUILD_TOOLS / "aapt2"), "link", "-o", str(out), "--manifest", str(manifest),
                    "-I", str(_PLATFORM / "android.jar")], check=True, capture_output=True)
    return out


def _make_keystore(path: Path, *, cn: str = "test") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([str(_JAVA / "bin" / "keytool"), "-genkeypair", "-keystore", str(path), "-storetype", "JKS",
                    "-storepass", STORE_PW, "-keypass", KEY_PW, "-alias", ALIAS, "-keyalg", "RSA",
                    "-keysize", "2048", "-validity", "365", "-dname", f"CN={cn}"],
                   check=True, capture_output=True, env={"PATH": "/usr/bin:/bin", "JAVA_HOME": str(_JAVA)})
    path.chmod(0o600)
    return path


class Passwords:
    def __init__(self, entries: dict[tuple[str, str], str]):
        self.entries = entries
        self.calls: list[tuple[str, str]] = []

    def __call__(self, service: str, account: str):
        self.calls.append((service, account))
        return self.entries.get((service, account))


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "hermes"
    home.mkdir()
    keystore = _make_keystore(tmp_path / "private" / "release.jks")
    passwords = Passwords({("svc.release", "store"): STORE_PW, ("svc.release", "key"): KEY_PW})

    def build(*, cert=None, keystore_path=keystore, apps=None):
        cfg = S.SigningConfig(
            keys={"release": S.KeyConfig("release", keystore_path, ALIAS, "svc.release", cert)},
            apps=apps or {PACKAGE: "release"})
        return S.ApkSigner(cfg, hermes_home=home, password_source=passwords, tools=_tools())

    return type("Env", (), {"home": home, "keystore": keystore, "passwords": passwords, "build": staticmethod(build),
                            "project": tmp_path / "project"})


def _no_secrets(text: str, keystore: Path) -> None:
    for needle in (STORE_PW, KEY_PW, ALIAS, str(keystore), keystore.name):
        assert needle not in text, f"leaked {needle!r}"


# --- config ----------------------------------------------------------------------------------------------------------


def test_parse_config_drops_incomplete_keys_and_unknown_apps():
    cfg = S.parse_signing_config({
        "keys": {"good": {"keystore": "~/k.jks", "alias": "a", "keychain_service": "s",
                          "cert_sha256": "AB:" * 31 + "AB"},
                 "bad": {"keystore": "~/x.jks"}},
        "apps": {"com.a": {"key": "good"}, "com.b": {"key": "bad"}, "com.c": "good"},
    })
    assert set(cfg.keys) == {"good"}
    assert cfg.apps == {"com.a": "good", "com.c": "good"}
    assert cfg.keys["good"].cert_sha256 == "ab" * 32
    assert cfg.keys["good"].keystore == Path(os.path.expanduser("~/k.jks"))


def test_parse_config_none_without_usable_apps():
    assert S.parse_signing_config(None) is None
    assert S.parse_signing_config({"keys": {}, "apps": {"com.a": {"key": "missing"}}}) is None


def test_ledger_tracks_last_version_and_pin(tmp_path):
    ledger = S.Ledger(tmp_path / "apk-signing")
    assert ledger.last_version("com.a") is None
    ledger.append({"package": "com.a", "version_code": 9, "key": "k", "cert_sha256": "aa"})
    ledger.append({"package": "com.a", "version_code": 10, "key": "k", "cert_sha256": "aa"})
    assert ledger.last_version("com.a") == 10
    assert ledger.pinned_cert("k") == "aa"


# --- signing ---------------------------------------------------------------------------------------------------------


@needs_sdk
def test_signs_verifies_and_records(env):
    apk = _make_apk(env.project / "app")
    signer = env.build()
    prepared = signer.prepare(apk)
    assert (prepared.info.package, prepared.info.version_code, prepared.resign) == (PACKAGE, 7, False)
    assert env.passwords.calls == []  # no secret read before approval
    result = signer.sign(prepared, origin="session", session="s1")

    out = Path(result["output"])
    assert out == apk.with_name("unsigned-signed.apk") and out.exists()
    assert re.fullmatch(r"[0-9a-f]{64}", result["cert_sha256"])
    assert result["apk_sha256"] == S.sha256_file(out)
    entries = signer.ledger.entries()
    assert len(entries) == 1 and entries[0]["version_code"] == 7 and entries[0]["origin"] == "session"
    _no_secrets(json.dumps(result) + signer.ledger.path.read_text(), env.keystore)
    assert not prepared.workdir.exists()


@needs_sdk
def test_resign_same_version_and_refuse_downgrade(env):
    signer = env.build()
    signer.sign(signer.prepare(_make_apk(env.project, code=7)), origin="terminal")
    again = signer.prepare(_make_apk(env.project, code=7, name="b.apk"))
    assert again.resign is True and "re-sign" in again.describe()
    signer.discard(again)
    with pytest.raises(S.SigningError) as err:
        signer.prepare(_make_apk(env.project, code=6, name="c.apk"))
    assert err.value.reason == S.R_DOWNGRADE and "6 < 7" in err.value.public


@needs_sdk
def test_unknown_package_refused_before_secrets(env):
    with pytest.raises(S.SigningError) as err:
        env.build().prepare(_make_apk(env.project, package="com.example.other"))
    assert err.value.reason == S.R_PACKAGE
    assert env.passwords.calls == []


@needs_sdk
def test_wrong_password_fails_without_leaking(env, caplog):
    env.passwords.entries[("svc.release", "store")] = "wrong-password-xyz"
    env.passwords.entries.pop(("svc.release", "key"))
    signer = env.build()
    apk = _make_apk(env.project)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(S.SigningError) as err:
        signer.sign(signer.prepare(apk), origin="session")
    assert err.value.reason == S.R_KEY
    assert not apk.with_name("unsigned-signed.apk").exists()
    assert signer.ledger.entries() == []
    _no_secrets(err.value.public + err.value.detail + caplog.text, env.keystore)
    assert "wrong-password-xyz" not in caplog.text


@needs_sdk
def test_alias_from_keychain_when_config_omits_it(env):
    env.passwords.entries[("svc.release", "alias")] = ALIAS
    signer = env.build()
    signer.cfg.keys["release"] = S.KeyConfig("release", env.keystore, None, "svc.release")
    result = signer.sign(signer.prepare(_make_apk(env.project)), origin="terminal")
    assert Path(result["output"]).exists()


@needs_sdk
def test_missing_keychain_entry(env):
    env.passwords.entries.clear()
    signer = env.build()
    with pytest.raises(S.SigningError) as err:
        signer.sign(signer.prepare(_make_apk(env.project)), origin="session")
    assert err.value.reason == S.R_KEY


@needs_sdk
def test_configured_digest_mismatch_leaves_nothing(env):
    signer = env.build(cert="0" * 64)
    apk = _make_apk(env.project)
    with pytest.raises(S.SigningError) as err:
        signer.sign(signer.prepare(apk), origin="session")
    assert err.value.reason == S.R_VERIFY
    assert not apk.with_name("unsigned-signed.apk").exists()
    assert signer.ledger.entries() == []


@needs_sdk
def test_first_signing_pins_digest(env, tmp_path):
    env.build().sign(env.build().prepare(_make_apk(env.project, code=7)), origin="terminal")
    other = _make_keystore(tmp_path / "private2" / "other.jks", cn="someone-else")
    signer = env.build(keystore_path=other)
    with pytest.raises(S.SigningError) as err:
        signer.sign(signer.prepare(_make_apk(env.project, code=8, name="n.apk")), origin="terminal")
    assert err.value.reason == S.R_VERIFY


@needs_sdk
def test_keystore_under_hermes_home_refused(env):
    inside = env.home / "keys" / "release.jks"
    inside.parent.mkdir()
    inside.write_bytes(env.keystore.read_bytes())
    inside.chmod(0o600)
    signer = env.build(keystore_path=inside)
    with pytest.raises(S.SigningError) as err:
        signer.sign(signer.prepare(_make_apk(env.project)), origin="session")
    assert err.value.reason == S.R_KEY and "Hermes home" in err.value.detail
    assert env.passwords.calls == []


@needs_sdk
def test_keystore_open_to_others_refused(env):
    env.keystore.chmod(0o644)
    signer = env.build()
    with pytest.raises(S.SigningError) as err:
        signer.sign(signer.prepare(_make_apk(env.project)), origin="session")
    assert err.value.reason == S.R_KEY and "chmod 600" in err.value.detail
    _no_secrets(err.value.detail, env.keystore)


def test_not_an_apk(tmp_path):
    cfg = S.SigningConfig(keys={}, apps={})
    signer = S.ApkSigner(cfg, hermes_home=tmp_path, password_source=lambda s, a: None,
                         tools=S.HostTools(Path("/x"), Path("/x"), Path("/x"), Path("/x")))
    with pytest.raises(S.SigningError) as err:
        signer.prepare(tmp_path / "missing.apk")
    assert err.value.reason == S.R_NOT_APK
