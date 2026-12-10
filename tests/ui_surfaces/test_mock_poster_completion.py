"""A poster run is done once its PNG is complete, even when the browser never exits (2026-12-07: chrome-headless-shell
on macOS writes the screenshot and stays up), and the poster browser prefers a headless shell, pm's first
(hermes-agent-dc5.33). The browsers here are stand-in scripts; nothing real is launched."""
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ui_surfaces import mock_posters
from tests.waiting import wait_until
from ui_surfaces.mock_posters import PngWritten, run_in_own_group

PNG = mock_posters.PNG_MAGIC + b"\x00" * 24 + b"\x00\x00\x00\x00" + mock_posters.PNG_END


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _stand_in(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _hanging_browser(tmp_path: Path, write: bytes | None) -> Path:
    """Starts a helper in its group (as Chromium does), records both pids, writes *write* to the
    ``--screenshot=`` path when given, then never exits."""
    return _stand_in(tmp_path / "browser", f"""
import os, subprocess, sys, time
from pathlib import Path
helper = subprocess.Popen(["sleep", "120"])
Path({str(tmp_path / "pids")!r}).write_text(f"{{os.getpid()}} {{helper.pid}}")
out = next(a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--screenshot="))
data = {write!r}
if data is not None:
    Path(out).write_bytes(data)
time.sleep(120)
""")


def _pids(tmp_path: Path) -> list[int]:
    return [int(pid) for pid in (tmp_path / "pids").read_text().split()]


def _all_gone(tmp_path: Path) -> None:
    pids = _pids(tmp_path)
    wait_until(lambda: not any(_alive(pid) for pid in pids), timeout=5,
               what="the browser or its helper outlived the run")


def test_a_browser_that_writes_its_png_and_hangs_succeeds_and_leaves_nothing(tmp_path):
    out = tmp_path / "poster.png"
    browser = _hanging_browser(tmp_path, PNG)
    started = time.monotonic()
    run_in_own_group([str(browser), f"--screenshot={out}"], timeout=30, cwd=str(tmp_path), done=PngWritten(out))
    assert time.monotonic() - started < 10, "the run waited for an exit that never comes"
    assert out.read_bytes() == PNG
    _all_gone(tmp_path)


def test_a_browser_that_never_writes_times_out_and_its_group_is_killed(tmp_path):
    out = tmp_path / "poster.png"
    browser = _hanging_browser(tmp_path, None)
    with pytest.raises(subprocess.TimeoutExpired):
        run_in_own_group([str(browser), f"--screenshot={out}"], timeout=2, cwd=str(tmp_path), done=PngWritten(out))
    _all_gone(tmp_path)


def test_a_half_written_png_is_not_done(tmp_path):
    out = tmp_path / "poster.png"
    browser = _hanging_browser(tmp_path, PNG[:-len(mock_posters.PNG_END)])  # no IEND: still being written
    with pytest.raises(subprocess.TimeoutExpired):
        run_in_own_group([str(browser), f"--screenshot={out}"], timeout=2, cwd=str(tmp_path), done=PngWritten(out))
    _all_gone(tmp_path)


def test_png_written_needs_magic_end_and_a_stable_size(tmp_path):
    out = tmp_path / "poster.png"
    done = PngWritten(out)
    assert not done()  # nothing yet
    out.write_bytes(PNG)
    assert not done()  # first sight: the size may still grow
    assert done()  # the same size twice
    out.write_bytes(b"GIF89a" + PNG[6:])
    assert not done() and not done()  # not a PNG


def test_the_chromium_renderer_returns_the_png_of_a_browser_that_never_exits(tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / mock_posters.POSTER_PAGE).write_text("<!doctype html>", encoding="utf-8")
    browser = _hanging_browser(tmp_path, PNG)
    job = mock_posters.PosterJob("p_" + "2" * 32, [], [], "android-m3e", "populated")
    assert mock_posters.ChromiumRenderer(str(browser), bundle)(job) == PNG
    _all_gone(tmp_path)


def _shell(root: Path, revision: int) -> Path:
    binary = root / f"chromium_headless_shell-{revision}" / "chrome-headless-shell-mac-arm64" / "chrome-headless-shell"
    binary.parent.mkdir(parents=True)
    return _stand_in(binary, "")


def test_the_newest_headless_shell_is_found(tmp_path):
    _shell(tmp_path, 1194)
    newest = _shell(tmp_path, 1200)
    (tmp_path / "chromium-1208").mkdir()  # a full Chromium entry is not a headless shell
    assert mock_posters.headless_shell_executable([tmp_path / "missing", tmp_path]) == str(newest)
    assert mock_posters.headless_shell_executable([tmp_path / "missing"]) is None


def test_poster_browser_order_override_then_pm_shell_then_playwright_shell_then_full_chromium(tmp_path, monkeypatch):
    import pm
    from hermes_cli import browser_runtime

    installed = None
    monkeypatch.setattr(pm, "installed_package", lambda name: installed if name == "chrome-headless-shell" else None)
    monkeypatch.setattr(browser_runtime, "chromium_executable", lambda: "/full/chromium")
    monkeypatch.setattr(mock_posters, "_playwright_roots", lambda: [tmp_path])
    monkeypatch.delenv(mock_posters.EXECUTABLE_ENV, raising=False)
    assert mock_posters.poster_executable() == "/full/chromium"
    shell = _shell(tmp_path, 1200)
    assert mock_posters.poster_executable() == str(shell)
    pm_shell = _stand_in(tmp_path / "chrome-headless-shell", "")
    installed = _Installed(pm_shell)
    assert mock_posters.poster_executable() == str(pm_shell)
    monkeypatch.setenv(mock_posters.EXECUTABLE_ENV, "/my/browser")
    assert mock_posters.poster_executable() == "/my/browser"


class _Installed:
    def __init__(self, binary: Path) -> None:
        self.path, self.binary = binary.parent, binary


def test_pms_headless_shell_is_used_only_when_installed_and_executable(tmp_path, monkeypatch):
    import pm

    asked = []
    found: dict = {}
    monkeypatch.setattr(pm, "installed_package", lambda name: asked.append(name) or found.get(name))
    assert mock_posters.pm_headless_shell() is None
    assert asked == ["chrome-headless-shell"]
    binary = tmp_path / "chrome-headless-shell"
    found["chrome-headless-shell"] = _Installed(binary)
    assert mock_posters.pm_headless_shell() is None  # recorded, but the file is gone
    _stand_in(binary, "")
    assert mock_posters.pm_headless_shell() == str(binary)

    def unreadable(name):
        raise ValueError("damaged facts")

    monkeypatch.setattr(pm, "installed_package", unreadable)
    assert mock_posters.pm_headless_shell() is None


def test_pm_store_and_playwright_cache_are_searched(tmp_path, monkeypatch):
    import pm

    class Installed:
        path = tmp_path / "tools" / "chromium-1208"

    monkeypatch.setattr(pm, "installed_package", lambda name: Installed())
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "pw"))
    roots = mock_posters._playwright_roots()
    assert roots[:2] == [tmp_path / "tools", tmp_path / "pw"]
    assert roots[2].name == "ms-playwright"
