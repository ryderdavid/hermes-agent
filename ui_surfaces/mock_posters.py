"""Mock posters: static PNGs of a mock, rendered on the Mac (openspec mock-studio design MS8, tasks 2.7).

The transcript shows a mock as a poster strip, never a live WebView. Posters are rendered by headless Chromium
loading the SAME bundled Studio page and packs the app draws with (the app's built ``assets/mock_studio/``,
copied into ``ui_surfaces/mock_studio_bundle/`` at release), fed the same node tree, so a poster is exactly
what the live Studio draws. One poster per target pack and state (populated, empty, error) at compact
width, cached under the Hermes home keyed by fragment hash, pack, pack version, state and width class, and
served by reference (``ui.mock.poster.get``), never inside the surface envelope.

The page contract (owned by the app's Studio bundle): ``poster.html`` beside a ``poster-data.js`` that sets
``window.HERMES_MOCK_POSTER = {tree, rules, pack, state, width_class}``; the page draws it with element and
CSSOM APIs exactly as the live Studio does. When the bundle or Chromium is missing the worker is down: the
card shows the mock's fallback text and the live Studio still works.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from . import diagnostics, mock

STATES = ("populated", "empty", "error")
WIDTH_CLASS = "compact"
# The viewport each width class is drawn at (compact < 600, medium 600-839, expanded >= 840), and the height.
WIDTH_PX = {"compact": 412, "medium": 720, "expanded": 1024}
HEIGHT_PX = 892
BUNDLE_DIR = Path(__file__).resolve().parent / "mock_studio_bundle"
POSTER_PAGE = "poster.html"
POSTER_DATA = "poster-data.js"
RENDER_TIMEOUT_SECONDS = 45
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PNG_END = b"IEND\xaeB`\x82"  # the IEND chunk's type and CRC: the last 8 bytes of every complete PNG
MAX_POSTER_BYTES = 4 * 1024 * 1024
POLL_SECONDS = 0.25
# An explicit browser for posters, ahead of every other choice (see ``poster_executable``).
EXECUTABLE_ENV = "HERMES_MOCK_POSTER_CHROMIUM"


@dataclass(frozen=True)
class PosterJob:
    poster_id: str
    tree: list
    rules: list
    pack: str
    state: str
    width_class: str = WIDTH_CLASS

    def page_data(self) -> dict:
        return {"tree": self.tree, "rules": self.rules, "pack": self.pack, "state": self.state,
                "width_class": self.width_class}


class Renderer(Protocol):
    def __call__(self, job: PosterJob) -> bytes: ...


def pack_version(bundle: Path | None, pack: str) -> str:
    """The bundled pack's version (``packs/manifest.json``: ``{pack: {"version": ...}}``); ``0`` when unknown."""
    if bundle is None:
        return "0"
    try:
        entry = json.loads((bundle / "packs" / "manifest.json").read_text(encoding="utf-8")).get(pack) or {}
        return str(entry.get("version") or "0")
    except (OSError, ValueError, AttributeError):
        return "0"


def poster_id(fragment_hash: str, pack: str, version: str, state: str, width_class: str = WIDTH_CLASS) -> str:
    key = "\0".join((fragment_hash, pack, version, state, width_class))
    return "p_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def jobs_for(payload: dict, bundle: Path | None) -> list[PosterJob]:
    """Every poster a mock revision has: each target pack (first target first) in each poster state."""
    tree, rules = payload.get("tree") or [], payload.get("rules") or []
    digest = mock.fragment_hash(tree, rules)
    targets = [pack for pack in payload.get("targets") or [payload.get("pack")] if pack in mock.PACKS]
    return [PosterJob(poster_id(digest, pack, pack_version(bundle, pack), state), tree, rules, pack, state)
            for pack in targets for state in STATES]


class PosterCache:
    """PNGs by poster id, in one directory under the Hermes home."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _path(self, pid: str) -> Path:
        return self.directory / f"{pid}.png"

    def get(self, pid: str) -> bytes | None:
        if not (pid.startswith("p_") and len(pid) == 34 and all(c in "0123456789abcdef" for c in pid[2:])):
            return None
        try:
            return self._path(pid).read_bytes()
        except OSError:
            return None

    def has(self, pid: str) -> bool:
        return self._path(pid).is_file()

    def put(self, pid: str, data: bytes) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        partial = self._path(pid).with_suffix(".part")
        partial.write_bytes(data)
        partial.replace(self._path(pid))


def poster_directory(home: Path) -> Path:
    return home / "cache" / "mock_posters"


def run_in_own_group(command: list[str], *, timeout: float, cwd: str,
                     done: Callable[[], bool] | None = None) -> None:
    """Run ``command`` in its own session and process group, waiting for the main process only, or, with
    *done*, until ``done()`` says the work is finished (polled every ``POLL_SECONDS``): headless Chromium
    can write its screenshot and then never exit (2026-12-07, chrome-headless-shell on macOS). On
    timeout, failure or ``done()`` the whole group is killed, and after a normal exit any helper left in
    the group is killed too, so Chromium's renderer, GPU and utility processes never outlive the run. A
    plain ``subprocess.run(timeout=...)`` kills only the direct child and orphans the rest (2026-12-07: the
    same pattern left ~700 orphans from the Mac dashboard collector). stderr goes to a file, not a pipe,
    so a helper holding it open cannot stall the wait."""
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=err, cwd=cwd,
                                start_new_session=True)
        try:
            finished = _wait(proc, timeout, done)
        finally:
            _kill_group(proc)
        if not finished and proc.returncode != 0:
            err.seek(0)
            raise subprocess.CalledProcessError(proc.returncode, command, stderr=err.read()[-4000:])


def _wait(proc: subprocess.Popen, timeout: float, done: Callable[[], bool] | None) -> bool:
    """Wait for *proc* to exit or *done* to hold; ``True`` when *done* held. Raises ``TimeoutExpired``."""
    if done is None:
        proc.wait(timeout=timeout)
        return False
    deadline = time.monotonic() + timeout
    while True:
        if done():
            return True
        if proc.poll() is not None:
            done()  # an exited browser writes no more, so a second look settles the size check
            return done()
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        time.sleep(POLL_SECONDS)


class PngWritten:
    """``done`` for ``run_in_own_group``: true once *path* holds a complete PNG (the magic at the start,
    the IEND chunk at the end) whose size has not changed since the previous poll."""

    def __init__(self, path: Path) -> None:
        self.path, self._last_size = path, -1

    def __call__(self) -> bool:
        try:
            size = self.path.stat().st_size
        except OSError:
            return False
        stable, self._last_size = size == self._last_size, size
        if not stable or size < len(PNG_MAGIC) + len(PNG_END):
            return False
        try:
            with self.path.open("rb") as f:
                head = f.read(len(PNG_MAGIC))
                f.seek(-len(PNG_END), os.SEEK_END)
                tail = f.read()
        except OSError:
            return False
        return head == PNG_MAGIC and tail == PNG_END


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


class ChromiumRenderer:
    """One headless Chromium run per poster, on a private copy of the bundle with the job's data beside the
    page. Network is refused (the page is bundled, its policy has ``connect-src 'none'``, and every host
    resolves to nothing)."""

    def __init__(self, executable: str, bundle: Path) -> None:
        self.executable, self.bundle = executable, bundle

    def command(self, page: Path, out: Path, width_class: str) -> list[str]:
        # --use-mock-keychain: on macOS a fresh profile otherwise blocks in a Keychain lookup at start.
        return [self.executable, "--headless=new", "--use-mock-keychain", "--disable-gpu", "--hide-scrollbars", "--mute-audio",
                "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                "--host-resolver-rules=MAP * ~NOTFOUND", f"--window-size={WIDTH_PX[width_class]},{HEIGHT_PX}",
                f"--screenshot={out}", page.as_uri()]

    def __call__(self, job: PosterJob) -> bytes:
        with tempfile.TemporaryDirectory(prefix="hermes-mock-poster-") as scratch:
            root = Path(scratch) / "bundle"
            shutil.copytree(self.bundle, root)
            # JSON is the whole script: data, never markup (ensure_ascii keeps U+2028/9 out).
            (root / POSTER_DATA).write_text(
                "window.HERMES_MOCK_POSTER = " + json.dumps(job.page_data(), ensure_ascii=True) + ";\n",
                encoding="utf-8")
            out = Path(scratch) / "poster.png"
            command = self.command(root / POSTER_PAGE, out, job.width_class)
            # A private profile per run, so a run never waits on another run's profile lock.
            command.insert(1, f"--user-data-dir={Path(scratch) / 'profile'}")
            # Done once the PNG is complete, whether or not the browser ever exits.
            run_in_own_group(command, timeout=RENDER_TIMEOUT_SECONDS, cwd=scratch, done=PngWritten(out))
            data = out.read_bytes()
        if not data.startswith(PNG_MAGIC) or len(data) > MAX_POSTER_BYTES:
            raise ValueError("the renderer did not produce a PNG")
        return data


def _playwright_roots() -> list[Path]:
    """Where a chrome-headless-shell may be installed: pm's browser store (the directory holding its
    ``chromium-<revision>`` entry, which Playwright reads as its browsers path), ``PLAYWRIGHT_BROWSERS_PATH``
    and Playwright's default cache for this OS."""
    roots = []
    try:
        import pm
        installed = pm.installed_package("chromium")
        if installed is not None:
            roots.append(installed.path.parent)
    except Exception as exc:  # health: allow BLE001 -- pm unreadable: look in Playwright's places only
        diagnostics.log("mock_poster", reason=type(exc).__name__)
    if configured := os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        roots.append(Path(configured).expanduser())
    home = Path.home()
    if os.name == "nt":
        roots.append(Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local") / "ms-playwright")
    elif sys.platform == "darwin":
        roots.append(home / "Library" / "Caches" / "ms-playwright")
    else:
        roots.append(Path(os.environ.get("XDG_CACHE_HOME") or home / ".cache") / "ms-playwright")
    return roots


def _revision(entry: Path) -> int:
    tail = entry.name.rpartition("-")[2]
    return int(tail) if tail.isdigit() else -1


def headless_shell_executable(roots: list[Path] | None = None) -> str | None:
    """The newest ``chrome-headless-shell`` (Playwright's ``chromium_headless_shell-<revision>``) under
    *roots*, or ``None``. Read-only: nothing is installed."""
    name = "chrome-headless-shell.exe" if os.name == "nt" else "chrome-headless-shell"
    entries = [entry for root in (_playwright_roots() if roots is None else roots)
               for entry in (root.glob("chromium_headless_shell-*") if root.is_dir() else ())]
    for entry in sorted(entries, key=_revision, reverse=True):
        for binary in sorted(entry.glob(f"*/{name}")):
            if binary.is_file() and os.access(binary, os.X_OK):
                return str(binary)
    return None


def pm_headless_shell() -> str | None:
    """pm's ``chrome-headless-shell`` package when installed, or ``None``. Read-only: nothing is installed."""
    try:
        import pm
        installed = pm.installed_package("chrome-headless-shell")
    except Exception as exc:  # health: allow BLE001 -- pm unreadable: fall back to the other browsers
        diagnostics.log("mock_poster", reason=type(exc).__name__)
        return None
    binary = installed.binary if installed is not None else None
    return str(binary) if binary is not None and binary.is_file() and os.access(binary, os.X_OK) else None


def poster_executable() -> str | None:
    """The browser posters run: ``HERMES_MOCK_POSTER_CHROMIUM`` when set, else pm's chrome-headless-shell, else
    one in Playwright's places (a headless shell is built for one-shot screenshots: on macOS, Chrome for
    Testing 145's full browser never writes one), else Hermes's full Chromium (``browser.executable_path``,
    pm's build, ...)."""
    if configured := os.environ.get(EXECUTABLE_ENV, "").strip():
        return os.path.expanduser(configured)
    if shell := pm_headless_shell() or headless_shell_executable():
        return shell
    from hermes_cli.browser_runtime import chromium_executable
    return chromium_executable()


def default_renderer(bundle: Path | None = None) -> Renderer | None:
    """Headless Chromium over the bundled Studio page, or ``None`` when either is missing."""
    bundle = BUNDLE_DIR if bundle is None else bundle
    if not (bundle / POSTER_PAGE).is_file():
        return None
    executable = poster_executable()
    return ChromiumRenderer(executable, bundle) if executable else None


class PosterWorker:
    """Renders posters one at a time on a background thread; a poster already cached is never rendered
    again. ``renderer`` ``None`` means the worker is down."""

    def __init__(self, renderer: Renderer | None, bundle: Path | None = None) -> None:
        self.renderer, self.bundle = renderer, bundle
        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return self.renderer is not None

    def refs(self, payload: dict, cache: PosterCache) -> dict:
        """``posters`` (the cached ones, as references) and ``poster_status`` for a mock's envelope."""
        jobs = jobs_for(payload, self.bundle)
        ready = [{"poster_id": job.poster_id, "pack": job.pack, "state": job.state, "width_class": job.width_class}
                 for job in jobs if cache.has(job.poster_id)]
        if len(ready) == len(jobs):
            status = "ready"
        elif not self.available:
            status = "unavailable"
        else:
            status = "pending"
        return {"posters": ready, "poster_status": status}

    def render_missing(self, payload: dict, cache: PosterCache) -> list[str]:
        """Render, now and on this thread, every poster of *payload* not cached yet; returns the ids made."""
        made = []
        if self.renderer is None:
            return made
        for job in jobs_for(payload, self.bundle):
            if cache.has(job.poster_id):
                continue
            try:
                cache.put(job.poster_id, self.renderer(job))
                made.append(job.poster_id)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                diagnostics.log("mock_poster", reason=type(exc).__name__)
                break  # the worker is failing: the card keeps its text fallback
        return made

    def submit(self, payload: dict, cache: PosterCache, done: Callable[[list[str]], None]) -> bool:
        """Queue a revision's missing posters; *done* is called with the ids rendered. ``False`` when the
        worker is down or nothing is missing."""
        if self.renderer is None or all(cache.has(job.poster_id) for job in jobs_for(payload, self.bundle)):
            return False
        self._queue.put((payload, cache, done))
        with self._lock:
            if self._thread is None:
                # Started clean: the job carries its own cache directory, bound in the request's profile scope.
                self._thread = threading.Thread(  # health: allow HX012 -- jobs carry their profile's cache dir
                    target=self._run, name="mock-posters", daemon=True)
                self._thread.start()
        return True

    def _run(self) -> None:
        while True:
            try:
                payload, cache, done = self._queue.get(timeout=5)
            except queue.Empty:
                with self._lock:  # a job queued while this thread was leaving starts a new one
                    if self._queue.empty():
                        self._thread = None
                        return
                continue
            made = self.render_missing(payload, cache)
            if made:
                try:
                    done(made)
                except Exception as exc:  # health: allow BLE001 -- a closed session's callback must not stop the shared worker
                    diagnostics.log("mock_poster", reason=type(exc).__name__)

    def join(self, timeout: float = 10.0) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
