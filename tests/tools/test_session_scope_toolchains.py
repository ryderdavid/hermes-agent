"""Declared toolchain roots, the never-grant floor and per-project tool caches for confined shells."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from agent.session_scope import SessionScope, canonical_path
from agent.session_scope_confinement import build_macos_seatbelt_profile, wrap_local_command_for_scope
from agent.session_scope_toolchains import ToolchainAccess, resolve_toolchain_access
from hermes_constants import reset_hermes_home_override, set_hermes_home_override


def _home(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    user_home = tmp_path / "home"
    user_home.mkdir()
    monkeypatch.setenv("HOME", str(user_home))
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    monkeypatch.delenv("ANDROID_HOME", raising=False)
    monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    return user_home, hermes


def _config(hermes: Path, extra: list[str]) -> None:
    lines = "".join(f"      - '{e}'\n" for e in extra)
    (hermes / "config.yaml").write_text(f"terminal:\n  sandbox:\n    extra_toolchain_roots:\n{lines}", encoding="utf-8")


def _project(hermes: Path, folder: Path, name: str) -> str:
    from hermes_cli import projects_db as pdb

    folder.mkdir(parents=True, exist_ok=True)
    with pdb.connect_closing(hermes / "projects.db") as conn:
        return pdb.create_project(conn, name=name, folders=[str(folder)], primary_path=str(folder))


def _scope(hermes: Path, root: Path, project_id: str, session: str = "s1") -> SessionScope:
    return SessionScope(
        session_id=session, mode="project", project_id=project_id, project_name=project_id,
        allowed_roots=(canonical_path(root),), revision=1, profile_home=str(hermes),
    )


def _resolve(scope: SessionScope, user_home: Path, hermes: Path) -> ToolchainAccess:
    return resolve_toolchain_access(scope, home_real=canonical_path(user_home), hermes_real=canonical_path(hermes))


def test_defaults_grant_existing_toolchains_and_skip_missing(tmp_path, monkeypatch):
    user_home, hermes = _home(tmp_path, monkeypatch)
    (user_home / ".dolt").mkdir()
    (user_home / "Library" / "Android" / "sdk").mkdir(parents=True)
    root = user_home / "Code" / "app"
    access = _resolve(_scope(hermes, root, _project(hermes, root, "app")), user_home, hermes)

    assert canonical_path(user_home / ".dolt") in access.read_only
    assert canonical_path(user_home / "Library" / "Android" / "sdk") in access.read_only
    assert not any(p.endswith(".pyenv") for p in access.read_only)
    assert access.refused == ()


def test_floor_refuses_home_credentials_hermes_state_and_other_projects(tmp_path, monkeypatch):
    user_home, hermes = _home(tmp_path, monkeypatch)
    (user_home / ".ssh" / "keys").mkdir(parents=True)
    (user_home / "Library").mkdir()
    (user_home / "tools").mkdir()
    root = user_home / "Code" / "app"
    pid = _project(hermes, root, "app")
    _project(hermes, user_home / "Code" / "other", "other")
    (user_home / "Code" / "other" / "bin").mkdir()
    _config(hermes, ["~", "~/Library", "~/.ssh/keys", str(hermes), "~/Code", "~/Code/other/bin", "~/tools"])

    access = _resolve(_scope(hermes, root, pid), user_home, hermes)

    assert set(access.refused) == {"~", "~/Library", "~/.ssh/keys", str(hermes), "~/Code", "~/Code/other/bin"}
    assert access.read_only[-1] == canonical_path(user_home / "tools")
    assert not any(p in access.read_only for p in (canonical_path(user_home), canonical_path(user_home / "Code")))


def test_toolchain_list_comes_from_the_scope_owning_profile(tmp_path, monkeypatch):
    user_home, hermes = _home(tmp_path, monkeypatch)
    other_profile = tmp_path / "other-profile"
    other_profile.mkdir()
    (user_home / "tools-a").mkdir()
    _config(other_profile, ["~/tools-a"])
    root = user_home / "Code" / "app"
    scope = _scope(hermes, root, _project(hermes, root, "app"))

    token = set_hermes_home_override(other_profile)
    try:
        access = _resolve(scope, user_home, hermes)
    finally:
        reset_hermes_home_override(token)

    assert canonical_path(user_home / "tools-a") not in access.read_only


def test_tool_cache_is_per_project_and_scratch_for_projectless_chats(tmp_path, monkeypatch):
    user_home, hermes = _home(tmp_path, monkeypatch)
    a, b = user_home / "Code" / "a", user_home / "Code" / "b"
    access_a = _resolve(_scope(hermes, a, _project(hermes, a, "a")), user_home, hermes)
    access_b = _resolve(_scope(hermes, b, _project(hermes, b, "b")), user_home, hermes)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    quick = SessionScope(session_id="q", mode="quick_chat", scratch_dir=str(scratch), revision=1, profile_home=str(hermes))
    access_q = _resolve(quick, user_home, hermes)

    assert access_a.cache_dir != access_b.cache_dir
    assert "hermes-sandbox" in access_a.cache_dir
    assert access_q.cache_dir == os.path.join(canonical_path(scratch), ".tool-cache")
    assert dict(access_a.env)["GRADLE_USER_HOME"] == os.path.join(access_a.cache_dir, "gradle")
    assert oct(os.stat(access_a.cache_dir).st_mode & 0o777) == "0o700"
    assert oct(os.stat(Path(access_a.cache_dir).parent.parent).st_mode & 0o777) == "0o700"


def _run(scope: SessionScope, command: str, user_home: Path) -> subprocess.CompletedProcess:
    argv, _ = wrap_local_command_for_scope(command, scope)
    return subprocess.run(argv, capture_output=True, text=True, check=False, env={**os.environ, "HOME": str(user_home)})


@pytest.mark.platforms("macos")
def test_seatbelt_toolchains_read_only_and_cache_per_project(tmp_path, monkeypatch):
    user_home, hermes = _home(tmp_path, monkeypatch)
    sdk = user_home / "Library" / "Android" / "sdk"
    sdk.mkdir(parents=True)
    (sdk / "platform.txt").write_text("SDK_PLATFORM\n", encoding="utf-8")
    a, b = user_home / "Code" / "a", user_home / "Code" / "b"
    scope_a = _scope(hermes, a, _project(hermes, a, "a"), "sa")
    scope_b = _scope(hermes, b, _project(hermes, b, "b"), "sb")

    assert "SDK_PLATFORM" in _run(scope_a, f"cat {canonical_path(sdk / 'platform.txt')}", user_home).stdout
    assert _run(scope_a, f"echo x > {canonical_path(sdk / 'planted')}", user_home).returncode != 0
    assert not (sdk / "planted").exists()

    wrote = _run(scope_a, 'mkdir -p "$GRADLE_USER_HOME/caches" && echo A_CACHE > "$GRADLE_USER_HOME/caches/f" && echo "$GRADLE_USER_HOME"', user_home)
    assert wrote.returncode == 0, wrote.stderr
    cache_file = Path(wrote.stdout.strip()) / "caches" / "f"
    assert cache_file.read_text(encoding="utf-8") == "A_CACHE\n"

    peek = _run(scope_b, f"cat {canonical_path(cache_file)}", user_home)
    assert peek.returncode != 0
    assert "A_CACHE" not in peek.stdout


@pytest.mark.platforms("macos")
def test_seatbelt_reaches_a_toolchain_through_a_symlink_in_home(tmp_path, monkeypatch):
    user_home, hermes = _home(tmp_path, monkeypatch)
    real_sdk = tmp_path / "external-drive" / "sdk"
    (real_sdk / "platforms").mkdir(parents=True)
    (real_sdk / "platforms" / "android-36").write_text("PLATFORM_36\n", encoding="utf-8")
    (user_home / "Library" / "Android").mkdir(parents=True)
    os.symlink(real_sdk, user_home / "Library" / "Android" / "sdk")
    (user_home / "Library" / "Android" / "other.txt").write_text("NEIGHBOUR\n", encoding="utf-8")
    root = user_home / "Code" / "app"
    scope = _scope(hermes, root, _project(hermes, root, "app"))
    link = user_home / "Library" / "Android" / "sdk"

    # /bin/realpath, like Java's toRealPath, stats every component of the link path.
    seen = _run(scope, f"cat {link}/platforms/android-36 && /bin/realpath {link}/platforms/android-36", user_home)
    assert "PLATFORM_36" in seen.stdout, seen.stderr
    assert canonical_path(real_sdk) in seen.stdout
    assert "NEIGHBOUR" not in _run(scope, f"cat {user_home / 'Library' / 'Android' / 'other.txt'}", user_home).stdout


@pytest.mark.platforms("macos")
def test_seatbelt_credential_floor_stays_denied_inside_a_broader_allow(tmp_path, monkeypatch):
    user_home, hermes = _home(tmp_path, monkeypatch)
    (user_home / ".ssh").mkdir()
    (user_home / ".ssh" / "id_test").write_text("PRIVATE_KEY_DATA\n", encoding="utf-8")
    (user_home / "notes.txt").write_text("PLAIN_NOTE\n", encoding="utf-8")
    root = user_home / "Code" / "app"
    scope = _scope(hermes, root, _project(hermes, root, "app"))
    real = _resolve(scope, user_home, hermes)
    # Bypass resolution: grant the whole home read-only, as a mistaken allow would.
    broad = ToolchainAccess((canonical_path(user_home),), (), (), real.credential_floor, real.cache_dir, real.env)
    profile = build_macos_seatbelt_profile(scope, access=broad)

    def cat(path: Path) -> subprocess.CompletedProcess:
        return subprocess.run(["sandbox-exec", "-p", profile, "/bin/cat", canonical_path(path)], capture_output=True, text=True, check=False)

    assert "PLAIN_NOTE" in cat(user_home / "notes.txt").stdout
    key = cat(user_home / ".ssh" / "id_test")
    assert key.returncode != 0
    assert "PRIVATE_KEY_DATA" not in key.stdout


@pytest.mark.platforms("macos")
def test_seatbelt_refused_entry_grants_nothing(tmp_path, monkeypatch):
    user_home, hermes = _home(tmp_path, monkeypatch)
    root = user_home / "Code" / "app"
    pid = _project(hermes, root, "app")
    _project(hermes, user_home / "Code" / "other", "other")
    (user_home / "Code" / "other" / "secret.txt").write_text("OTHER_PROJECT_DATA\n", encoding="utf-8")
    _config(hermes, ["~/Code"])

    res = _run(_scope(hermes, root, pid), f"cat {canonical_path(user_home / 'Code' / 'other' / 'secret.txt')}", user_home)

    assert res.returncode != 0
    assert "OTHER_PROJECT_DATA" not in res.stdout


@pytest.mark.platforms("linux")
def test_bubblewrap_toolchains_read_only_and_cache_env(tmp_path, monkeypatch):
    user_home, hermes = _home(tmp_path, monkeypatch)
    (user_home / ".dolt").mkdir()
    (user_home / ".dolt" / "config_global.json").write_text("DOLT_CONFIG\n", encoding="utf-8")
    root = user_home / "Code" / "app"
    scope = _scope(hermes, root, _project(hermes, root, "app"))

    assert "DOLT_CONFIG" in _run(scope, f"cat {canonical_path(user_home / '.dolt' / 'config_global.json')}", user_home).stdout
    assert _run(scope, f"touch {canonical_path(user_home / '.dolt' / 'planted')}", user_home).returncode != 0
    wrote = _run(scope, 'mkdir -p "$GRADLE_USER_HOME" && echo ok > "$GRADLE_USER_HOME/f" && echo "$GRADLE_USER_HOME"', user_home)
    assert wrote.returncode == 0, wrote.stderr
    assert (Path(wrote.stdout.strip()) / "f").read_text(encoding="utf-8") == "ok\n"
