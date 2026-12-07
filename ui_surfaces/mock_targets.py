"""A mock's target platforms (openspec mock-studio design MS4a).

First match wins: the owner's explicit choice (passed by the model as ``targets``, or added in the Studio),
the project's declaration (``mock_targets`` in ``openspec/config.yaml``, else ``.hermes/project.yaml``),
the platforms the session's project actually builds, and then all four packs. The model may repeat or
narrow what the project says, and may name a platform the owner named in this chat; any other platform is
refused with the allowed set.

Inference reads build files, and for a cross-platform template (Flutter) counts a platform only when the
project's own build scripts, CI workflows or release config build it: the default ``ios/`` and ``macos/``
folders of a fork that ships only Android are not targets.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .mock import PACKS

ALL = tuple(PACKS)
OWNER, PROJECT, INFERRED, DEFAULT = "owner", "project", "inferred", "default"
SOURCE_TEXT = {OWNER: "the owner's choice", PROJECT: "the project's mock_targets",
               INFERRED: "the project's build files", DEFAULT: "no platform found, so all four"}
# Words in the owner's own messages that name a platform (MS4a rule 1).
_OWNER_WORDS = {
    "android-m3e": re.compile(r"\bandroid\b", re.IGNORECASE),
    "ios-26": re.compile(r"\b(?:ios|iphone|ipad|ipados)\b", re.IGNORECASE),
    "macos-26": re.compile(r"\b(?:macos|mac os|os x|mac app|for (?:the )?mac)\b", re.IGNORECASE),
    "web-saas": re.compile(r"\b(?:web ?app|website|web|browser|saas)\b", re.IGNORECASE),
}
# ``flutter build <x>`` (and its CI spellings) -> pack.
_BUILD_WORDS = {
    "android-m3e": re.compile(r"\b(?:build\s+(?:apk|appbundle)|assemble(?:Release|Debug)|bundleRelease)\b"),
    "ios-26": re.compile(r"\bbuild\s+(?:ios|ipa)\b|\bxcodebuild\b.*\biphoneos\b"),
    "macos-26": re.compile(r"\bbuild\s+macos\b"),
    "web-saas": re.compile(r"\bbuild\s+web\b"),
}
_WEB_DEPENDENCIES = ("vite", "react", "react-dom", "next", "vue", "svelte", "@sveltejs/kit", "@angular/core",
                     "nuxt", "solid-js", "astro", "preact")
_MAX_SCANNED_FILES = 200
_MAX_FILE_BYTES = 262144


@dataclass(frozen=True)
class Targets:
    targets: list[str]
    source: str

    def describe(self) -> str:
        return f"targets: {', '.join(self.targets)}, from {SOURCE_TEXT[self.source]}"


class TargetsRefused(Exception):
    def __init__(self, message: str, allowed: list[str]) -> None:
        self.message, self.allowed = message, allowed
        super().__init__(message)


def _read(path: Path) -> str:
    try:
        if path.is_file() and path.stat().st_size <= _MAX_FILE_BYTES:
            return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return ""


def declared(project: Path) -> list[str] | None:
    """``mock_targets`` from the project's config, when it names known packs."""
    import yaml
    for relative in ("openspec/config.yaml", ".hermes/project.yaml"):
        text = _read(project / relative)
        if not text:
            continue
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError:
            continue
        values = data.get("mock_targets") if isinstance(data, dict) else None
        if isinstance(values, list) and (packs := [v for v in ALL if v in values]):
            return packs
    return None


def _build_texts(project: Path) -> str:
    """The project's build scripts, CI workflows and release config, as one text."""
    patterns = (".github/workflows/*.yml", ".github/workflows/*.yaml", "codemagic.yaml", "bitrise.yml",
                ".gitlab-ci.yml", "Makefile", "justfile", "*.sh", "scripts/*", "tools/*", "fastlane/Fastfile",
                "android/fastlane/Fastfile", "ios/fastlane/Fastfile", "package.json")
    texts, seen = [], 0
    for pattern in patterns:
        for path in sorted(project.glob(pattern)):
            if seen >= _MAX_SCANNED_FILES:
                break
            seen += 1
            texts.append(_read(path))
    return "\n".join(texts)


def _flutter(project: Path) -> set[str]:
    built, texts = set(), _build_texts(project)
    for pack, words in _BUILD_WORDS.items():
        if words.search(texts):
            built.add(pack)
    return built


def _apple(project: Path) -> set[str]:
    found = set()
    package = _read(project / "Package.swift")
    if re.search(r"\.iOS\(", package):
        found.add("ios-26")
    if re.search(r"\.macOS\(", package):
        found.add("macos-26")
    for pbxproj in list(project.glob("*.xcodeproj/project.pbxproj"))[:4]:
        text = _read(pbxproj)
        if re.search(r"SDKROOT = iphoneos|SUPPORTED_PLATFORMS = \"[^\"]*iphoneos", text):
            found.add("ios-26")
        if re.search(r"SDKROOT = macosx|SUPPORTED_PLATFORMS = \"[^\"]*macosx", text):
            found.add("macos-26")
    return found


def _web(project: Path) -> bool:
    try:
        package = json.loads(_read(project / "package.json") or "{}")
    except ValueError:
        package = {}
    deps = {**(package.get("dependencies") or {}), **(package.get("devDependencies") or {})} if isinstance(
        package, dict) else {}
    return any(name in deps for name in _WEB_DEPENDENCIES) or (project / "index.html").is_file()


def inferred(project: Path) -> list[str]:
    """The packs the project at *project* actually builds; empty when nothing says."""
    if not project.is_dir():
        return []
    pubspec = _read(project / "pubspec.yaml")
    if re.search(r"^\s*flutter\s*:", pubspec, re.MULTILINE) or "sdk: flutter" in pubspec:
        found = _flutter(project)  # template folders count only when something builds them
    else:
        found = _apple(project)
        manifest = [p for pattern in ("AndroidManifest.xml", "src/main/AndroidManifest.xml", "*/src/main/AndroidManifest.xml")
                    for p in project.glob(pattern)]
        gradle = "".join(_read(p) for p in [*project.glob("build.gradle*"), *project.glob("app/build.gradle*")][:4])
        if manifest or "com.android.application" in gradle:
            found.add("android-m3e")
        if _web(project):
            found.add("web-saas")
    return [pack for pack in ALL if pack in found]


def owner_named(owner_texts) -> set[str]:
    named = set()
    for text in owner_texts:
        if isinstance(text, str):
            named |= {pack for pack, words in _OWNER_WORDS.items() if words.search(text)}
    return named


def project_targets(project: Path | None) -> Targets:
    """What the project says, with no choice by the owner: declaration, inference, or all four."""
    if project is not None:
        if (packs := declared(project)) is not None:
            return Targets(packs, PROJECT)
        if packs := inferred(project):
            return Targets(packs, INFERRED)
    return Targets(list(ALL), DEFAULT)


def resolve(requested, project: Path | None, owner_texts=()) -> Targets:
    """The target set for a new mock. *requested* is the model's ``targets`` (``None`` when absent)."""
    base = project_targets(project)
    if requested is None:
        return base
    if not isinstance(requested, list) or not requested or not all(isinstance(t, str) for t in requested):
        raise TargetsRefused("targets must be a non-empty list of pack ids.", base.targets)
    if unknown := [t for t in requested if t not in PACKS]:
        raise TargetsRefused(f"Unknown pack {unknown[0]!r}: use one of {', '.join(ALL)}.", base.targets)
    allowed = set(base.targets) | owner_named(owner_texts)
    if added := [t for t in requested if t not in allowed]:
        raise TargetsRefused(f"{', '.join(added)} is not a platform the owner or the project named. Allowed "
                             f"targets: {', '.join(base.targets)} ({SOURCE_TEXT[base.source]}). Leave targets out, "
                             "or use only those, unless the owner names another platform.", base.targets)
    return Targets([pack for pack in ALL if pack in requested], OWNER)
