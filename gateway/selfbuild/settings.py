"""The ``selfbuild`` config section: defaults, and one frozen view of it per run.

Read through the gateway's loader (user file, no ``DEFAULT_CONFIG`` merge), so the section is
presence-sensitive: with no ``selfbuild.enabled: true`` the tag is ordinary text and nothing runs.
A run takes its settings once, when it starts, and carries them into its worker thread; that
thread never reads config again, so it cannot pick up another profile's section.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

TARGETS = ("app", "gateway")
RELEASE_CERT_SHA256 = "e0d6ddb5d4098972dcf88dfd23df5e01552874614762413ee00bb98fa405bb24"

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "max_repair_rounds": 1,
    "context": {"turns": 12, "max_chars": 12000},
    "worker": {
        # The task itself is in {prompt_file}; the query only points at it. `--query-file` is not
        # used: the subscription provider refuses a prompt read from a file (its human-input
        # check), and a long task does not belong on a command line.
        "command": ["hermes", "chat", "-q",
                    "Read the file {prompt_file} and carry out the task it describes, completely.",
                    "-Q", "--yolo", "--in", "{worktree}", "--max-turns", "150", "--run-budget", "3600"],
        "model": "",
        "provider": "",
        # Wall clock for one agent pass; the process group is killed past it.
        "budget_seconds": 3900,
    },
    "repos": {
        "app": {
            "path": "~/Code/hermes-compose",
            "branch": "main",
            "bead_prefix": "hc",
            "env": {"JAVA_HOME": "/Applications/Android Studio.app/Contents/jbr/Contents/Home",
                    "ANDROID_HOME": "~/Library/Android/sdk"},
            "checks": ["./gradlew :app:testDebugUnitTest :app:assembleDebug :app:lintDebug"],
            "check_timeout": 3600,
            "build_command": "./gradlew :app:assembleDebug -PhermesDevBuild={n} -PhermesDevBead={bead}",
            "build_timeout": 1800,
            "apk_glob": "app/build/outputs/apk/debug/*.apk",
            "dev_package": "com.ryderdavid.hermes_you.compose.dev",
            # Empty: the Android SDK's own aapt2 / apksigner (newest build-tools found).
            "badging_command": "",
            "signature_command": "",
            "release_command": "./gradlew :app:assembleRelease",
            "release_apk_glob": "app/build/outputs/apk/release/*-signed.apk",
            "release_package": "com.ryderdavid.hermes_you.compose",
            "release_cert_sha256": RELEASE_CERT_SHA256,
            "releases_dir": "~/Code/hermes-material-releases",
            "release_name": "hermes-compose-{version}.apk",
            "version_file": "app/build.gradle.kts",
            # Optional push / release publishing after a promote; empty = off.
            "publish_command": "",
        },
        "gateway": {
            "path": "~/Code/hermes-agent",
            "branch": "local/epic-runner",
            "bead_prefix": "hermes-agent",
            "env": {},
            # The lint checks that pass on the release branch today, judged against the run's base
            # ({base}); widen to plain `python scripts/check --staged` once the branch is clean.
            "checks": ["scripts/run-in-hermes-env python scripts/check --staged --base {base} "
                       "--only ruff,health,blob-size,shebangs,case-collisions,lazy-deps",
                       "scripts/run_tests.sh {changed_tests} tests/gateway/selfbuild"],
            "check_timeout": 3600,
            "live_deploy_command": "~/Code/handoffs/epic-runner-live-deploy.sh {sha}",
        },
    },
    "dev_gateway": {
        "profile": "dev",
        "bind": "127.0.0.1",
        "api_port": 8652,
        "dashboard_port": 9121,
        "label": "ai.hermes.dev",
        # What clients are told to open; empty = http://<bind>:<dashboard_port>.
        "public_url": "",
        "launcher": ["/bin/bash", "{checkout}/scripts/run-in-hermes-env", "hermes"],
        "health_timeout": 600,
    },
}


def _merge(base: dict, over: Any) -> dict:
    out = copy.deepcopy(base)
    if not isinstance(over, dict):
        return out
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        elif value is not None:
            out[key] = copy.deepcopy(value)
    return out


@dataclass(frozen=True)
class Settings:
    """The merged ``selfbuild`` section. ``data`` is never mutated after construction."""

    data: dict = field(default_factory=lambda: copy.deepcopy(DEFAULTS))

    @property
    def enabled(self) -> bool:
        return self.data.get("enabled") is True

    @property
    def max_repair_rounds(self) -> int:
        return max(0, int(self.data.get("max_repair_rounds") or 0))

    @property
    def worker(self) -> dict:
        return self.data["worker"]

    @property
    def context(self) -> dict:
        return self.data["context"]

    @property
    def dev_gateway(self) -> dict:
        return self.data["dev_gateway"]

    def repo(self, target: str) -> dict:
        if target not in TARGETS:
            raise KeyError(target)
        return self.data["repos"][target]

    def repo_path(self, target: str) -> Path:
        return Path(str(self.repo(target)["path"])).expanduser()


def parse_settings(raw: Any) -> Settings:
    """``Settings`` for a raw ``selfbuild`` section (``None`` / garbage = the defaults, disabled)."""
    return Settings(_merge(DEFAULTS, raw))


def load_settings() -> Settings:
    """The section of the profile in scope now. A config that cannot be read is the defaults:
    the feature is off, never half-configured."""
    raw: Optional[dict] = None
    try:
        from hermes_cli.config_effective import load_user_config_effective
        loaded = load_user_config_effective()
        raw = loaded.get("selfbuild") if isinstance(loaded, dict) else None
    except Exception:
        import logging
        logging.getLogger(__name__).debug("selfbuild: config unreadable", exc_info=True)
    return parse_settings(raw)


def fill(template: str, values: dict) -> str:
    """Replace ``{name}`` placeholders by plain substitution: shell braces in a configured
    command (``${VAR}``, ``{a,b}``) are left alone."""
    out = str(template)
    for key, value in values.items():
        out = out.replace("{" + key + "}", str(value))
    return out
