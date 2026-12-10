"""Host-side Android APK signer (OpenSpec change ``apk-signing-helper``).

A confined project chat can build only an unsigned release APK: the release keystore lives outside
every project. This module signs such an APK in the gateway process, which can reach the key while
the session cannot. The keystore sits in a private folder outside any repository and the Hermes home;
its passwords come from the macOS Keychain at signing time.

Order (design.md, decision 2): copy the input into a gateway-owned temp folder → read package and
version from the copy → allow-list and ledger checks → (caller asks the owner) → Keychain → align,
sign, verify → move ``<name>-signed.apk`` next to the input → ledger entry.

Nothing a session sees may name the keystore, its alias or a password: every failure surfaces as a
:class:`SigningError` whose ``reason`` is one of the fixed strings below. ``detail`` goes only to the
gateway log, and never holds a path, alias or password either.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Optional

logger = logging.getLogger(__name__)

# --- Fixed reasons (the only failure text a session ever sees) -------------------------------------------------------

R_NOT_CONFIGURED = "APK signing is not configured"
R_UNSUPPORTED = "APK signing is only available on macOS"
R_NOT_APK = "not a readable APK file"
R_PACKAGE = "package not configured for signing"
R_DOWNGRADE = "version is older than the last signed version"
R_KEY = "signing key unavailable; check the Hermes signing config"
R_TOOLS = "Android build tools not found; set apk_signing.build_tools and apk_signing.java_home"
R_SIGN = "signing failed"
R_VERIFY = "signature verification failed"
R_OUTPUT = "could not write the signed APK"

_TOOL_TIMEOUT = 300
_KEYCHAIN_TIMEOUT = 120
_SECURITY = "/usr/bin/security"
_STUDIO_JBR = Path("/Applications/Android Studio.app/Contents/jbr/Contents/Home")


class SigningError(Exception):
    """A refused or failed signing. ``public`` is safe to show a session; ``detail`` is log-only."""

    def __init__(self, reason: str, *, detail: str = "", extra: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail
        self.extra = extra  # safe, session-visible specifics (version codes), never key material

    @property
    def public(self) -> str:
        return f"{self.reason} ({self.extra})" if self.extra else self.reason


# --- Config ------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class KeyConfig:
    name: str
    keystore: Path
    alias: Optional[str]  # None: read from Keychain (account ``alias``), so the config never names it
    keychain_service: str
    cert_sha256: Optional[str] = None


@dataclass(frozen=True)
class SigningConfig:
    keys: dict[str, KeyConfig]
    apps: dict[str, str]  # package -> key name
    build_tools: Optional[Path] = None
    java_home: Optional[Path] = None


def _norm_digest(value) -> Optional[str]:
    if not value:
        return None
    digest = str(value).replace(":", "").replace(" ", "").strip().lower()
    return digest if re.fullmatch(r"[0-9a-f]{64}", digest) else None


def _opt_path(value) -> Optional[Path]:
    return Path(os.path.expanduser(str(value))) if value else None


def parse_signing_config(raw) -> Optional[SigningConfig]:
    """Validate the ``apk_signing`` config section. ``None`` when absent or when no app is usable."""
    if not isinstance(raw, dict):
        return None
    keys: dict[str, KeyConfig] = {}
    for name, spec in (raw.get("keys") or {}).items():
        if not isinstance(spec, dict):
            continue
        keystore, alias, service = spec.get("keystore"), spec.get("alias"), spec.get("keychain_service")
        if not (keystore and service):
            logger.warning("apk_signing: key %r needs keystore and keychain_service; ignored", name)
            continue
        digest = _norm_digest(spec.get("cert_sha256"))
        if spec.get("cert_sha256") and digest is None:
            logger.warning("apk_signing: key %r has a malformed cert_sha256; ignored", name)
            continue
        keys[str(name)] = KeyConfig(str(name), _opt_path(keystore), str(alias) if alias else None, str(service), digest)
    apps: dict[str, str] = {}
    for package, spec in (raw.get("apps") or {}).items():
        key = spec.get("key") if isinstance(spec, dict) else spec
        if key in keys:
            apps[str(package)] = str(key)
        else:
            logger.warning("apk_signing: app %r names an unknown key; ignored", package)
    if not apps:
        return None
    return SigningConfig(keys, apps, _opt_path(raw.get("build_tools")), _opt_path(raw.get("java_home")))


def load_signing_config() -> Optional[SigningConfig]:
    try:
        from hermes_cli.config import load_config_readonly

        raw = (load_config_readonly() or {}).get("apk_signing")
    except Exception:  # config unreadable: the tool is simply not offered
        logger.debug("apk_signing: config unreadable", exc_info=True)
        return None
    return parse_signing_config(raw)


def signing_available() -> bool:
    return sys.platform == "darwin" and load_signing_config() is not None


# --- Host tools --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class HostTools:
    aapt2: Path
    zipalign: Path
    apksigner: Path
    java_home: Path

    def env(self) -> dict[str, str]:
        """Minimal child environment: no session variables, nothing secret."""
        return {
            "PATH": f"{self.java_home / 'bin'}:/usr/bin:/bin",
            "JAVA_HOME": str(self.java_home),
            "HOME": os.environ.get("HOME", ""),
            "LANG": "C",
        }


def _version_key(name: str) -> tuple:
    return tuple(int(p) if p.isdigit() else -1 for p in re.split(r"[.\-]", name))


def find_host_tools(cfg: SigningConfig) -> HostTools:
    if cfg.build_tools:
        candidates = [cfg.build_tools]
    else:
        roots = [os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT"),
                 str(Path.home() / "Library/Android/sdk")]
        candidates = []
        for root in filter(None, roots):
            bt = Path(root) / "build-tools"
            if bt.is_dir():
                candidates += sorted((p for p in bt.iterdir() if p.is_dir()),
                                     key=lambda p: _version_key(p.name), reverse=True)
    build_tools = next((c for c in candidates
                        if all((c / t).exists() for t in ("aapt2", "zipalign", "apksigner"))), None)
    java_candidates = [cfg.java_home, _opt_path(os.environ.get("JAVA_HOME")), _STUDIO_JBR]
    java_home = next((j for j in java_candidates if j and (j / "bin" / "java").exists()), None)
    if build_tools is None or java_home is None:
        raise SigningError(R_TOOLS, detail=f"build_tools={'found' if build_tools else 'missing'} "
                                           f"java={'found' if java_home else 'missing'}")
    return HostTools(build_tools / "aapt2", build_tools / "zipalign", build_tools / "apksigner", java_home)


def _run(argv: list, tools: HostTools, *, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([str(a) for a in argv], input=stdin, capture_output=True, text=True,
                          timeout=_TOOL_TIMEOUT, env=tools.env(), check=False)


# --- APK facts ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ApkInfo:
    package: str
    version_code: int
    version_name: str


_BADGING = re.compile(r"^package: name='([^']+)' versionCode='(\d+)' versionName='([^']*)'", re.MULTILINE)
# ``Signer #1 certificate SHA-256 digest: …`` or ``V3.0 Signer: certificate SHA-256 digest: …``, by APK scheme.
_CERT_DIGEST = re.compile(r"certificate SHA-256 digest: ([0-9a-fA-F:]+)")


def read_apk_info(apk: Path, tools: HostTools) -> ApkInfo:
    proc = _run([tools.aapt2, "dump", "badging", apk], tools)
    match = _BADGING.search(proc.stdout or "")
    if proc.returncode != 0 or not match:
        raise SigningError(R_NOT_APK, detail=f"aapt2 exit {proc.returncode}")
    return ApkInfo(match.group(1), int(match.group(2)), match.group(3))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --- Ledger ------------------------------------------------------------------------------------------------------------


class Ledger:
    """Append-only JSON lines: one entry per completed signing. Digests only, never key material."""

    def __init__(self, root: Path):
        self.root = root
        self.path = root / "ledger.jsonl"
        self._lock_path = root / ".ledger.lock"

    def entries(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(ValueError):
                entry = json.loads(line)
                if isinstance(entry, dict):
                    out.append(entry)
        return out

    def last_version(self, package: str) -> Optional[int]:
        codes = [int(e["version_code"]) for e in self.entries()
                 if e.get("package") == package and str(e.get("version_code", "")).isdigit()]
        return max(codes) if codes else None

    def pinned_cert(self, key_name: str) -> Optional[str]:
        return next((e.get("cert_sha256") for e in self.entries() if e.get("key") == key_name), None)

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self._lock_path, "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def append(self, entry: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")


# --- Keys --------------------------------------------------------------------------------------------------------------

PasswordSource = Callable[[str, str], Optional[str]]


def keychain_password(service: str, account: str) -> Optional[str]:
    """The generic password for (service, account) from the login Keychain, or ``None``."""
    try:
        proc = subprocess.run([_SECURITY, "find-generic-password", "-s", service, "-a", account, "-w"],
                              capture_output=True, text=True, timeout=_KEYCHAIN_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    value = proc.stdout.rstrip("\n")
    return value or None


def check_keystore(key: KeyConfig, hermes_home: Path) -> Path:
    """The keystore's real path, after the storage rules (spec: keys outside repos and Hermes home)."""
    try:
        real = key.keystore.expanduser().resolve(strict=True)
        st = real.stat()
    except (OSError, RuntimeError):
        raise SigningError(R_KEY, detail=f"key {key.name}: keystore missing") from None
    home = hermes_home.expanduser().resolve()
    if real == home or home in real.parents:
        raise SigningError(R_KEY, detail=f"key {key.name}: keystore is under the Hermes home")
    if not stat.S_ISREG(st.st_mode):
        raise SigningError(R_KEY, detail=f"key {key.name}: keystore is not a regular file")
    if st.st_mode & 0o077:
        raise SigningError(R_KEY, detail=f"key {key.name}: keystore is open to other users (chmod 600)")
    return real


# --- Signer ------------------------------------------------------------------------------------------------------------


@dataclass
class Prepared:
    """An input copied into the gateway's temp folder and checked; ready for approval."""

    source: Path
    output: Path
    workdir: Path
    copy: Path
    info: ApkInfo
    key_name: str
    input_sha256: str
    size: int
    resign: bool
    last_version: Optional[int] = None
    done: bool = field(default=False, repr=False)

    def describe(self) -> str:
        size_mb = self.size / (1024 * 1024)
        text = (f"Sign {self.info.package} {self.info.version_name} (versionCode {self.info.version_code}, "
                f"{size_mb:.1f} MB) with your release key")
        if self.resign:
            text += "; this version code was signed before (re-sign)"
        return text


def signed_output_path(source: Path) -> Path:
    stem = source.name[:-4] if source.name.lower().endswith(".apk") else source.name
    return source.with_name(f"{stem}-signed.apk")


class ApkSigner:
    def __init__(self, cfg: SigningConfig, *, hermes_home: Optional[Path] = None,
                 password_source: Optional[PasswordSource] = None, tools: Optional[HostTools] = None):
        if hermes_home is None:
            from hermes_constants import get_hermes_home

            hermes_home = get_hermes_home()
        self.cfg = cfg
        self.hermes_home = Path(hermes_home)
        self.root = self.hermes_home / "apk-signing"
        self.ledger = Ledger(self.root)
        self.password_source = password_source or keychain_password
        self._tools = tools

    @property
    def tools(self) -> HostTools:
        if self._tools is None:
            self._tools = find_host_tools(self.cfg)
        return self._tools

    # -- step 1: checks, before any approval or secret --

    def prepare(self, apk: Path) -> Prepared:
        source = Path(apk)
        if not source.is_file() or not source.name.lower().endswith(".apk"):
            raise SigningError(R_NOT_APK, detail="input missing or not .apk")
        tools = self.tools
        tmp_root = self.root / "tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        workdir = Path(tempfile.mkdtemp(prefix="sign-", dir=tmp_root))
        try:
            copy = workdir / "input.apk"
            shutil.copyfile(source, copy)
            info = read_apk_info(copy, tools)
            key_name = self.cfg.apps.get(info.package)
            if key_name is None:
                raise SigningError(R_PACKAGE, extra=info.package)
            last = self.ledger.last_version(info.package)
            if last is not None and info.version_code < last:
                raise SigningError(R_DOWNGRADE, extra=f"versionCode {info.version_code} < {last}")
            return Prepared(source=source, output=signed_output_path(source), workdir=workdir, copy=copy,
                            info=info, key_name=key_name, input_sha256=sha256_file(copy),
                            size=copy.stat().st_size, resign=last == info.version_code, last_version=last)
        except BaseException:
            shutil.rmtree(workdir, ignore_errors=True)
            raise

    def discard(self, prepared: Prepared) -> None:
        shutil.rmtree(prepared.workdir, ignore_errors=True)

    # -- step 2: after approval --

    def sign(self, prepared: Prepared, *, origin: str, session: str = "") -> dict:
        try:
            with self.ledger.locked():
                return self._sign_locked(prepared, origin=origin, session=session)
        finally:
            self.discard(prepared)

    def _sign_locked(self, prep: Prepared, *, origin: str, session: str) -> dict:
        last = self.ledger.last_version(prep.info.package)  # re-check: another signing may have landed
        if last is not None and prep.info.version_code < last:
            raise SigningError(R_DOWNGRADE, extra=f"versionCode {prep.info.version_code} < {last}")
        key = self.cfg.keys[prep.key_name]
        keystore = check_keystore(key, self.hermes_home)
        tools = self.tools

        aligned = prep.workdir / "aligned.apk"
        proc = _run([tools.zipalign, "-P", "16", "-f", "4", prep.copy, aligned], tools)
        if proc.returncode != 0:  # older zipalign without -P
            proc = _run([tools.zipalign, "-p", "-f", "4", prep.copy, aligned], tools)
        if proc.returncode != 0:
            raise SigningError(R_SIGN, detail=f"zipalign exit {proc.returncode}")

        store_pw = self.password_source(key.keychain_service, "store")
        if not store_pw:
            raise SigningError(R_KEY, detail=f"key {key.name}: no Keychain entry (account 'store')")
        key_pw = self.password_source(key.keychain_service, "key") or store_pw
        alias = key.alias or self.password_source(key.keychain_service, "alias")
        if not alias:
            raise SigningError(R_KEY, detail=f"key {key.name}: no alias in config or Keychain (account 'alias')")
        signed = prep.workdir / "signed.apk"
        try:
            proc = _run([tools.apksigner, "sign", "--ks", keystore, "--ks-key-alias", alias,
                         "--ks-pass", "stdin", "--key-pass", "stdin", "--out", signed, aligned],
                        tools, stdin=f"{store_pw}\n{key_pw}\n")
        finally:
            secrets = (store_pw, key_pw)
            del store_pw, key_pw
        if proc.returncode != 0 or not signed.exists():
            text = _scrub(f"{proc.stdout}\n{proc.stderr}", keystore, alias, secrets)
            secrets = ()
            low = text.lower()
            keyish = any(s in low for s in ("password", "keystore", "key store", "alias", "tampered",
                                            "unrecoverablekey", "badpadding"))
            logger.warning("apk_signing: apksigner failed for key %s (exit %s): %s",
                           key.name, proc.returncode, text.strip()[-600:])
            raise SigningError(R_KEY if keyish else R_SIGN, detail=f"apksigner exit {proc.returncode}")
        secrets = ()

        proc = _run([tools.apksigner, "verify", "--print-certs", signed], tools)
        certs = {_norm_digest(d) for d in _CERT_DIGEST.findall(proc.stdout or "")}
        if proc.returncode != 0 or len(certs) != 1 or None in certs:
            raise SigningError(R_VERIFY, detail=f"apksigner verify exit {proc.returncode}, {len(certs)} signer digests")
        cert = certs.pop()
        expected = key.cert_sha256 or self.ledger.pinned_cert(key.name)
        if expected and cert != expected:
            raise SigningError(R_VERIFY, detail=f"key {key.name}: certificate digest differs from the expected one")

        out_sha = sha256_file(signed)
        tmp_out = prep.output.with_name(f".{prep.output.name}.{os.getpid()}.tmp")
        try:
            shutil.copyfile(signed, tmp_out)
            os.replace(tmp_out, prep.output)
        except OSError:
            with contextlib.suppress(OSError):
                tmp_out.unlink()
            raise SigningError(R_OUTPUT, detail="could not write next to the input") from None

        entry = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "package": prep.info.package,
            "version_code": prep.info.version_code,
            "version_name": prep.info.version_name,
            "input_sha256": prep.input_sha256,
            "output_sha256": out_sha,
            "cert_sha256": cert,
            "key": key.name,
            "origin": origin,
            "session": session,
            "resign": prep.resign,
        }
        self.ledger.append(entry)
        prep.done = True
        return {
            "package": prep.info.package,
            "version_code": prep.info.version_code,
            "version_name": prep.info.version_name,
            "output": str(prep.output),
            "apk_sha256": out_sha,
            "cert_sha256": cert,
            "resign": prep.resign,
        }


def _scrub(text: str, keystore: Path, alias: str, secrets: tuple) -> str:
    """Remove the keystore path, alias and any password from tool output before it is logged."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "<redacted>")
    for needle, label in ((str(keystore), "<keystore>"), (keystore.name, "<keystore>"), (alias, "<alias>")):
        if needle:
            text = text.replace(needle, label)
    return text


def sign_apk(apk: Path, *, origin: str, session: str = "", approve: Optional[Callable[[Prepared], bool]] = None,
             signer: Optional[ApkSigner] = None) -> dict:
    """One-shot helper for the Terminal command and tests: prepare, optionally approve, sign."""
    if signer is None:
        if sys.platform != "darwin":
            raise SigningError(R_UNSUPPORTED)
        cfg = load_signing_config()
        if cfg is None:
            raise SigningError(R_NOT_CONFIGURED)
        signer = ApkSigner(cfg)
    prepared = signer.prepare(apk)
    if approve is not None and not approve(prepared):
        signer.discard(prepared)
        raise SigningError("signing was not approved")
    return signer.sign(prepared, origin=origin, session=session)
