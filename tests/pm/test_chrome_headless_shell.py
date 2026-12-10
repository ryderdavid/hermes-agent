"""chrome-headless-shell: Chrome for Testing's one-shot screenshot browser, for mock posters (hermes-agent-dc5.33).
Pinned from Google's own CfT bucket at the Chrome version chromium pins, optional and never a default."""
from pathlib import Path

import pytest

from pm.defaults import default_package_names
from pm.lock import Lockfile
from pm.packages import ChromeHeadlessShell
from pm.registry import walk
from pm.store import ALL_TARGETS

LOCK = Lockfile(Path(__file__).resolve().parents[2] / "pm" / "lock.json")
STORAGE = "https://storage.googleapis.com/chrome-for-testing-public"
# sha256 of each archive as downloaded from STORAGE on 2026-12-08; each download's md5 matched the
# x-goog-hash Google's bucket publishes for the object.
PUBLISHED = {
    "mac-arm64": "8510b9b1575538aa6a092ed16d981738b2ebf52c5e41ea4c54a7ce16756cdcf5",
    "mac-x64": "4316f7f98213a173e2356406203359cd4ab5b2b2db36cb219b9d99edec746819",
    "linux64": "2536e97d8f410df0394b3e7c4252e88ce9f239f04f3af4e247a26caf45baf49e",
    "win64": "839500db9e1b0865961ce8b05134ba3d3d71b82be5dec236d6c87ecd93e082cd",
}
PLATFORMS = {"darwin-arm64": "mac-arm64", "darwin-x64": "mac-x64", "linux-x64": "linux64",
             "win32-x64": "win64", "win32-arm64": "win64"}


def test_pin_is_chromiums_chrome_version_from_googles_bucket_with_the_published_hashes():
    package = ChromeHeadlessShell()
    version = LOCK.version("chrome-headless-shell")
    assert version == LOCK.version("chromium").partition("+")[2]
    for target in ALL_TARGETS:
        artifacts = LOCK.artifacts("chrome-headless-shell", target)
        if target not in PLATFORMS:
            assert package.missing_reason(target) and not artifacts, target
            continue
        plat = PLATFORMS[target]
        url = f"{STORAGE}/{version}/{plat}/chrome-headless-shell-{plat}.zip"
        assert package.missing_reason(target) is None
        assert package.fetch_urls(version, target) == [url]
        assert artifacts == [{"url": url, "sha256": PUBLISHED[plat]}], target


def test_optional_and_outside_every_default_and_the_chromium_closure():
    package = ChromeHeadlessShell()
    assert package.optional and not package.default and not package.on_path
    assert "chrome-headless-shell" not in default_package_names()
    assert "chrome-headless-shell" not in {p.name for p in walk(["chromium"])}
    # Not Playwright's `chromium_headless_shell-<revision>`: Playwright must not find it in the store root.
    assert package.store_entry("145.0.7632.6", "darwin-arm64") == "chrome-headless-shell-145.0.7632.6-darwin-arm64"


@pytest.mark.parametrize(("target", "relative"), [
    ("darwin-arm64", "chrome-headless-shell-mac-arm64/chrome-headless-shell"),
    ("darwin-x64", "chrome-headless-shell-mac-x64/chrome-headless-shell"),
    ("linux-x64", "chrome-headless-shell-linux64/chrome-headless-shell"),
    ("win32-x64", "chrome-headless-shell-win64/chrome-headless-shell.exe"),
    ("win32-arm64", "chrome-headless-shell-win64/chrome-headless-shell.exe"),
])
def test_binary_is_the_shell_inside_the_extracted_archive(tmp_path, target, relative):
    package = ChromeHeadlessShell()
    entry = tmp_path / package.store_entry("145.0.7632.6", target)
    assert package.binary(entry, target) == entry / relative
    assert "missing" in package.verify(entry, target)
    (entry / relative).parent.mkdir(parents=True)
    (entry / relative).write_bytes(b"browser-fixture")
    assert package.verify(entry, target) == ""
