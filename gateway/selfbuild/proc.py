"""Running the commands a self-build run needs: git, the worker agent, checks, builds.

One blocking call with a wall-clock limit and a cancel event. The child gets its own process
group, and the whole group is killed on cancel or timeout, so an agent's own children (a
Gradle daemon it started, a test runner) do not outlive the run.
"""

from __future__ import annotations

import collections
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence, Union

Command = str | Sequence[str]
_TAIL_LINES = 200
_KILL_GRACE_S = 5.0


class Cancelled(Exception):
    """The owner abandoned the run while a command ran."""


class StepFailed(Exception):
    """A phase of a run failed. ``phase`` is the run state it failed in."""

    def __init__(self, phase: str, summary: str, log_tail: str = ""):
        super().__init__(summary)
        self.phase, self.summary, self.log_tail = phase, summary, log_tail


@dataclass
class Result:
    returncode: int
    output: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


def tail(text: str, lines: int = 60, chars: int = 4000) -> str:
    return "\n".join((text or "").splitlines()[-lines:])[-chars:]


def _kill_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
        try:
            os.killpg(proc.pid, sig)  # windows-footgun: ok — self-build runs on the owner's Mac (launchd, bash)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(timeout=_KILL_GRACE_S)
            return
        except subprocess.TimeoutExpired:
            continue


class Proc:
    """Runs one command. Tests replace commands with scripts, not this class."""

    def run(self, command: Command, *, cwd: str | Path, env: Optional[dict] = None,
            timeout: Optional[float] = None, log: Optional[Callable[[str], None]] = None,
            cancel: Optional[threading.Event] = None) -> Result:
        argv = ["/bin/bash", "-c", command] if isinstance(command, str) else [str(a) for a in command]
        try:
            proc = subprocess.Popen(
                argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                start_new_session=True)  # detached-spawn: ok — awaited here; cancel and timeout kill its group
        except OSError as exc:
            return Result(127, f"could not start {argv[0]}: {exc}")
        lines: collections.deque = collections.deque(maxlen=_TAIL_LINES)

        def read() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.rstrip("\n")
                lines.append(line)
                if log is not None:
                    log(line)

        reader = threading.Thread(target=read, daemon=True, name="selfbuild-proc-reader")
        reader.start()
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        timed_out = False
        while True:
            try:
                proc.wait(timeout=0.05)
                break
            except subprocess.TimeoutExpired:
                pass
            if cancel is not None and cancel.is_set():
                _kill_group(proc)
                reader.join(timeout=2)
                raise Cancelled()
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                _kill_group(proc)
                break
        reader.join(timeout=5)
        return Result(proc.returncode if proc.returncode is not None else -9, "\n".join(lines),
                      timed_out)


def git(repo: str | Path, *args: str, check: bool = True) -> str:
    """One quick git command in *repo*; its trimmed stdout. Raises ``StepFailed`` on failure."""
    proc = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, timeout=300, check=False,
                          text=True, encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise StepFailed("working", f"git {args[0]} failed", (proc.stderr or proc.stdout).strip()[-2000:])
    return (proc.stdout or "").strip()


def git_ok(repo: str | Path, *args: str) -> bool:
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, timeout=300, check=False).returncode == 0
