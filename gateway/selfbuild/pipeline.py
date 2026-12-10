"""A run's work in its repository: worktree, the worker agent, the checks, the commit.

The runner owns git. The worker only edits files in its worktree: it is told not to commit,
push, tag, merge or deploy, and whatever it leaves is committed here on ``selfbuild/<bead>``.
Nothing in this module writes the repository's release branch or any channel.
"""

from __future__ import annotations

import contextlib
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from gateway.selfbuild.beads import Beads
from gateway.selfbuild.proc import Cancelled, Proc, StepFailed, git, git_ok, tail
from gateway.selfbuild.settings import Settings, fill
from gateway.selfbuild.store import Store

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

SCRATCH = ".selfbuild"
NOTES_MAX = 600
_MAX_CHANGED_TESTS = 40


@dataclass
class Job:
    """What one run's worker thread carries. ``settings`` is the snapshot taken at start."""

    store: Store
    settings: Settings
    proc: Proc
    beads: Beads
    run_id: str
    cancel: threading.Event
    home: Optional[Path]
    set_phase: Callable[..., dict]
    devgateway: Callable[[], Any]
    #: Start a command detached from this process: ``(command, log file, exit file) -> pid``.
    launch: Callable[[str, Path, Path], int]

    def run(self) -> dict:
        return self.store.get_run(self.run_id)

    def log(self, text: str) -> None:
        self.store.log(self.run_id, text)

    def env(self, target: str) -> dict:
        env = dict(os.environ)
        if self.home is not None:
            env["HERMES_HOME"] = str(self.home)
        # A fresh worktree has none of the repository's untracked local files (local.properties),
        # so what a build needs from the machine comes from here. A leading ~ is the home folder.
        env.update({str(k): os.path.expanduser(str(v))
                    for k, v in (self.settings.repo(target).get("env") or {}).items()})
        return env

    def check_cancel(self) -> None:
        if self.cancel.is_set():
            raise Cancelled()


@contextlib.contextmanager
def repo_lock(repo: Path, cancel: threading.Event, waiting: Callable[[], None]) -> Iterator[None]:
    """One run at a time per repository, across every gateway on this machine: an advisory lock
    on a file in the repository's git directory. Runs for one repository queue here."""
    common = Path(git(repo, "rev-parse", "--git-common-dir"))
    path = (common if common.is_absolute() else repo / common) / "selfbuild.lock"
    handle = open(path, "a+", encoding="utf-8")
    try:
        if fcntl is not None:
            told = False
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if not told:
                        waiting()
                        told = True
                    if cancel.wait(0.5):
                        raise Cancelled() from None
        yield
    finally:
        if fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def worktree_name(bead: str) -> str:
    return "sb-" + re.sub(r"[^A-Za-z0-9._-]", "-", bead)


def branch_name(bead: str) -> str:
    return "selfbuild/" + re.sub(r"[^A-Za-z0-9._-]", "-", bead)


def ensure_worktree(job: Job) -> Path:
    """``<repo>/.worktrees/sb-<bead>`` on ``selfbuild/<bead>``, cut from the local tip of the
    release branch. A retry reuses the tree and branch a previous attempt left."""
    from hermes_cli.worktree_paths import ensure_worktrees_excluded, worktree_path
    run = job.run()
    target, bead = run["target"], run["bead_id"]
    repo = job.settings.repo_path(target)
    release = job.settings.repo(target)["branch"]
    path, branch = worktree_path(repo, worktree_name(bead)), branch_name(bead)
    ensure_worktrees_excluded(repo)
    if not (path / ".git").exists():
        git(repo, "worktree", "prune")
        if git_ok(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
            git(repo, "worktree", "add", str(path), branch)
        else:
            git(repo, "worktree", "add", "-b", branch, str(path), release)
    base = git(path, "merge-base", "HEAD", release)
    job.set_phase(_worktree=str(path), _branch=branch, _base=base)
    job.log(f"worktree {path} on {branch} (base {base[:12]})")
    return path


# ── the worker agent ──────────────────────────────────────────────────────────────────────────

_PROMPT = """You are working one self-build request for Hermes in this git worktree:
{worktree}

The request, as the owner typed it:

{request}

Title: {title}
Issue: {bead} ({kind}, repository: {target})
Context captured from the chat where it was asked: {context_file}
Read that file first. It holds the recent conversation and where the request came from.

Rules:
- This repository's AGENTS.md and CLAUDE.md apply. Read the ones for the area you touch.
- Make the smallest complete fix. Add or adjust tests for it.
- Run the repository's checks before you finish and fix what they find:
{checks}
- Work only inside this worktree. Do NOT commit, push, tag, merge, deploy, restart services,
  or touch any other checkout. The runner commits your changes and builds them.
- Do not edit files under {scratch}/ except the two named below.

Finish by writing exactly one of these files:
- {worktree}/{scratch}/summary.md: what changed, for the owner. Plain words, at most 5 short
  bullets starting with "- ". Say what the user will notice, not which files you edited.
- {worktree}/{scratch}/blocked.md: only if this cannot be done. Say why in a few lines.
"""

_RETRY_NOTE = """
A previous attempt may have left changes in this worktree. Review them (git status, git diff)
and keep, fix or replace them.
"""

_REPAIR = """
The runner ran the checks on your changes and they FAILED. Fix the cause, re-run the checks,
then rewrite {scratch}/summary.md. The failing output (tail):

{output}
"""


def _worker_command(job: Job, prompt_file: Path, worktree: Path) -> list:
    worker = job.settings.worker
    values = {"prompt_file": prompt_file, "worktree": worktree, "model": worker.get("model") or ""}
    command = [fill(part, values) for part in worker["command"]]
    templated = any("{model}" in str(part) for part in worker["command"])
    if worker.get("model") and not templated:
        command += ["-m", str(worker["model"])]
    if worker.get("provider"):
        command += ["--provider", str(worker["provider"])]
    return command


def run_worker(job: Job, worktree: Path, *, round_no: int, repair_output: Optional[str] = None) -> None:
    run = job.run()
    scratch = worktree / SCRATCH
    scratch.mkdir(exist_ok=True)
    for name in ("summary.md", "blocked.md"):
        with contextlib.suppress(FileNotFoundError):
            (scratch / name).unlink()
    checks = "\n".join(f"    {c}" for c in job.settings.repo(run["target"]).get("checks") or []) or "    (none configured)"
    prompt = fill(_PROMPT, {
        "worktree": worktree, "request": run["request"], "title": run["title"], "bead": run["bead_id"],
        "kind": run["kind"], "target": run["target"], "scratch": SCRATCH, "checks": checks,
        "context_file": job.store.run_dir(job.run_id) / "context.md"})
    if run["attempt"] > 1 or round_no > 0:
        prompt += _RETRY_NOTE
    if repair_output is not None:
        prompt += fill(_REPAIR, {"scratch": SCRATCH, "output": repair_output})
    prompt_file = job.store.run_dir(job.run_id) / f"prompt-{run['attempt']}-{round_no}.md"
    prompt_file.write_text(prompt, encoding="utf-8")
    command = _worker_command(job, prompt_file, worktree)
    job.log("worker: " + " ".join(command))
    result = job.proc.run(command, cwd=worktree, env=job.env(run["target"]), log=job.log, cancel=job.cancel,
                          timeout=float(job.settings.worker.get("budget_seconds") or 3900))
    blocked = scratch / "blocked.md"
    if blocked.is_file():
        reason = blocked.read_text(encoding="utf-8-sig", errors="replace").strip()
        first = next((line.strip("#-*\t ") for line in reason.splitlines() if line.strip()), "no reason given")
        raise StepFailed("working", f"The agent could not do this: {first[:200]}", reason[-4000:])
    if result.timed_out:
        raise StepFailed("working", "The agent ran out of time", tail(result.output))
    if not result.ok and not (scratch / "summary.md").is_file():
        raise StepFailed("working", f"The agent stopped with an error (exit {result.returncode})",
                         tail(result.output))


# ── checks ────────────────────────────────────────────────────────────────────────────────────

def changed_files(worktree: Path, base: str) -> list:
    names = set(git(worktree, "diff", "--name-only", base, "--").splitlines())
    names |= set(git(worktree, "ls-files", "--others", "--exclude-standard").splitlines())
    return sorted(n for n in names if n and not n.startswith(SCRATCH + "/"))


def changed_tests(worktree: Path, files: list) -> list:
    """Test files a change touches: the changed tests themselves, plus ``test_<module>*.py``
    for each changed module. A fast, focused selection; the full suite is the release's job."""
    found: list = []
    for name in files:
        path = Path(name)
        if path.suffix != ".py":
            continue
        if path.name.startswith("test_") and (worktree / path).is_file():
            found.append(name)
        elif (worktree / "tests").is_dir():
            found += sorted(str(p.relative_to(worktree))
                            for p in (worktree / "tests").rglob(f"test_{path.stem}*.py"))
    unique = list(dict.fromkeys(found))
    return unique[:_MAX_CHANGED_TESTS]


def run_checks(job: Job, worktree: Path, *, phase: str = "checking") -> None:
    """Run the repository's configured checks; the first failure raises ``StepFailed``."""
    run = job.run()
    repo_cfg = job.settings.repo(run["target"])
    base = run.get("_base") or "HEAD"
    files = changed_files(worktree, base)
    # Staged, so a check that judges the index (``scripts/check --staged``) sees new files too.
    git(worktree, "add", "-A", "--", ".", f":(exclude){SCRATCH}")
    values = {"changed_tests": " ".join(changed_tests(worktree, files)), "worktree": worktree, "base": base}
    for raw in repo_cfg.get("checks") or []:
        job.check_cancel()
        command = fill(raw, values) if isinstance(raw, str) else [fill(part, values) for part in raw]
        shown = command if isinstance(command, str) else " ".join(command)
        job.set_phase(text=f"Running checks: {shown[:80]}")
        job.log(f"check: {shown}")
        result = job.proc.run(command, cwd=worktree, env=job.env(run["target"]), log=job.log,
                              cancel=job.cancel, timeout=float(repo_cfg.get("check_timeout") or 3600))
        if not result.ok:
            why = "timed out" if result.timed_out else f"exit {result.returncode}"
            raise StepFailed(phase, f"A check failed ({why}): {shown[:120]}", tail(result.output, 150, 8000))


# ── commit ────────────────────────────────────────────────────────────────────────────────────

def read_notes(worktree: Path, fallback: str) -> str:
    """``build.notes``: the worker's summary bullets, sanitized: at most 5 bullets, 600 characters."""
    try:
        raw = (worktree / SCRATCH / "summary.md").read_text(encoding="utf-8-sig", errors="replace")
    except FileNotFoundError:
        raw = ""
    lines = [re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", line).strip() for line in raw.splitlines()]
    lines = [line for line in lines if line and not line.startswith("#")]
    bullets = [line for line in lines if line[:1] in "-*•"] or lines
    cleaned = ["- " + re.sub(r"\s+", " ", bullet.lstrip("-*• \t"))[:200] for bullet in bullets[:5]]
    notes = "\n".join(c for c in cleaned if len(c) > 2) or f"- {fallback}"
    while len(notes) > NOTES_MAX and "\n" in notes:
        notes = notes.rsplit("\n", 1)[0]
    return notes[:NOTES_MAX]


def commit(job: Job, worktree: Path) -> tuple:
    """Commit everything the worker left (never ``.selfbuild/``). Returns ``(sha, notes)``.
    No change at all against the base is a failure: there is nothing to build."""
    run = job.run()
    notes = read_notes(worktree, run["title"])
    git(worktree, "add", "-A", "--", ".", f":(exclude){SCRATCH}")
    staged = not git_ok(worktree, "diff", "--cached", "--quiet")
    head = git(worktree, "rev-parse", "HEAD")
    if not staged and head == run.get("_base"):
        raise StepFailed("working", "The agent made no change", "")
    if staged:
        kind = "fix" if run["kind"] == "bug" else "feat"
        subject = f"{kind}: {run['title']} ({run['bead_id']})"
        body = f"{notes}\n\nSelf-build run {run['id']}"
        git(worktree, "commit", "-q", "-m", subject, "-m", body)
        head = git(worktree, "rev-parse", "HEAD")
    job.log(f"committed {head[:12]}")
    return head, notes


def work(job: Job) -> tuple:
    """working -> checking (with repair rounds) -> commit. Returns ``(worktree, sha, notes)``."""
    run = job.run()
    repo = job.settings.repo_path(run["target"])
    job.beads.claim(repo, run["bead_id"])
    worktree = ensure_worktree(job)
    repair: Optional[str] = None
    rounds = job.settings.max_repair_rounds
    for round_no in range(rounds + 1):
        job.check_cancel()
        job.set_phase("working", "The agent is fixing the checks" if repair else "The agent is working")
        run_worker(job, worktree, round_no=round_no, repair_output=repair)
        job.set_phase("checking", "Running checks")
        try:
            run_checks(job, worktree)
            break
        except StepFailed as failure:
            if round_no >= rounds:
                raise
            job.log(f"checks failed; repair round {round_no + 1} of {rounds}")
            repair = failure.log_tail or failure.summary
    sha, notes = commit(job, worktree)
    return worktree, sha, notes
