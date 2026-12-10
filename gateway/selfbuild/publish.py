"""Turning a checked commit into a DEV build: an APK, or the dev gateway instance.

Order matters, and is the same for both targets: build, verify, tag, then make the build its
channel's current one. A failure anywhere leaves ``channels.json`` untouched and no tag behind,
so every published build has a tag and a failed attempt changes no channel.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

from gateway.selfbuild.pipeline import Job
from gateway.selfbuild.proc import StepFailed, git, git_ok, tail
from gateway.selfbuild.settings import fill

_BADGING = re.compile(r"^package: name='([^']+)' versionCode='(\d+)' versionName='([^']*)'", re.MULTILINE)
_CERT = re.compile(r"certificate SHA-256 digest: ([0-9a-fA-F:]+)")


@dataclass
class ApkInfo:
    package: str
    version_code: int
    version_name: str
    cert_sha256: str
    sha256: str
    size: int


def _build_tools() -> Optional[Path]:
    """The newest Android SDK build-tools folder that has aapt2 and apksigner."""
    for root in filter(None, (os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT"),
                              str(Path.home() / "Library/Android/sdk"))):
        folder = Path(root) / "build-tools"
        if not folder.is_dir():
            continue
        versions = sorted((p for p in folder.iterdir() if p.is_dir()), reverse=True,
                          key=lambda p: tuple(int(n) if n.isdigit() else 0 for n in re.split(r"[.-]", p.name)))
        for candidate in versions:
            if (candidate / "aapt2").exists() and (candidate / "apksigner").exists():
                return candidate
    return None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inspect_apk(job: Job, apk: Path, repo_cfg: dict, *, phase: str, cwd: Path, env: dict) -> ApkInfo:
    """Package, version and signer of *apk*, read with the SDK tools (or the configured
    commands). An APK that cannot be read or whose signature does not verify fails the phase."""
    tools = None
    commands = {}
    for key, default in (("badging_command", ["{aapt2}", "dump", "badging", "{apk}"]),
                         ("signature_command", ["{apksigner}", "verify", "--print-certs", "{apk}"])):
        configured = repo_cfg.get(key)
        if not configured:
            tools = tools or _build_tools()
            if tools is None:
                raise StepFailed(phase, "Android SDK build-tools (aapt2, apksigner) were not found", "")
        values = {"apk": apk, "aapt2": (tools / "aapt2") if tools else "",
                  "apksigner": (tools / "apksigner") if tools else ""}
        template = configured or default
        commands[key] = fill(template, values) if isinstance(template, str) else [
            fill(part, values) for part in template]
    badging = job.proc.run(commands["badging_command"], cwd=cwd, env=env, cancel=job.cancel, timeout=300)
    match = _BADGING.search(badging.output)
    if not badging.ok or match is None:
        raise StepFailed(phase, "The built APK could not be read", tail(badging.output))
    signature = job.proc.run(commands["signature_command"], cwd=cwd, env=env, cancel=job.cancel, timeout=300)
    cert = _CERT.search(signature.output)
    if not signature.ok or cert is None:
        raise StepFailed(phase, "The built APK's signature did not verify", tail(signature.output))
    return ApkInfo(match.group(1), int(match.group(2)), match.group(3),
                   cert.group(1).replace(":", "").lower(), sha256_file(apk), apk.stat().st_size)


def newest_apk(worktree: Path, pattern: str, *, newer_than: float, phase: str) -> Path:
    found = [p for p in worktree.glob(pattern) if p.is_file() and p.stat().st_mtime >= newer_than - 2]
    if not found:
        raise StepFailed(phase, f"The build produced no APK at {pattern}", "")
    return max(found, key=lambda p: p.stat().st_mtime)


def tag_build(repo: Path, tag: str, commit: str, message: str, *, phase: str) -> None:
    try:
        git(repo, "tag", "-a", tag, "-m", message, commit)
    except StepFailed as failure:
        raise StepFailed(phase, f"Could not create tag {tag}", failure.log_tail) from failure


# ── the dev train ─────────────────────────────────────────────────────────────────────────────
# A dev build carries every fix that waits on dev, not only its own: installing the newest dev
# build must not take an earlier, still unpromoted fix away. Run branches stay pure (cut from the
# release branch, one fix each) so each fix is promoted alone; only the build is assembled.

def waiting_fixes(job: Job, run: dict) -> list[dict]:
    """The other fixes of this target that are ready on dev, oldest build first."""
    others = [r for r in job.store.list_runs()
              if r.get("id") != run["id"] and r.get("target") == run["target"]
              and r.get("state") == "ready" and r.get("_commit") and r.get("bead_id")]
    return sorted(others, key=lambda r: (r.get("build") or {}).get("created_at") or 0)


def _ref(run: dict) -> dict:
    return {"bead_id": run["bead_id"], "title": run.get("title") or ""}


@contextlib.contextmanager
def assembled(job: Job, worktree: Path, commit: str) -> Iterator[tuple[str, list[dict], list[dict]]]:
    """``(build commit, included, left out)``: *commit* with the waiting fixes merged on top, on
    a detached HEAD in the run's worktree. A fix that does not merge cleanly is left out and
    named. The worktree is back on its branch afterwards; the run's branch never moves."""
    others = waiting_fixes(job, job.run())
    if not others:
        yield commit, [], []
        return
    branch = git(worktree, "rev-parse", "--abbrev-ref", "HEAD")
    git(worktree, "checkout", "-q", "--detach", commit)
    included, left_out = [], []
    try:
        for other in others:
            message = f"Dev build: with {other['bead_id']}: {other.get('title') or ''}".strip()
            if git_ok(worktree, "merge", "--no-ff", "-q", "-m", message, other["_commit"]):
                included.append(_ref(other))
            else:
                git_ok(worktree, "merge", "--abort")
                left_out.append(_ref(other))
                job.log(f"{other['bead_id']} does not merge with this fix; left out of this dev build")
        yield git(worktree, "rev-parse", "HEAD"), included, left_out
    finally:
        if branch and branch != "HEAD":
            git_ok(worktree, "checkout", "-q", "-f", branch)


def _with_train(notes: str, included: list[dict], left_out: list[dict]) -> str:
    lines = [notes.rstrip()] if notes.strip() else []
    if included:
        lines.append("- Also in this dev build: " + "; ".join(
            f"{r['bead_id']} ({r['title']})" if r["title"] else r["bead_id"] for r in included) + ".")
    if left_out:
        lines.append("- Not in this dev build (does not merge with it): "
                     + ", ".join(r["bead_id"] for r in left_out) + ".")
    return "\n".join(lines)


def _dev_tag(repo: Path, run: dict, number: int) -> str:
    """``dev/<bead>-<attempt>``; a rebuild of the same attempt adds the build number."""
    tag = f"dev/{run['bead_id']}-{run['attempt']}"
    return f"{tag}.{number}" if git_ok(repo, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}") else tag


def _on_the_train(job: Job, worktree: Path, commit: str, notes: str, publish) -> dict:
    """Publish the assembled build; if the fixes build together badly, publish this fix alone."""
    with assembled(job, worktree, commit) as (build_commit, included, left_out):
        try:
            return publish(job, worktree, build_commit, _with_train(notes, included, left_out), included, left_out)
        except StepFailed as failure:
            if not included:
                raise
            job.log(f"the assembled dev build failed ({failure.summary}); building this fix alone")
            alone_out = included + left_out
    git(worktree, "checkout", "-q", "--detach", commit)
    try:
        return publish(job, worktree, commit, _with_train(notes, [], alone_out), [], alone_out)
    finally:
        git_ok(worktree, "checkout", "-q", "-f", "-")


def publish_app(job: Job, worktree: Path, commit: str, notes: str) -> dict:
    return _on_the_train(job, worktree, commit, notes, _publish_app)


def _publish_app(job: Job, worktree: Path, commit: str, notes: str, included: list, left_out: list) -> dict:
    run = job.run()
    cfg = job.settings.repo("app")
    env = job.env("app")
    number = job.store.next_counter("app-dev")
    command = fill(cfg["build_command"], {"n": number, "bead": run["bead_id"], "worktree": worktree})
    job.set_phase("building", f"Building dev build {number}")
    job.log(f"build: {command}")
    started = time.time()
    result = job.proc.run(command, cwd=worktree, env=env, log=job.log, cancel=job.cancel,
                          timeout=float(cfg.get("build_timeout") or 1800))
    if not result.ok:
        why = "timed out" if result.timed_out else f"exit {result.returncode}"
        raise StepFailed("building", f"The dev build failed ({why})", tail(result.output, 150, 8000))
    apk = newest_apk(worktree, cfg["apk_glob"], newer_than=started, phase="building")
    job.set_phase(text="Verifying the APK")
    info = inspect_apk(job, apk, cfg, phase="building", cwd=worktree, env=env)
    if info.package != cfg["dev_package"]:
        raise StepFailed("building", f"The APK's package is {info.package}, not {cfg['dev_package']}", "")
    build_id = f"app-dev-{number:04d}"
    tag = _dev_tag(job.settings.repo_path("app"), run, number)
    folder = job.store.build_dir(build_id)
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(apk, folder / "app.apk")
    job.check_cancel()
    tag_build(job.settings.repo_path("app"), tag, commit, f"Dev build {info.version_name}: {run['title']}",
              phase="building")
    build = {"id": build_id, "target": "app", "channel": "dev", "version": info.version_name, "tag": tag,
             "commit": commit, "notes": notes, "created_at": time.time(),
             "apk": {"sha256": info.sha256, "size": info.size, "package": info.package}, "gateway": None,
             "includes": included, "left_out": left_out}
    job.store.publish_build(build)
    job.log(f"published {build_id} {info.version_name} as {tag}")
    return build


def gateway_info(settings) -> dict:
    dev = settings.dev_gateway
    url = dev.get("public_url") or f"http://{dev['bind']}:{int(dev['dashboard_port'])}"
    return {"url": url, "api_port": int(dev["api_port"]), "healthy": True}


def publish_gateway(job: Job, worktree: Path, commit: str, notes: str) -> dict:
    return _on_the_train(job, worktree, commit, notes, _publish_gateway)


def _publish_gateway(job: Job, worktree: Path, commit: str, notes: str, included: list, left_out: list) -> dict:
    run = job.run()
    number = job.store.next_counter("gateway-dev")
    job.set_phase("building", "Starting the dev gateway on this commit")
    from gateway.selfbuild.devgateway import DeployFailed
    try:
        job.devgateway().deploy(commit, log=job.log, cancel=job.cancel)
    except DeployFailed as failure:
        raise StepFailed("building", str(failure), failure.detail) from failure
    job.check_cancel()
    repo = job.settings.repo_path("gateway")
    tag = _dev_tag(repo, run, number)
    tag_build(repo, tag, commit, f"Dev gateway build {number}: {run['title']}", phase="building")
    build = {"id": f"gateway-dev-{number:04d}", "target": "gateway", "channel": "dev",
             "version": f"{commit[:8]}-dev.{number}", "tag": tag, "commit": commit, "notes": notes,
             "created_at": time.time(), "apk": None, "gateway": gateway_info(job.settings),
             "includes": included, "left_out": left_out}
    job.store.publish_build(build)
    job.log(f"published {build['id']} as {tag}")
    return build


PUBLISHERS = {"app": publish_app, "gateway": publish_gateway}
