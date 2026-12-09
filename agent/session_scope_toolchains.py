"""Toolchain resources and per-project tool caches that confined execution may use.

A confined shell may read the declared toolchain roots (``terminal.sandbox.toolchain_roots`` plus
``extra_toolchain_roots`` in the owning profile's config) and write one Hermes-owned tool cache per
project; tool cache variables point there so builds never need the user's own caches. A never-grant
floor (credentials, Hermes state, other projects, discovery roots) refuses any configured entry that
equals, lies inside or contains one of its paths, whatever the config says.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from agent.session_scope import SessionScope, canonical_path, path_within_root
from hermes_constants import (
    get_hermes_home,
    profile_name_for_home,
    reset_hermes_home_override,
    set_hermes_home_override,
)

logger = logging.getLogger(__name__)

# Credential stores under HOME. Besides refusing config entries, these are denied explicitly after
# every allow in the Seatbelt profile, so no broader allow can re-open them.
CREDENTIAL_FLOOR = (
    ".ssh", ".gnupg", ".aws", ".config/gcloud", ".azure", ".config/gh", ".docker", ".kube",
    "Library/Keychains", ".android", ".netrc", ".npmrc", ".pypirc",
)

# Tool cache variables set for confined shells, each pointing at a subfolder of the project cache.
CACHE_ENV_SUBDIRS = (
    ("GRADLE_USER_HOME", "gradle"),
    ("npm_config_cache", "npm"),
    ("PIP_CACHE_DIR", "pip"),
    ("UV_CACHE_DIR", "uv"),
    ("CARGO_HOME", "cargo"),
    ("GOMODCACHE", "go/mod"),
    ("GOCACHE", "go/build"),
    ("XDG_CACHE_HOME", "xdg"),
    # Android tools keep settings and the debug keystore here. The real ~/.android is in the
    # credential floor (it holds the owner's debug signing key), so a sandboxed build gets its own.
    ("ANDROID_USER_HOME", "android"),
)

# Hermes-owned folders a confined shell may read (never write): installed skills, whose SKILL.md
# tells the agent to open references/ and run scripts/, and the tool binaries Hermes puts on PATH
# (ripgrep, node, python, ffmpeg). Neither holds secrets; skill text already reaches the agent
# through skill_view. Everything else under HERMES_HOME stays denied.
HERMES_READ_ONLY_SUBDIRS = ("skills", "tools", "node")

# JDKs outside HOME, tried in order when the inherited JAVA_HOME is unset or unreadable inside the
# sandbox: macOS ships only a /usr/bin/java stub, so Gradle fails with "Unable to locate a Java Runtime".
JAVA_HOME_CANDIDATES = (
    "/Applications/Android Studio.app/Contents/jbr/Contents/Home",
    "/opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home",
    "/opt/homebrew/opt/openjdk@17/libexec/openjdk.jdk/Contents/Home",
    "/opt/homebrew/opt/openjdk/libexec/openjdk.jdk/Contents/Home",
    "/usr/lib/jvm/default-java",
)

_REPORTED_REFUSALS: set[tuple[str, str]] = set()


@dataclass(frozen=True)
class ToolchainAccess:
    read_only: tuple[str, ...]
    # Symlinks on the way to a granted root (``~/Library/Android/sdk`` -> external drive): tools
    # reach toolchains through them, so the link itself must be visible even inside a denied tree.
    links: tuple[tuple[str, str], ...]
    refused: tuple[str, ...]
    credential_floor: tuple[str, ...]
    cache_dir: Optional[str]
    env: tuple[tuple[str, str], ...]
    # Hermes-owned read-only folders (HERMES_READ_ONLY_SUBDIRS), kept apart from configured roots.
    hermes_read_only: tuple[str, ...] = ()


def hermes_read_only_roots(hermes_real: str) -> tuple[str, ...]:
    """Existing Hermes-owned folders a confined session may read (see HERMES_READ_ONLY_SUBDIRS)."""
    out: list[str] = []
    for sub in HERMES_READ_ONLY_SUBDIRS:
        path = os.path.join(hermes_real, sub)
        if os.path.isdir(path):
            real = canonical_path(path)
            # A link out of HERMES_HOME (skills -> ~/Code/x) would open its target: keep only real subfolders.
            if real.startswith(hermes_real.rstrip(os.sep) + os.sep) and real not in out:
                out.append(real)
    return tuple(out)


def _java_home(floor: Iterable[str], home_real: str, read_only: Iterable[str]) -> Optional[str]:
    """A JAVA_HOME the sandbox can read: the inherited one if visible, else the first installed candidate."""
    readable = tuple(read_only)

    def visible(path: str) -> bool:
        real = canonical_path(path)
        if any(path_within_root(real, f) for f in floor):
            return False
        return not path_within_root(real, home_real) or any(path_within_root(real, r) for r in readable)

    inherited = os.environ.get("JAVA_HOME", "")
    if inherited and os.path.isfile(os.path.join(inherited, "bin", "java")) and visible(inherited):
        return None  # already usable; leave it alone
    for cand in JAVA_HOME_CANDIDATES:
        if os.path.isfile(os.path.join(cand, "bin", "java")) and visible(cand):
            return cand
    return None


def _with_profile(profile_home: Optional[str], fn):
    token = set_hermes_home_override(profile_home) if profile_home else None
    try:
        return fn()
    finally:
        if token is not None:
            reset_hermes_home_override(token)


def _configured_roots() -> list[str]:
    from hermes_cli.config import load_config_readonly

    terminal = load_config_readonly().get("terminal") or {}
    sandbox = terminal.get("sandbox") if isinstance(terminal, dict) else None
    sandbox = sandbox if isinstance(sandbox, dict) else {}
    roots: list[str] = []
    for key in ("toolchain_roots", "extra_toolchain_roots"):
        value = sandbox.get(key) or []
        for entry in [value] if isinstance(value, str) else value:
            if str(entry).strip():
                roots.append(str(entry).strip())
    return roots


def _project_folders() -> Optional[list[str]]:
    """Every project folder in the profile's projects DB, or ``None`` when it cannot be read."""
    from hermes_cli import projects_db

    if not projects_db.projects_db_path().exists():
        return []
    try:
        with projects_db.connect_closing() as conn:
            projects = projects_db.list_projects(conn, include_archived=True)
    except sqlite3.Error as exc:
        logger.warning("sandbox toolchains: projects DB unreadable (%s); refusing non-default entries", exc)
        return None
    return [f.path for p in projects for f in p.folders if f.path]


def _overlaps(a: str, b: str) -> bool:
    return path_within_root(a, b) or path_within_root(b, a)


def _profile_label(profile_home: Optional[str]) -> str:
    name = profile_name_for_home(profile_home or get_hermes_home()) or "default"
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def profile_cache_root(home_real: str, profile_home: Optional[str]) -> Path:
    """Parent of every project tool cache for one profile, under the OS cache directory."""
    if sys.platform == "darwin":
        base = Path(home_real) / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path(home_real) / ".cache")
    return base / "hermes-sandbox" / _profile_label(profile_home)


def tool_cache_dir(scope: SessionScope, home_real: str) -> Optional[str]:
    """The writable tool cache for *scope*: per profile and project, or the session scratch."""
    if scope.mode == "project" and scope.project_id:
        project = re.sub(r"[^A-Za-z0-9._-]", "_", scope.project_id)
        return str(profile_cache_root(home_real, scope.profile_home) / project)
    scratch = scope.normalized_scratch()
    return os.path.join(scratch, ".tool-cache") if scratch else None


def _make_private_dirs(path: str) -> None:
    """Create *path* and its missing parents as 0700 (os.makedirs applies mode to the leaf only)."""
    missing: list[str] = []
    cur = path
    while not os.path.exists(cur) and cur != os.path.dirname(cur):
        missing.append(cur)
        cur = os.path.dirname(cur)
    for d in reversed(missing):
        try:
            os.mkdir(d, 0o700)
        except FileExistsError:
            pass  # a concurrent confined command created it first


def _symlink_hops(path: str) -> list[tuple[str, str]]:
    """``(link, real target)`` for each symlink met while resolving *path* component by component."""
    hops: list[tuple[str, str]] = []
    cur = os.sep
    for part in Path(path).parts[1:]:
        nxt = os.path.join(cur, part)
        if os.path.islink(nxt):
            target = os.path.realpath(nxt)
            hops.append((nxt, target))
            nxt = target
        cur = nxt
    return hops


def _report_refusal(profile: str, entry: str, reason: str) -> None:
    if (profile, entry) not in _REPORTED_REFUSALS:
        _REPORTED_REFUSALS.add((profile, entry))
        logger.warning("sandbox toolchains: refused %r for profile %s (%s)", entry, profile, reason)


def resolve_toolchain_access(
    scope: SessionScope,
    *,
    home_real: str,
    hermes_real: str,
    extra_denied_roots: Iterable[str] = (),
    create_cache: bool = True,
) -> ToolchainAccess:
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    profile = _profile_label(scope.profile_home)
    configured = _with_profile(scope.profile_home, _configured_roots)
    folders = _with_profile(scope.profile_home, _project_folders)
    defaults = set(DEFAULT_CONFIG["terminal"]["sandbox"]["toolchain_roots"])

    credential_floor = tuple(canonical_path(os.path.join(home_real, rel)) for rel in CREDENTIAL_FLOOR)
    own_roots = set(scope.normalized_roots())
    floor = [*credential_floor, hermes_real, *(canonical_path(d) for d in extra_denied_roots if d)]
    floor += [canonical_path(f) for f in folders or () if canonical_path(f) not in own_roots]

    read_only: list[str] = []
    links: list[tuple[str, str]] = []
    refused: list[str] = []
    for entry in configured:
        expanded = os.path.expandvars(entry)
        if "$" in expanded:
            continue  # an unset variable names nothing to grant
        candidate = expanded.replace("~", home_real, 1) if expanded.startswith("~") else expanded
        if not os.path.isabs(candidate) or not os.path.exists(candidate):
            continue
        real = canonical_path(candidate)
        hit = next((f for f in floor if _overlaps(real, f)), None)
        if hit is not None:
            refused.append(entry)
            _report_refusal(profile, entry, f"overlaps {hit}")
        elif folders is None and entry not in defaults:
            refused.append(entry)
            _report_refusal(profile, entry, "projects DB unreadable")
        elif real not in read_only:
            read_only.append(real)
            links.extend(h for h in _symlink_hops(candidate) if h not in links)

    cache_dir = tool_cache_dir(scope, home_real)
    if cache_dir and create_cache:
        _make_private_dirs(cache_dir)
        cache_dir = canonical_path(cache_dir)
    env = tuple((var, os.path.join(cache_dir, sub)) for var, sub in CACHE_ENV_SUBDIRS) if cache_dir else ()
    java_home = _java_home(floor, home_real, read_only)
    if java_home:
        env = (*env, ("JAVA_HOME", java_home))
    return ToolchainAccess(
        tuple(read_only), tuple(links), tuple(refused), credential_floor, cache_dir, env,
        hermes_read_only_roots(hermes_real),
    )
