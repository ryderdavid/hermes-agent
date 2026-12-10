"""Owner actions on the MAIN channel: promote a dev build, and roll a channel back.

Only ``SelfBuildService.promote`` / ``.rollback`` call into this module, and only an owner RPC
calls those. It is the one place that moves a repository's release branch or writes a stable
channel. Work happens on a detached worktree; the release branch is fast-forwarded at the end,
and only if nobody moved it meanwhile.

The live gateway cannot wait for its own restart: its deploy command is started detached, a
*pending* document records what the run waits for, and whichever process is alive afterwards
reads the command's exit status and finishes the run (``finish_pending``).
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import time
from pathlib import Path
from typing import Optional

from gateway.selfbuild.pipeline import Job, run_checks
from gateway.selfbuild.proc import StepFailed, git, git_ok, tail
from gateway.selfbuild.publish import inspect_apk, newest_apk, tag_build
from gateway.selfbuild.settings import fill

PHASE = "promoting"
_VERSION_CODE = re.compile(r"(versionCode\s*=\s*)(\d+)")
_VERSION_NAME = re.compile(r'(")(\d+\.\d+\.\d+-compose\.)(\d+)(")')
_MAX_REMERGES = 3


def _fail(summary: str, detail: str = "") -> StepFailed:
    return StepFailed(PHASE, summary, detail)


def _git(repo: Path, *args: str, what: str) -> str:
    try:
        return git(repo, *args)
    except StepFailed as failure:
        raise _fail(what, failure.log_tail) from failure


@contextlib.contextmanager
def release_worktree(job: Job, target: str, name: str):
    """A detached worktree at the release branch's local tip; removed afterwards. Yields
    ``(path, tip)``. Detached on purpose: no helper branch is created or deleted."""
    from hermes_cli.worktree_paths import ensure_worktrees_excluded, worktree_path
    repo = job.settings.repo_path(target)
    branch = job.settings.repo(target)["branch"]
    path = worktree_path(repo, name)
    ensure_worktrees_excluded(repo)
    if path.exists():
        git(repo, "worktree", "remove", "--force", str(path), check=False)
    git(repo, "worktree", "prune", check=False)
    tip = _git(repo, "rev-parse", branch, what=f"The release branch {branch} was not found")
    _git(repo, "worktree", "add", "--detach", str(path), tip, what="Could not create the release worktree")
    try:
        yield path, tip
    finally:
        git(repo, "worktree", "remove", "--force", str(path), check=False)


def _branch_holder(repo: Path, branch: str) -> Optional[Path]:
    """The checkout that has *branch* checked out, if any."""
    current: Optional[Path] = None
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            current = Path(line[len("worktree "):])
        elif line == f"branch refs/heads/{branch}":
            return current
    return None


def advance_branch(job: Job, repo: Path, branch: str, old_tip: str, new: str) -> bool:
    """Fast-forward *branch* from *old_tip* to *new*. False (nothing moved) when the branch is
    no longer at *old_tip*. A checkout that has the branch checked out is moved with it."""
    if git(repo, "rev-parse", branch) != old_tip:
        return False
    holder = _branch_holder(repo, branch)
    if holder is None:
        _git(repo, "update-ref", f"refs/heads/{branch}", new, old_tip, what=f"Could not move {branch}")
    else:
        _git(holder, "merge", "--ff-only", new,
             what=f"The {branch} checkout at {holder} has local changes in the way")
    job.log(f"{branch}: {old_tip[:12]} -> {new[:12]}")
    return True


def bump_app_version(version_file: Path) -> str:
    """Next ``versionCode`` and ``…-compose.N`` in the Gradle file; returns the new version name."""
    text = version_file.read_text(encoding="utf-8-sig")
    code, name = _VERSION_CODE.search(text), _VERSION_NAME.search(text)
    if code is None or name is None:
        raise _fail(f"versionCode / versionName were not found in {version_file.name}")
    version = f"{name.group(2)}{int(name.group(3)) + 1}"
    text = _VERSION_NAME.sub(lambda m: f'{m.group(1)}{version}{m.group(4)}', text, count=1)
    text = _VERSION_CODE.sub(lambda m: f"{m.group(1)}{int(m.group(2)) + 1}", text, count=1)
    version_file.write_text(text, encoding="utf-8")
    return version


def _spec_ref(worktree: Path, base: str, run_id: str) -> str:
    """``spec:`` text for the bead's close reason: the OpenSpec change the work touched, if any."""
    names = git(worktree, "diff", "--name-only", base, "HEAD", "--", "openspec/changes", check=False)
    for name in names.splitlines():
        parts = name.split("/")
        if len(parts) > 2 and parts[2] != "archive":
            return f"spec: {parts[2]}"
    return f"spec: none - self-build run {run_id}"


def _release_app(job: Job, worktree: Path, tip: str, *, notes: str) -> dict:
    """Bump, check, build the release APK, verify it, move ``main``, tag, file the APK.
    Returns the stable build. Nothing outside the worktree changes before ``advance_branch``."""
    cfg, env, repo = job.settings.repo("app"), job.env("app"), job.settings.repo_path("app")
    branch = cfg["branch"]
    version = bump_app_version(worktree / cfg["version_file"])
    tag = f"v{version}"
    if git_ok(repo, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"):
        raise _fail(f"Tag {tag} already exists")
    _git(worktree, "commit", "-q", "-am", f"chore(compose): version {version}", what="Could not commit the version bump")
    for _ in range(_MAX_REMERGES):
        job.set_phase(text="Running checks on the release")
        run_checks(job, worktree, phase=PHASE)
        job.set_phase(text=f"Building release {version}")
        started = time.time()
        result = job.proc.run(cfg["release_command"], cwd=worktree, env=env, log=job.log, cancel=job.cancel,
                              timeout=float(cfg.get("build_timeout") or 1800))
        if not result.ok:
            raise _fail("The release build failed", tail(result.output, 150, 8000))
        apk = newest_apk(worktree, cfg["release_apk_glob"], newer_than=started, phase=PHASE)
        info = inspect_apk(job, apk, cfg, phase=PHASE, cwd=worktree, env=env)
        if info.package != cfg["release_package"]:
            raise _fail(f"The release APK's package is {info.package}, not {cfg['release_package']}")
        if info.cert_sha256 != str(cfg["release_cert_sha256"]).replace(":", "").lower():
            raise _fail("The release APK is not signed with the release key", f"signer {info.cert_sha256}")
        head = git(worktree, "rev-parse", "HEAD")
        if advance_branch(job, repo, branch, tip, head):
            break
        # The release branch moved while we built: take it in and build again.
        tip = git(repo, "rev-parse", branch)
        job.log(f"{branch} moved to {tip[:12]}; merging it and rebuilding")
        _git(worktree, "merge", "--no-ff", "-m", f"Merge {branch} into the self-build release", tip,
             what=f"{branch} moved and no longer merges cleanly")
    else:
        raise _fail(f"{branch} kept moving during the release; try again")
    tag_build(repo, tag, head, f"Hermes Compose {version}", phase=PHASE)
    build_id = f"app-stable-{version}"
    folder = job.store.build_dir(build_id)
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(apk, folder / "app.apk")
    releases = Path(str(cfg["releases_dir"])).expanduser()
    with contextlib.suppress(OSError):
        releases.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(apk, releases / fill(cfg["release_name"], {"version": version}))
    build = {"id": build_id, "target": "app", "channel": "stable", "version": info.version_name or version,
             "tag": tag, "commit": head, "notes": notes, "created_at": time.time(),
             "apk": {"sha256": info.sha256, "size": info.size, "package": info.package}, "gateway": None}
    job.store.publish_build(build)
    job.log(f"released {version} as {tag}")
    publish = cfg.get("publish_command")
    if publish:
        values = {"version": version, "tag": tag, "apk": folder / "app.apk"}
        command = fill(publish, values) if isinstance(publish, str) else [fill(p, values) for p in publish]
        outcome = job.proc.run(command, cwd=repo, env=env, log=job.log, cancel=None, timeout=1800)
        if not outcome.ok:
            job.log(f"publish_command failed (exit {outcome.returncode}); the release itself stands")
    return build


def _merge_dev(job: Job, worktree: Path, run: dict) -> str:
    bead = run["bead_id"]
    # The run's own commit: the dev build's tag can carry other fixes that wait on dev (publish.py,
    # the dev train), and promoting one fix must not promote the others.
    _git(worktree, "merge", "--no-ff", "-m", f"Merge selfbuild/{bead}: {run['title']} ({bead})",
         run.get("_commit") or run["build"]["tag"],
         what="The fix no longer merges into the release branch cleanly")
    return git(worktree, "rev-parse", "HEAD")


def promote_app(job: Job) -> dict:
    run = job.run()
    with release_worktree(job, "app", f"sb-promote-{run['bead_id']}") as (worktree, tip):
        merge = _merge_dev(job, worktree, run)
        reason = _spec_ref(worktree, tip, run["id"])
        build = _release_app(job, worktree, tip, notes=run["build"]["notes"])
    job.beads.close(job.settings.repo_path("app"), run["bead_id"],
                    f"Promoted to main as {build['tag']}. {reason}")
    return {"build": build, "_promote_merge": merge}


def rollback_stable_app(job: Job) -> dict:
    """Main never goes down a version: revert the promote merge and release that."""
    run = job.run()
    merge = run.get("_promote_merge")
    if not merge:
        raise _fail("This build's promote merge is unknown, so it cannot be reverted")
    with release_worktree(job, "app", f"sb-rollback-{run['bead_id']}") as (worktree, tip):
        _git(worktree, "revert", "-m", "1", "--no-edit", merge,
             what="The promote no longer reverts cleanly; revert it by hand")
        return _release_app(job, worktree, tip, notes=f"- Takes back: {run['title']}")


# ── the live gateway: detached deploy, finished later ─────────────────────────────────────────

def _ensure_baseline(job: Job, repo: Path, tip: str) -> None:
    """Record what is live now as a stable build, once, so the first promote can be rolled back."""
    if job.store.channels()["gateway"]["stable"]["current"] is not None:
        return
    tag = f"live/baseline-{tip[:8]}"
    if not git_ok(repo, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"):
        tag_build(repo, tag, tip, "Live gateway before the first self-build promote", phase=PHASE)
    job.store.publish_build({
        "id": f"gateway-stable-{tip[:8]}", "target": "gateway", "channel": "stable", "version": tip[:8],
        "tag": tag, "commit": tip, "notes": "- The gateway as it was before self-build.",
        "created_at": time.time(), "apk": None, "gateway": None})


def launch_live_deploy(job: Job, *, kind: str, sha: str, key: str, extra: dict) -> None:
    folder = job.store.run_dir(job.run_id)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    log_file, exit_file = folder / f"live-deploy-{stamp}.log", folder / f"live-deploy-{stamp}.exit"
    command = fill(job.settings.repo("gateway")["live_deploy_command"], {"sha": sha})
    job.log(f"live deploy ({kind}): {command}")
    pid = job.launch(command, log_file, exit_file)
    job.store.put_doc("pending", key, {
        "run_id": job.run_id, "kind": kind, "sha": sha, "pid": pid, "started_at": time.time(),
        "log_file": str(log_file), "exit_file": str(exit_file), **extra})


def promote_gateway(job: Job) -> None:
    """Merge, check and tag; then hand the commit to the live deploy command, detached. The
    run stays ``promoting`` until ``finish_pending`` reads the command's result."""
    run = job.run()
    repo = job.settings.repo_path("gateway")
    with release_worktree(job, "gateway", f"sb-promote-{run['bead_id']}") as (worktree, tip):
        head = _merge_dev(job, worktree, run)
        reason = _spec_ref(worktree, tip, run["id"])
        job.set_phase(text="Running checks on the merge")
        run_checks(job, worktree, phase=PHASE)
        tag = f"live/{time.strftime('%Y%m%d-%H%M', time.gmtime())}-{run['bead_id']}"
        _ensure_baseline(job, repo, tip)
        tag_build(repo, tag, head, f"Live: {run['title']} ({run['bead_id']})", phase=PHASE)
    build = {"id": f"gateway-stable-{head[:8]}", "target": "gateway", "channel": "stable",
             "version": tag.split("/", 1)[1], "tag": tag, "commit": head, "notes": run["build"]["notes"],
             "created_at": time.time(), "apk": None, "gateway": None}
    job.set_phase(text="Deploying to the live gateway", _promote_merge=head)
    launch_live_deploy(job, kind="promote", sha=head, key=run["id"],
                       extra={"tip": tip, "build": build, "close_reason": f"Promoted to live as {tag}. {reason}"})


def start_gateway_rollback(job: Job, previous: dict, current: dict) -> None:
    launch_live_deploy(job, kind="rollback", sha=previous["commit"], key=job.run_id,
                       extra={"merge": current.get("commit"), "to": previous.get("id")})


def pending_result(doc: dict) -> Optional[int]:
    """The detached command's exit status; ``None`` while it still runs. A command that died
    without writing its status counts as failed (``-1``)."""
    try:
        return int(Path(doc["exit_file"]).read_text(encoding="utf-8-sig").strip() or "-1")
    except (OSError, ValueError):
        pass
    import psutil
    try:
        return None if psutil.pid_exists(int(doc["pid"])) else -1
    except (ValueError, TypeError):
        return -1


def _deploy_log_tail(doc: dict) -> str:
    try:
        return tail(Path(doc["log_file"]).read_text(encoding="utf-8-sig", errors="replace"), 60, 6000)
    except OSError:
        return ""


def revert_on_branch(job: Job, merge: str) -> None:
    """After a live rollback: take the promote merge back out of the release branch too, so the
    next deploy does not bring it back. Best effort; a failure is logged for the owner."""
    repo, branch = job.settings.repo_path("gateway"), job.settings.repo("gateway")["branch"]
    try:
        with release_worktree(job, "gateway", "sb-rollback-live") as (worktree, tip):
            git(worktree, "revert", "-m", "1", "--no-edit", merge)
            if not advance_branch(job, repo, branch, tip, git(worktree, "rev-parse", "HEAD")):
                job.log(f"{branch} moved; revert {merge[:12]} there by hand")
    except StepFailed as failure:
        job.log(f"could not revert {merge[:12]} on {branch}: {failure.summary}\n{failure.log_tail}")


def finish_promote(job: Job, doc: dict, code: int) -> dict:
    """Changes for the run once its live deploy ended (``state`` and friends)."""
    if code != 0:
        summary = ("The live deploy failed its health check; live was rolled back" if code == 1 else
                   "The live deploy failed and live may be unhealthy: check it now" if code == 4 else
                   f"The live deploy command failed (exit {code})")
        return {"state": "failed", "phase_text": summary,
                "error": {"phase": PHASE, "summary": summary, "log_tail": _deploy_log_tail(doc)}}
    repo, branch = job.settings.repo_path("gateway"), job.settings.repo("gateway")["branch"]
    note = "On the main channel"
    try:
        if not advance_branch(job, repo, branch, doc["tip"], doc["sha"]):
            note = f"Live, but {branch} moved meanwhile: merge {doc['build']['tag']} into it"
    except StepFailed as failure:
        note = f"Live, but {branch} was not moved: {failure.summary}"
    job.store.publish_build(doc["build"])
    run = job.run()
    job.beads.close(repo, run["bead_id"], doc.get("close_reason") or f"Promoted. spec: none - self-build run {run['id']}")
    return {"state": "promoted", "phase_text": note, "error": None, "build": doc["build"]}
