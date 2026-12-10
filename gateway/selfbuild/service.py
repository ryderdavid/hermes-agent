"""The self-build facade: every surface (the tag, RPC, REST, startup) goes through this class.

One instance per Hermes home. It owns the store, starts a worker thread per run, and tells
listeners about every change. State lives on disk, so a second process on the same home (the
dashboard next to the gateway) sees the same runs; ``_owner`` on a run says which process is
working it, and a cancel file reaches a run another process owns.

Owner-only by construction: ``promote`` and ``rollback`` are plain methods reached from RPC
handlers. Nothing here is registered as a model tool, and the worker agent is a child process
with no handle on this object.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from gateway.selfbuild import intake, release, router
from gateway.selfbuild.beads import Beads, BeadsError
from gateway.selfbuild.pipeline import SCRATCH, Job, ensure_worktree, repo_lock, work
from gateway.selfbuild.proc import Cancelled, Proc, StepFailed, git, tail
from gateway.selfbuild.publish import PUBLISHERS
from gateway.selfbuild.settings import TARGETS, Settings, load_settings
from gateway.selfbuild.store import ACTIVE, CHANNELS, CLOSED, PROCESS_TOKEN, Store, UnknownRun, public_run
from gateway.selfbuild.tag import parse_tag

logger = logging.getLogger(__name__)

WHAT_QUESTION = {"text": "What should I fix or build?", "options": []}
TARGET_QUESTION = {"text": "Is this about the app or the gateway?",
                   "options": [{"id": "app", "label": "The app"}, {"id": "gateway", "label": "The gateway"}]}
_ABANDONABLE = frozenset({"filing", "needs_input", "working", "checking", "building", "ready", "failed"})
_RETRYABLE = frozenset({"failed", "abandoned"})
_PENDING_POLL_S = 5.0


class SelfBuildError(Exception):
    """A request the service refuses; the text is for the owner."""


class _Cancel:
    """A run's cancel signal: an in-process event, or a ``cancel`` file another process wrote."""

    def __init__(self, flag: Path):
        self._event, self._flag = threading.Event(), flag

    def set(self) -> None:
        self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set() or self._flag.exists()

    def wait(self, timeout: float) -> bool:
        return self._event.wait(timeout) or self._flag.exists()


def _launch_detached(command: str, log_file: Path, exit_file: Path) -> int:
    """Start *command* in its own session, so it survives the restart of this process, and have
    it leave its exit status in *exit_file*."""
    wrapper = (f'{command}; code=$?; printf "%s" "$code" > "{exit_file}.tmp"; '
               f'mv "{exit_file}.tmp" "{exit_file}"')
    with open(log_file, "ab") as out:
        proc = subprocess.Popen(["/bin/bash", "-c", wrapper], stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT, cwd=str(Path.home()),
                                start_new_session=True)  # detached-spawn: ok — the live deploy restarts this process and must outlive it
    return proc.pid


def _thread_spawn(fn: Callable, *args: Any) -> None:
    from agent.memory_provider import spawn_context_thread  # the thread keeps the caller's profile scope
    spawn_context_thread(fn, name="selfbuild-run", args=args).start()


def _is_current(channels: dict, build: Optional[dict]) -> bool:
    if not build:
        return False
    current = channels[build["target"]][build["channel"]]["current"]
    return bool(current) and current.get("id") == build["id"]


def actions_for(run: dict, channels: dict) -> list:
    """What the server accepts for *run* now (protocol §2 ``actions``)."""
    state, build = run["state"], run.get("build")
    actions = []
    if state == "needs_input":
        actions.append("answer")
    if state in _ABANDONABLE:
        actions.append("abandon")
    if state in _RETRYABLE:
        actions.append("retry")
    promote_failed = state == "failed" and (run.get("error") or {}).get("phase") == "promoting"
    if build and build.get("channel") == "dev" and (state == "ready" or promote_failed):
        actions.append("promote")
    if state in ("ready", "promoted") and _is_current(channels, build):
        slot = channels[build["target"]][build["channel"]]
        if slot["previous"] is not None or (build["target"], build["channel"]) == ("app", "stable"):
            actions.append("rollback")
    return actions


class SelfBuildService:
    def __init__(self, root: Path, *, home: Optional[Path] = None,
                 settings: Callable[[], Settings] = load_settings, beads: Optional[Beads] = None,
                 proc: Optional[Proc] = None, llm: Optional[router.Llm] = router.auxiliary_llm,
                 db: Optional[Callable[[], Any]] = None,
                 devgateway: Optional[Callable[[Settings], Any]] = None,
                 spawn: Callable[..., None] = _thread_spawn,
                 launch: Callable[[str, Path, Path], int] = _launch_detached,
                 watch_pending: bool = True):
        self.store = Store(Path(root))
        self.home = home
        self._settings, self._beads, self._proc = settings, beads or Beads(), proc or Proc()
        self._llm, self._db, self._devgateway = llm, db, devgateway
        self._spawn, self._launch, self._watch_pending = spawn, launch, watch_pending
        self._lock = threading.RLock()
        self._active: dict = {}
        self._key_locks: dict = {}
        self._listeners: list = []
        self._notice_listeners: list = []
        self._watching = False

    # ── listeners and views ───────────────────────────────────────────────────────────────────

    def add_listener(self, fn: Callable[[dict], None]) -> None:
        """*fn* gets ``{"run", "channels", "session_id"}`` on every run change in this process."""
        if fn not in self._listeners:
            self._listeners.append(fn)

    def add_notice_listener(self, fn: Callable[[], None]) -> None:
        if fn not in self._notice_listeners:
            self._notice_listeners.append(fn)

    def view(self, run: dict, channels: Optional[dict] = None) -> dict:
        channels = channels or self.store.channels()
        return {**public_run(run), "actions": actions_for(run, channels)}

    def event_for(self, run_id: str) -> dict:
        run, channels = self.store.get_run(run_id), self.store.channels()
        return {"run": self.view(run, channels), "channels": channels,
                "session_id": (run.get("origin") or {}).get("session_id")}

    def _emit(self, run_id: str) -> None:
        if not self._listeners:
            return
        try:
            event = self.event_for(run_id)
        except UnknownRun:
            return
        for fn in list(self._listeners):
            try:
                fn(event)
            except Exception:
                logger.warning("selfbuild: a run listener failed", exc_info=True)

    def _update(self, run_id: str, **changes: Any) -> dict:
        run = self.store.update_run(run_id, **changes)
        self._emit(run_id)
        return run

    def _set_phase(self, run_id: str, state: Optional[str] = None, text: Optional[str] = None,
                   **private: Any) -> dict:
        """A worker thread's progress. An abandoned run takes no more progress: the thread stops."""
        with self.store.locked():
            if self.store.get_run(run_id)["state"] == "abandoned":
                raise Cancelled()
            changes = dict(private)
            if state is not None:
                changes["state"] = state
            if text is not None:
                changes["phase_text"] = text
            run = self.store.update_run(run_id, **changes)
        if state is not None or text is not None:
            self.store.log(run_id, f"-- {run['state']}: {run['phase_text']}")
        self._emit(run_id)
        return run

    # ── queries ───────────────────────────────────────────────────────────────────────────────

    def list(self, limit: int = 50, include_closed: bool = True) -> dict:
        channels = self.store.channels()
        runs = [run for run in self.store.list_runs() if include_closed or run["state"] not in CLOSED]
        limit = max(1, min(int(limit or 50), 200))
        return {"runs": [self.view(run, channels) for run in runs[:limit]], "channels": channels,
                "enabled": bool(self.enabled())}

    def get(self, run_id: str) -> dict:
        return self.view(self.store.get_run(run_id))

    def log(self, run_id: str, tail_lines: int = 200) -> str:
        return self.store.log_tail(run_id, max(1, min(int(tail_lines or 200), 2000)))

    def apk_path(self, build_id: str) -> Optional[Path]:
        return self.store.apk_path(build_id) if self.store.get_build(build_id) else None

    # ── start and intake ──────────────────────────────────────────────────────────────────────

    def _owner(self) -> dict:
        return {"pid": os.getpid(), "token": PROCESS_TOKEN}

    def _open_db(self) -> Any:
        if self._db is None:
            return None
        try:
            return self._db()
        except Exception:
            logger.info("selfbuild: the session store could not be opened", exc_info=True)
            return None

    def _key_lock(self, key: Optional[str]) -> threading.Lock:
        with self._lock:
            return self._key_locks.setdefault(key or f"none:{time.time_ns()}", threading.Lock())

    def enabled(self) -> bool:
        return self._settings().enabled

    def start(self, text: str, *, session_id: Optional[str] = None, target: Optional[str] = None,
              message_key: Optional[str] = None, client: Optional[dict] = None) -> dict:
        """File a run for *text* (a tagged message, or a request typed in Improvements) and start
        it. Blocks for the filing (context, routing, the bead), not for the work. A second call
        with the same *message_key* returns the first call's run."""
        settings = self._settings()
        if not settings.enabled:
            raise SelfBuildError("Self-build is turned off (selfbuild.enabled in config.yaml).")
        if target not in (None, *TARGETS):
            raise SelfBuildError("target must be app or gateway")
        tagged = parse_tag(text)
        body = tagged.body if tagged else str(text or "").strip()
        hint = (tagged.hint if tagged else None) or target
        with self._key_lock(message_key):
            if message_key:
                existing = self.store.find_run(_message_key=message_key)
                if existing is not None:
                    return self.view(existing)
            origin = intake.read_origin(self._open_db(), session_id)
            model = origin.pop("_model", None)
            run = self.store.create_run({
                "request": str(text or "").strip(), "origin": origin, "target": hint, "_body": body,
                "_hint": hint, "_message_key": message_key, "_client": client or None, "_model": model,
                "_owner": self._owner()})
            self._emit(run["id"])
            self._guarded(self._intake, run["id"], settings)
        return self.get(run["id"])

    def _guarded(self, step: Callable, run_id: str, settings: Settings) -> None:
        """Run a filing step in the caller's thread; any failure becomes the run's ``failed``."""
        try:
            step(run_id, settings)
        except StepFailed as failure:
            self._fail(run_id, failure, settings)
        except Exception as exc:
            logger.exception("selfbuild: filing %s failed", run_id)
            self._fail(run_id, StepFailed("filing", f"Internal error: {exc}"), settings)

    def _intake(self, run_id: str, settings: Settings) -> None:
        run = self.store.get_run(run_id)
        body = run.get("_body") or ""
        if not body.strip():
            self._update(run_id, state="needs_input", question=dict(WHAT_QUESTION), _owner=None,
                         phase_text="Waiting for your answer")
            return
        origin = {**run["origin"], "_model": run.get("_model")}
        context = intake.snapshot(self._open_db(), origin, request=body, client=run.get("_client"),
                                  turns=int(settings.context["turns"]),
                                  max_chars=int(settings.context["max_chars"]))
        (self.store.run_dir(run_id) / "context.md").write_text(context, encoding="utf-8")
        chat = context.split("## Recent conversation", 1)[-1]
        decision = router.classify(body, hint=run.get("_hint"), context=chat, llm=self._llm)
        self.store.log(run_id, f"routing: target={decision.target} kind={decision.kind} by={decision.by}")
        self._update(run_id, target=decision.target, kind=decision.kind, title=decision.title)
        if decision.target is None:
            self._update(run_id, state="needs_input", question=dict(TARGET_QUESTION), _owner=None,
                         phase_text="Waiting for your answer")
            return
        self._file_and_go(run_id, settings)

    def _file_and_go(self, run_id: str, settings: Settings) -> None:
        run = self.store.get_run(run_id)
        repo = settings.repo_path(run["target"])
        if not repo.is_dir():
            raise StepFailed("filing", f"Repository not found: {repo}")
        if not run.get("bead_id"):
            self._set_phase(run_id, "filing", "Filing the issue")
            folder = self.store.run_dir(run_id)
            try:
                context = (folder / "context.md").read_text(encoding="utf-8-sig")
            except FileNotFoundError:
                context = ""
            body_file = folder / "bead.md"
            body_file.write_text(intake.bead_body(request=run["request"], run_id=run_id, origin=run["origin"],
                                                  context=context), encoding="utf-8")
            try:
                bead = self._beads.create(repo, title=run["title"], kind=run["kind"], body_file=body_file)
            except BeadsError as exc:
                raise StepFailed("filing", "The issue could not be filed", str(exc)) from exc
            self.store.log(run_id, f"filed {bead} in {repo}")
            self._update(run_id, bead_id=bead)
        self._set_phase(run_id, "working", "Waiting to start", question=None, error=None, _owner=self._owner())
        self._spawn(self._pipeline, run_id, settings)

    def answer(self, run_id: str, option_id: Optional[str] = None, text: Optional[str] = None) -> dict:
        run = self.store.get_run(run_id)
        if run["state"] != "needs_input":
            raise SelfBuildError("This run is not waiting for an answer.")
        settings = self._settings()
        if not (run.get("_body") or "").strip():
            reply = (text or "").strip()
            if not reply:
                raise SelfBuildError("Say what to fix or build.")
            tagged = parse_tag(reply)
            body = tagged.body if tagged and tagged.body else reply
            hint = (tagged.hint if tagged else None) or run.get("_hint")
            self._update(run_id, _body=body, _hint=hint, request=f"{run['request']} {reply}".strip(),
                         state="filing", question=None, phase_text="Capturing context", _owner=self._owner())
            self._guarded(self._intake, run_id, settings)
            return self.get(run_id)
        choice = option_id if option_id in TARGETS else None
        if choice is None:
            word = re.search(r"\b(app|android|compose|gateway|server|agent|dashboard)\b", (text or "").lower())
            choice = {"app": "app", "android": "app", "compose": "app"}.get(word.group(1), "gateway") if word else None
        if choice is None:
            raise SelfBuildError("Answer with app or gateway.")
        self._update(run_id, target=choice, state="filing", question=None, phase_text="Filing the issue",
                     _owner=self._owner())
        self._guarded(self._file_and_go, run_id, settings)
        return self.get(run_id)

    # ── the worker thread ─────────────────────────────────────────────────────────────────────

    def _job(self, run_id: str, settings: Settings) -> Job:
        flag = self.store.run_dir(run_id) / "cancel"

        def devgateway() -> Any:
            if self._devgateway is not None:
                return self._devgateway(settings)
            from gateway.selfbuild.devgateway import DevGateway
            return DevGateway(settings, self.store.root / "dev-gateway")

        return Job(store=self.store, settings=settings, proc=self._proc, beads=self._beads, run_id=run_id,
                   cancel=_Cancel(flag), home=self.home, devgateway=devgateway, launch=self._launch,
                   set_phase=lambda state=None, text=None, **private: self._set_phase(
                       run_id, state, text, **private))

    def _threaded(self, run_id: str, settings: Settings, body: Callable[[Job], None]) -> None:
        """Shared shell of every worker thread: owner mark, cancel handle, failure mapping."""
        job = self._job(run_id, settings)
        with self._lock:
            self._active[run_id] = job.cancel
        try:
            body(job)
        except Cancelled:
            self.store.log(run_id, "stopped")
            self._cleanup_worktree(self.store.get_run(run_id), settings)
        except StepFailed as failure:
            self._fail(run_id, failure, settings)
        except Exception as exc:
            logger.exception("selfbuild: run %s crashed", run_id)
            self._fail(run_id, StepFailed("working", f"Internal error: {type(exc).__name__}: {exc}"), settings)
        finally:
            with self._lock:
                self._active.pop(run_id, None)
            try:
                self.store.update_run(run_id, _owner=None)
            except UnknownRun:
                pass

    def _pipeline(self, run_id: str, settings: Settings) -> None:
        def body(job: Job) -> None:
            run = job.run()
            target = run["target"]
            repo = settings.repo_path(target)
            self.store.update_run(run_id, _owner=self._owner())
            with repo_lock(repo, job.cancel, lambda: job.set_phase(
                    text="Waiting for another run on this repository")):
                worktree, sha, notes = work(job)
                build = PUBLISHERS[target](job, worktree, sha, notes)
            self._set_phase(run_id, "ready", "Dev build ready", build=build, error=None, _commit=sha, _notes=notes)
            self._beads.note(repo, run["bead_id"],
                             f"Dev build {build['version']} published as {build['tag']} (self-build run {run_id}).")
            self._notice(run_id, "ready")
        self._threaded(run_id, settings, body)

    def _dev_carrier(self, target: str, without: dict) -> Optional[str]:
        """The run whose dev build must be made again once *without* (a fix that was ready) is
        dropped: the owner of the current dev build when that build carries the dropped fix, or
        the newest fix still waiting when the dropped fix's own build is the current one."""
        current = (self.store.channels().get(target) or {}).get("dev", {}).get("current") or {}
        waiting = [r for r in self.store.list_runs()
                   if r.get("target") == target and r.get("state") == "ready" and r["id"] != without["id"]
                   and r.get("_commit")]
        if not waiting:
            return None
        if current.get("id") == (without.get("build") or {}).get("id"):
            return max(waiting, key=lambda r: (r.get("build") or {}).get("created_at") or 0)["id"]
        carried = {ref.get("bead_id") for ref in current.get("includes") or []}
        if without.get("bead_id") in carried:
            owner = [r for r in waiting if (r.get("build") or {}).get("id") == current.get("id")]
            return owner[0]["id"] if owner else None
        return None

    def _rebuild_dev(self, run_id: str, settings: Settings) -> None:
        """Make a ready run's dev build again from what waits on dev now. A failure keeps the
        build it had: the run is still ready, and the log says why."""
        def body(job: Job) -> None:
            run = job.run()
            target = run["target"]
            with repo_lock(settings.repo_path(target), job.cancel, lambda: None):
                run = job.run()
                if run["state"] != "ready" or not run.get("_commit"):
                    return
                previous = run["build"]
                job.log("rebuilding the dev build: a fix it carried was dropped")
                try:
                    worktree = ensure_worktree(job)
                    build = PUBLISHERS[target](job, worktree, run["_commit"],
                                               run.get("_notes") or previous["notes"])
                except StepFailed as failure:
                    job.log(f"the rebuild failed ({failure.summary}); the previous dev build stays\n{failure.log_tail}")
                    self._set_phase(run_id, "ready", "Dev build ready", build=previous, error=None)
                    return
            self._set_phase(run_id, "ready", "Dev build ready", build=build, error=None)
            self._notice(run_id, "ready")
        self._threaded(run_id, settings, body)

    def _fail(self, run_id: str, failure: StepFailed, settings: Settings) -> None:
        try:
            run = self.store.get_run(run_id)
        except UnknownRun:
            return
        if run["state"] == "abandoned":
            return
        phase = failure.phase
        if phase == "working" and run["state"] in ACTIVE:
            phase = run["state"]  # a git step fails in whatever phase called it
        error = {"phase": phase, "summary": failure.summary, "log_tail": tail(failure.log_tail, 60, 4000)}
        self.store.log(run_id, f"FAILED in {phase}: {failure.summary}\n{failure.log_tail}")
        self._update(run_id, state="failed", error=error, phase_text=failure.summary, question=None, _owner=None)
        if run.get("bead_id") and run.get("target") in TARGETS:
            self._beads.note(settings.repo_path(run["target"]), run["bead_id"],
                             f"Self-build run {run_id} failed in {phase}: {failure.summary}")
        self._notice(run_id, "failed")

    def _cleanup_worktree(self, run: dict, settings: Settings) -> None:
        """Remove the run's worktree when everything in it is committed. The branch stays."""
        path = Path(run.get("_worktree") or "")
        if not run.get("_worktree") or not (path / ".git").exists() or run.get("target") not in TARGETS:
            return
        try:
            dirty = git(path, "status", "--porcelain", "--", ".", f":(exclude){SCRATCH}")
            if dirty:
                self.store.log(run["id"], f"worktree kept (uncommitted changes): {path}")
                return
            shutil.rmtree(path / SCRATCH, ignore_errors=True)
            git(settings.repo_path(run["target"]), "worktree", "remove", "--force", str(path))
            self.store.log(run["id"], f"worktree removed: {path} (branch {run.get('_branch')} kept)")
        except StepFailed:
            logger.info("selfbuild: worktree cleanup for %s failed", run["id"], exc_info=True)

    # ── owner actions ─────────────────────────────────────────────────────────────────────────

    def abandon(self, run_id: str) -> dict:
        run = self.store.get_run(run_id)
        if run["state"] not in _ABANDONABLE:
            raise SelfBuildError("This run cannot be abandoned now.")
        settings = self._settings()
        self._update(run_id, state="abandoned", phase_text="Stopped by the owner", question=None)
        with self._lock:
            cancel = self._active.get(run_id)
        if cancel is not None:
            cancel.set()  # its thread kills the process group and cleans up
        else:
            (self.store.run_dir(run_id) / "cancel").write_text("abandoned", encoding="utf-8")  # a run another process owns
            if run["state"] not in ACTIVE:
                self._cleanup_worktree(run, settings)
        if run.get("bead_id") and run.get("target") in TARGETS:
            self._beads.note(settings.repo_path(run["target"]), run["bead_id"],
                             f"Self-build run {run_id} was abandoned by the owner.")
        if run["state"] == "ready" and run.get("target") in TARGETS:
            # Dev must not keep carrying a fix the owner dropped.
            carrier = self._dev_carrier(run["target"], run)
            if carrier is not None:
                self._spawn(self._rebuild_dev, carrier, settings)
        return self.get(run_id)

    def retry(self, run_id: str) -> dict:
        run = self.store.get_run(run_id)
        if run["state"] not in _RETRYABLE:
            raise SelfBuildError("Only a failed or abandoned run can be retried.")
        settings = self._settings()
        if not settings.enabled:
            raise SelfBuildError("Self-build is turned off (selfbuild.enabled in config.yaml).")
        (self.store.run_dir(run_id) / "cancel").unlink(missing_ok=True)
        self._update(run_id, attempt=int(run.get("attempt") or 1) + 1, error=None, state="filing",
                     phase_text="Starting again", _owner=self._owner())
        step = self._file_and_go if run.get("target") in TARGETS else self._intake
        self._guarded(step, run_id, settings)
        return self.get(run_id)

    def promote(self, run_id: str) -> dict:
        run = self.store.get_run(run_id)
        if "promote" not in actions_for(run, self.store.channels()):
            raise SelfBuildError("Only a run with a ready dev build can be promoted.")
        settings = self._settings()
        self._update(run_id, state="promoting", phase_text="Promoting to main", error=None, _owner=self._owner())
        self._spawn(self._promote, run_id, settings)
        return self.get(run_id)

    def _promote(self, run_id: str, settings: Settings) -> None:
        def body(job: Job) -> None:
            run = job.run()
            self.store.update_run(run_id, _owner=self._owner())
            with repo_lock(settings.repo_path(run["target"]), job.cancel, lambda: job.set_phase(
                    text="Waiting for another run on this repository")):
                if run["target"] == "gateway":
                    release.promote_gateway(job)
                    self._watch()
                    return
                result = release.promote_app(job)
            self._set_phase(run_id, "promoted", "On the main channel", error=None, _dev_build=run["build"],
                            **result)
            self._cleanup_worktree(self.store.get_run(run_id), settings)
            self._notice(run_id, "promoted")
        self._threaded(run_id, settings, body)

    def rollback(self, target: str, channel: str) -> dict:
        if target not in TARGETS or channel not in CHANNELS:
            raise SelfBuildError("target must be app or gateway, channel dev or stable")
        slot = self.store.channels()[target][channel]
        current, previous = slot["current"], slot["previous"]
        if current is None:
            raise SelfBuildError(f"The {target} {channel} channel has no build to roll back.")
        run = next((r for r in self.store.list_runs() if (r.get("build") or {}).get("id") == current["id"]), None)
        settings = self._settings()
        if channel == "dev":
            return self._rollback_dev(target, run, previous, settings)
        if run is None:
            raise SelfBuildError("The current build was not made by self-build, so there is nothing to take back.")
        if target == "gateway":
            if previous is None:
                raise SelfBuildError("The live gateway has no previous build recorded.")
            release.start_gateway_rollback(self._job(run["id"], settings), previous, current)
            self._update(run["id"], phase_text="Rolling the live gateway back")
            self._watch()
        else:
            self._update(run["id"], phase_text="Rolling back: building a release without this change")
            self._spawn(self._rollback_app, run["id"], settings)
        return {"channels": self.store.channels(), "run": self.get(run["id"])}

    def _rollback_dev(self, target: str, run: Optional[dict], previous: Optional[dict], settings: Settings) -> dict:
        if previous is None:
            raise SelfBuildError(f"The {target} dev channel has no previous build to return to.")
        if target == "gateway":
            from gateway.selfbuild.devgateway import DeployFailed
            job = self._job(run["id"], settings) if run else None
            try:
                (job.devgateway() if job else self._job_devgateway(settings)).rollback(
                    log=job.log if job else logger.info)
            except DeployFailed as failure:
                raise SelfBuildError(f"{failure} {failure.detail}".strip()) from failure
        channels = self.store.swap_channel(target, "dev")
        result: dict = {"channels": channels}
        if run is not None:
            self._update(run["id"], state="rolled_back", phase_text="Rolled back by the owner")
            result["run"] = self.get(run["id"])
        back = next((r for r in self.store.list_runs() if (r.get("build") or {}).get("id") == previous["id"]), None)
        if back is not None:
            if back["state"] == "rolled_back":
                self._update(back["id"], state="ready", phase_text="Dev build ready")
            else:
                self._emit(back["id"])
        return result

    def _job_devgateway(self, settings: Settings) -> Any:
        if self._devgateway is not None:
            return self._devgateway(settings)
        from gateway.selfbuild.devgateway import DevGateway
        return DevGateway(settings, self.store.root / "dev-gateway")

    def _rollback_app(self, run_id: str, settings: Settings) -> None:
        job = self._job(run_id, settings)
        try:
            with repo_lock(settings.repo_path("app"), job.cancel, lambda: None):
                release.rollback_stable_app(job)
            self._update(run_id, state="rolled_back", phase_text="Rolled back by the owner", error=None)
        except (StepFailed, Cancelled) as failure:
            summary = getattr(failure, "summary", "stopped")
            self.store.log(run_id, f"rollback failed: {summary}\n{getattr(failure, 'log_tail', '')}")
            self._update(run_id, phase_text=f"Rollback failed: {summary}", error={
                "phase": "promoting", "summary": f"Rollback failed: {summary}",
                "log_tail": tail(getattr(failure, "log_tail", ""), 60, 4000)})
        except Exception:
            logger.exception("selfbuild: rollback of %s crashed", run_id)
            self._update(run_id, phase_text="Rollback failed: internal error")

    # ── detached live deploys ─────────────────────────────────────────────────────────────────

    def finish_pending(self) -> int:
        """Finish every run whose detached live deploy has ended. Returns how many are still
        running. Safe from any process: a document is claimed before it is acted on."""
        waiting = 0
        for key, doc in self.store.docs("pending"):
            code = release.pending_result(doc)
            if code is None:
                waiting += 1
                continue
            if self.store.take_doc("pending", key) is None:
                continue
            try:
                self._finish(doc, code)
            except Exception:
                logger.exception("selfbuild: finishing the live deploy of %s failed", doc.get("run_id"))
        return waiting

    def _finish(self, doc: dict, code: int) -> None:
        run_id, settings = doc["run_id"], self._settings()
        job = self._job(run_id, settings)
        self.store.log(run_id, f"live deploy ({doc['kind']}) ended with exit {code}")
        if doc["kind"] == "promote":
            changes = release.finish_promote(job, doc, code)
            if changes["state"] == "promoted":
                changes["_dev_build"] = job.run().get("build")
            self._update(run_id, _owner=None, **changes)
            self._notice(run_id, changes["state"])
            if changes["state"] == "promoted":
                self._cleanup_worktree(self.store.get_run(run_id), settings)
            return
        if code != 0:
            summary = f"Rollback failed: the live deploy command ended with exit {code}"
            self._update(run_id, phase_text=summary, error={"phase": "promoting", "summary": summary,
                                                            "log_tail": release._deploy_log_tail(doc)})
            return
        self.store.swap_channel("gateway", "stable")
        if doc.get("merge"):
            release.revert_on_branch(job, doc["merge"])
        self._update(run_id, state="rolled_back", phase_text="Rolled back by the owner", error=None)

    def _watch(self) -> None:
        """Poll pending live deploys from a daemon thread until none is left."""
        with self._lock:
            if self._watching or not self._watch_pending:
                return
            self._watching = True

        def loop() -> None:
            try:
                while self.finish_pending():
                    time.sleep(_PENDING_POLL_S)
            finally:
                with self._lock:
                    self._watching = False

        from agent.memory_provider import spawn_context_thread
        spawn_context_thread(loop, name="selfbuild-pending").start()

    # ── startup ───────────────────────────────────────────────────────────────────────────────

    def _owner_alive(self, owner: Any) -> bool:
        if not isinstance(owner, dict) or not owner.get("pid"):
            return False
        if owner["pid"] == os.getpid():
            return owner.get("token") == PROCESS_TOKEN
        import psutil
        try:
            return psutil.pid_exists(int(owner["pid"]))
        except (ValueError, TypeError):
            return False

    def recover(self) -> list:
        """Startup: a run a dead process left mid-work becomes ``failed`` (phase ``interrupted``,
        retryable); a finished live deploy completes its run. Nothing is resumed."""
        pending = {doc.get("run_id") for _, doc in self.store.docs("pending")}
        interrupted = []
        for run in self.store.list_runs():
            if run["state"] not in ACTIVE or run["id"] in pending or self._owner_alive(run.get("_owner")):
                continue
            summary = "Hermes restarted while this was running"
            self.store.log(run["id"], f"interrupted in {run['state']}")
            self._update(run["id"], state="failed", phase_text=summary, _owner=None, question=None, error={
                "phase": "interrupted", "summary": summary, "log_tail": self.store.log_tail(run["id"], 30)})
            interrupted.append(run["id"])
        if self.finish_pending():
            self._watch()
        return interrupted

    # ── chat notices ──────────────────────────────────────────────────────────────────────────

    def _notice(self, run_id: str, kind: str) -> None:
        run = self.store.get_run(run_id)
        session_id = (run.get("origin") or {}).get("session_id")
        if not session_id:
            return
        name = f"{run['title']} ({run['bead_id']})" if run.get("bead_id") else run["title"] or "your request"
        text = {
            "ready": f"Dev build ready: {name}. Review it in Improvements.",
            "failed": f"Self-build failed: {name}: {(run.get('error') or {}).get('summary') or 'unknown error'}. "
                      "You can retry it in Improvements.",
            "promoted": f"Promoted to main: {name}.",
        }[kind]
        key = f"{run_id}-{kind}-{run.get('attempt') or 1}"
        self.store.put_doc("notices", key, {"run_id": run_id, "kind": kind, "text": text,
                                            "session_id": session_id, "created_at": time.time()})
        for fn in list(self._notice_listeners):
            try:
                fn()
            except Exception:
                logger.warning("selfbuild: a notice listener failed", exc_info=True)


def ack_text(run: dict) -> str:
    """The one short assistant row that answers a tagged message (protocol §1)."""
    state = run["state"]
    if state == "needs_input":
        question = (run.get("question") or {}).get("text") or "I need one more detail."
        return f"{question} Answer in Improvements, or reply here starting with @Hermes."
    if state == "failed":
        return f"I could not file this: {(run.get('error') or {}).get('summary') or 'unknown error'}."
    if run.get("bead_id"):
        return f"Filed {run['bead_id']} ({run['target']}). I'll tell you when a dev build is ready."
    return "Got it. I'm filing this now and will tell you when a dev build is ready."


_services: dict = {}
_services_lock = threading.Lock()


def _default_db() -> Any:
    from hermes_state import SessionDB
    return SessionDB()


def get_service(home: Optional[Path] = None) -> SelfBuildService:
    """The service of *home* (default: the Hermes home in scope now), one per home per process."""
    if home is None:
        from hermes_constants import get_hermes_home
        home = get_hermes_home()
    home = Path(home).resolve()
    with _services_lock:
        service = _services.get(home)
        if service is None:
            service = _services[home] = SelfBuildService(home / "selfbuild", home=home, db=_default_db)
            # The owner's devices hear about a run that needs them (gateway/push; off unless set up).
            from gateway.push.service import get_push
            service.add_listener(get_push(home).run_changed)
        return service
