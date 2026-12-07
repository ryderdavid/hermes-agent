"""The poster worker must not leave Chromium helper processes behind (2026-12-07 storm pattern)."""
import os
import subprocess
import time
from pathlib import Path

import pytest

from ui_surfaces.mock_posters import run_in_own_group


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_a_timed_out_run_kills_its_children_too(tmp_path: Path):
    pidfile = tmp_path / "child.pid"
    command = ["/bin/sh", "-c", f"sleep 120 & echo $! > {pidfile}; wait"]
    with pytest.raises(subprocess.TimeoutExpired):
        run_in_own_group(command, timeout=1, cwd=str(tmp_path))
    child = int(pidfile.read_text())
    time.sleep(0.3)
    assert not _alive(child), "a helper process outlived the timed-out run"


def test_a_finished_run_leaves_no_helpers_behind(tmp_path: Path):
    pidfile = tmp_path / "helper.pid"
    # The main process exits at once but leaves a background helper in its group, as Chromium can.
    command = ["/bin/sh", "-c", f"sleep 120 & echo $! > {pidfile}"]
    run_in_own_group(command, timeout=10, cwd=str(tmp_path))
    helper = int(pidfile.read_text())
    time.sleep(0.3)
    assert not _alive(helper)


def test_a_failing_run_raises_with_its_error(tmp_path: Path):
    with pytest.raises(subprocess.CalledProcessError):
        run_in_own_group(["/bin/sh", "-c", "echo boom >&2; exit 3"], timeout=10, cwd=str(tmp_path))
