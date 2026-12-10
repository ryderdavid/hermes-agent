"""The real ``publish``, ``deploy`` and ``smoke`` adapters for epic runs (hermes-agent-dkt.25, task 4.4).

They plug into the handler contract in :mod:`gateway.epic_run_delivery` and run in the executor,
outside the board lock.

**Publisher** (:class:`GitPublisher`). Pushes the run's integrated SHA to the run's fork as a PR
branch (the branch named in terms, ``repo.publish_branch``, else the run's own integration branch)
and opens or reuses the PR into the fork branch. It pushes only through a remote of the run's
repository whose push URL is the run's ``repo.identity`` (its origin at confirmation): any other
remote, an upstream included, is refused, and so is pushing onto the fork branch itself. The push is
fast-forward only. On GitHub it finds an open PR with ``gh pr list`` before ``gh pr create``; a fork
elsewhere publishes the branch alone and says so. A re-run finds the pushed branch and the PR.

**Staging targets** live in config, ``kanban.run_staging_targets.<name>``; a run's
``repo.staging_target`` names one (by name or by its path)::

    kanban:
      run_staging_targets:
        practice:
          path: ~/Code/hermes-epic-staging
          fetch: true            # fetch the SHA from the run's repository into ``path`` first
          deploy: bin/deploy {sha} --op {operation_id}
          revision: bin/revision # prints the running revision; non-zero exit = down
          health: bin/health
          smoke: bin/smoke {sha}
          replay_on_observe: true  # deploy never redeploys a repeated operation ID
          timeout_seconds: 300
          env: {STAGING_URL: "http://127.0.0.1:18765"}

Commands run in ``path`` without a shell; ``{sha}``, ``{operation_id}`` and ``{path}`` are filled
in. ``{operation_id}`` is the action's operation ID made safe for a command line (letters, digits
and ``. _ : -``; :func:`command_operation_id`). Deploy exit status 0 means deployed; any other means
it did not take effect. Staging probes run with ``sh -c`` in ``path``, with the target's ``env``
plus ``HERMES_STAGING_SHA``, ``HERMES_STAGING_TARGET`` and ``HERMES_STAGING_PATH``; exit 0 passes.

**Deployer** (:class:`CommandDeployer`). Fetches the SHA when the target asks, runs the deploy
command with the action's operation ID, then reads the revision back. An unknown deploy is settled
by reading the revision: the requested SHA means it happened, and nothing is deployed again. When it
does not show and the target is idempotent by operation ID (``replay_on_observe``), the same
operation is issued again, which the target replays or resumes; otherwise it stays pending.

**Smoker** (:class:`CommandSmoker`). Runs the target's health and smoke commands (as probes
``staging:health`` and ``staging:smoke``) and every staging probe of the run, and reports the
revision staging runs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from gateway.epic_run_delivery import (DeliveryFailed, DeployRequest, DeployResult, ProbeResult,
                                       PublishRequest, PublishResult, SmokeRequest, SmokeResult)

_log = logging.getLogger(__name__)

CONFIG_KEY = "run_staging_targets"
DEFAULT_TIMEOUT = 300
GIT_TIMEOUT = 300
_SHA = re.compile(r"^[0-9a-f]{40}$")
_OP_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_GITHUB = re.compile(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$")
_DETAIL_CHARS = 2000


def _tail(text: str) -> str:
    text = (text or "").strip()
    return text[-_DETAIL_CHARS:]


def command_operation_id(operation_id: str) -> str:
    """``operation_id`` as a command-line token: unchanged when it is already letters, digits and
    ``. _ : -`` (at most 128); otherwise the other characters become ``.`` and a digest of the
    original is appended, so two IDs never map to one token."""
    if _OP_SAFE.match(operation_id):
        return operation_id
    token = re.sub(r"[^A-Za-z0-9._:-]", ".", operation_id).lstrip("._:-") or "op"
    return f"{token[:111]}.{hashlib.sha256(operation_id.encode()).hexdigest()[:16]}"


# --------------------------------------------------------------------------
# Staging targets from config
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class StagingTarget:
    name: str
    path: str
    deploy: str
    revision: str
    health: Optional[str] = None
    smoke: Optional[str] = None
    fetch: bool = False
    replay_on_observe: bool = False
    timeout: int = DEFAULT_TIMEOUT
    env: Mapping[str, str] = field(default_factory=dict)


def load_staging_targets(kanban_cfg: Any) -> tuple[dict[str, StagingTarget], list[str]]:
    """``(targets, errors)`` from ``kanban.run_staging_targets``. A malformed entry is left out and
    named in ``errors``."""
    raw = kanban_cfg.get(CONFIG_KEY) if isinstance(kanban_cfg, Mapping) else None
    targets: dict[str, StagingTarget] = {}
    errors: list[str] = []
    if raw is None:
        return targets, errors
    if not isinstance(raw, Mapping):
        return targets, [f"kanban.{CONFIG_KEY} must be a mapping of target names"]
    for name, entry in raw.items():
        where = f"kanban.{CONFIG_KEY}.{name}"
        if not isinstance(entry, Mapping):
            errors.append(f"{where} must be a mapping")
            continue
        missing = [k for k in ("path", "deploy", "revision") if not str(entry.get(k) or "").strip()]
        if missing:
            errors.append(f"{where} is missing {', '.join(missing)}")
            continue
        env = entry.get("env") or {}
        timeout = entry.get("timeout_seconds", DEFAULT_TIMEOUT)
        if not isinstance(env, Mapping) or isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
            errors.append(f"{where}: env must be a mapping and timeout_seconds a positive integer")
            continue
        flags = {k: entry.get(k, False) for k in ("fetch", "replay_on_observe")}
        if not all(isinstance(v, bool) for v in flags.values()):
            errors.append(f"{where}: fetch and replay_on_observe must be true or false")
            continue
        targets[str(name)] = StagingTarget(
            name=str(name), path=str(Path(str(entry["path"])).expanduser()), deploy=str(entry["deploy"]),
            revision=str(entry["revision"]), health=str(entry["health"]) if entry.get("health") else None,
            smoke=str(entry["smoke"]) if entry.get("smoke") else None, timeout=timeout,
            env={str(k): str(v) for k, v in env.items()}, **flags)
    return targets, errors


def find_target(targets: Mapping[str, StagingTarget], wanted: str) -> Optional[StagingTarget]:
    """The target named ``wanted``, or the one whose path is ``wanted``."""
    if wanted in targets:
        return targets[wanted]
    try:
        path = Path(wanted).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return next((t for t in targets.values() if Path(t.path).resolve() == path), None)


class _TargetCommands:
    def __init__(self, targets: Mapping[str, StagingTarget]):
        self.targets = dict(targets)

    def target(self, name: str) -> StagingTarget:
        found = find_target(self.targets, name) if name else None
        if found is None:
            raise DeliveryFailed(f"staging target {name!r} is not configured under kanban.{CONFIG_KEY}")
        if not Path(found.path).is_dir():
            raise DeliveryFailed(f"staging target {found.name} has no folder at {found.path}")
        return found

    @staticmethod
    def _env(target: StagingTarget, sha: str) -> dict:
        return {**os.environ, **target.env, "HERMES_STAGING_SHA": sha, "HERMES_STAGING_TARGET": target.name,
                "HERMES_STAGING_PATH": target.path}

    def command(self, target: StagingTarget, template: str, *, sha: str = "",
                operation_id: str = "") -> subprocess.CompletedProcess:
        """Run one target command; ``OSError`` when it could not start, ``TimeoutExpired`` on timeout."""
        values = {"sha": sha, "operation_id": operation_id, "path": target.path}
        argv = [part.format(**values) for part in shlex.split(template)]
        if argv and not os.path.isabs(argv[0]) and os.sep in argv[0]:
            argv[0] = str(Path(target.path) / argv[0])
        return subprocess.run(argv, cwd=target.path, env=self._env(target, sha), capture_output=True, text=True,
                              timeout=target.timeout, stdin=subprocess.DEVNULL, check=False)

    def revision(self, target: StagingTarget) -> Optional[str]:
        """The revision staging runs, or None when it is down or cannot say."""
        try:
            proc = self.command(target, target.revision)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        lines = (proc.stdout or "").strip().splitlines()
        value = lines[-1].strip().lower() if lines else ""
        return value if proc.returncode == 0 and value and value != "down" else None


# --------------------------------------------------------------------------
# Deploy
# --------------------------------------------------------------------------

def _git(cwd: str, *args: str, timeout: int = GIT_TIMEOUT) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL, check=False,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})


class CommandDeployer(_TargetCommands):
    """Deploys through the target's configured commands (see the module doc)."""

    def _fetch(self, target: StagingTarget, request: DeployRequest) -> None:
        if _git(target.path, "cat-file", "-e", f"{request.sha}^{{commit}}").returncode == 0:
            return
        if not request.repo:
            raise DeliveryFailed(f"{target.name} fetches the revision from the run's repository, which is not named")
        try:
            fetched = _git(target.path, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                           str(Path(request.repo).expanduser()), request.sha)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeliveryFailed(f"could not fetch {request.sha} into {target.path}: {exc}") from exc
        if fetched.returncode != 0:
            raise DeliveryFailed(f"could not fetch {request.sha} from {request.repo} into {target.path}: "
                                 f"{_tail(fetched.stderr)}")

    def deploy(self, request: DeployRequest) -> DeployResult:
        target = self.target(request.staging_target)
        if not _SHA.match(request.sha):
            raise DeliveryFailed(f"deploy needs a full commit SHA, not {request.sha!r}")
        if target.fetch:
            self._fetch(target, request)
        token = command_operation_id(request.operation_id)
        try:
            proc = self.command(target, target.deploy, sha=request.sha, operation_id=token)
        except (OSError, ValueError) as exc:
            raise DeliveryFailed(f"the deploy command of {target.name} could not start: {exc}") from exc
        # subprocess.TimeoutExpired propagates: the deploy may or may not have happened (unknown).
        if proc.returncode != 0:
            running = self.revision(target)
            raise DeliveryFailed(f"{target.name} deploy exited {proc.returncode}: "
                                 f"{_tail(proc.stderr) or _tail(proc.stdout) or 'no output'}; "
                                 f"staging is running {running or 'nothing (down)'}")
        record = self._record(proc.stdout)
        running = self.revision(target)
        if running is None:
            raise RuntimeError(f"{target.name} deployed but its revision cannot be read back yet")
        return DeployResult(deployed_revision=running, operation_id=request.operation_id, staging_target=target.name,
                            repeated=bool(record.get("replayed")), target_operation_id=token)

    @staticmethod
    def _record(stdout: str) -> dict:
        for line in reversed((stdout or "").strip().splitlines()):
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if isinstance(data, dict):
                return data
        return {}

    def observe(self, request: DeployRequest) -> Optional[DeployResult]:
        target = self.target(request.staging_target)
        token = command_operation_id(request.operation_id)
        if self.revision(target) == request.sha:  # it happened: never deploy again
            return DeployResult(deployed_revision=request.sha, operation_id=request.operation_id,
                                staging_target=target.name, target_operation_id=token)
        if target.replay_on_observe:  # the same operation: the target replays or resumes it
            return self.deploy(request)
        return None


# --------------------------------------------------------------------------
# Smoke
# --------------------------------------------------------------------------

class CommandSmoker(_TargetCommands):
    """Runs the target's checks and the run's staging probes (see the module doc)."""

    def _check(self, criterion_id: str, run) -> ProbeResult:
        try:
            proc = run()
        except subprocess.TimeoutExpired:
            return ProbeResult(criterion_id, False, "timed out")
        except (OSError, ValueError) as exc:
            return ProbeResult(criterion_id, False, f"could not run: {exc}")
        out = _tail((proc.stdout or "") + (proc.stderr or ""))
        return ProbeResult(criterion_id, proc.returncode == 0, out or f"exit {proc.returncode}")

    def smoke(self, request: SmokeRequest) -> SmokeResult:
        target = self.target(request.staging_target)
        results = []
        for criterion_id, template in (("staging:health", target.health), ("staging:smoke", target.smoke)):
            if template:
                results.append(self._check(criterion_id, lambda t=template: self.command(target, t, sha=request.sha)))
        for probe in request.probes:
            if not probe.command:
                results.append(ProbeResult(probe.criterion_id, False, "the probe names no command to run"))
                continue
            results.append(self._check(probe.criterion_id, lambda p=probe: subprocess.run(
                ["sh", "-c", p.command], cwd=target.path, env=self._env(target, request.sha), capture_output=True,
                text=True, timeout=target.timeout, stdin=subprocess.DEVNULL, check=False)))
        return SmokeResult(revision=self.revision(target), probes=tuple(results))


# --------------------------------------------------------------------------
# Publish
# --------------------------------------------------------------------------

def _norm_url(url: Optional[str]) -> str:
    url = (url or "").strip().rstrip("/")
    return url.removesuffix(".git")


def github_repo(url: str) -> Optional[str]:
    """``owner/repo`` when ``url`` is a GitHub remote, else None."""
    found = _GITHUB.search((url or "").strip())
    return f"{found.group(1)}/{found.group(2)}" if found else None


class GitPublisher:
    """Pushes to the run's fork and opens or reuses the PR (see the module doc)."""

    def __init__(self, *, gh: str = "gh", github_repo=github_repo, timeout: int = GIT_TIMEOUT):
        self.gh, self.github_repo, self.timeout = gh, github_repo, timeout

    # -- the request ---------------------------------------------------------

    def _checked(self, request: PublishRequest) -> tuple[str, str, str, str]:
        """``(repo, remote, push_url, head_branch)``, or DeliveryFailed."""
        if not request.repo or not Path(request.repo).expanduser().is_dir():
            raise DeliveryFailed(f"the run's repository {request.repo!r} is not on this machine")
        repo = str(Path(request.repo).expanduser())
        if not _SHA.match(request.sha):
            raise DeliveryFailed(f"publication needs a full commit SHA, not {request.sha!r}")
        if _git(repo, "cat-file", "-e", f"{request.sha}^{{commit}}").returncode != 0:
            raise DeliveryFailed(f"{request.sha} is not a commit in {repo}")
        head = self._head_branch(request)
        base = (request.fork_branch or "").strip()
        if not base:
            raise DeliveryFailed("the run names no fork branch for the PR to target")
        if head == base or head == base.removeprefix("refs/heads/"):
            raise DeliveryFailed(f"refusing to push onto the fork branch {base} itself; the run publishes a PR branch")
        if _git(repo, "check-ref-format", "--branch", head).returncode != 0:
            raise DeliveryFailed(f"{head!r} is not a valid branch name")
        remote, push_url = self._fork_remote(repo, request.fork_identity)
        return repo, remote, push_url, head

    @staticmethod
    def _head_branch(request: PublishRequest) -> str:
        head = (request.publish_branch or request.ref or "").strip()
        if not head:
            raise DeliveryFailed("the run names no integration ref or PR branch to publish")
        return head.removeprefix("refs/heads/")

    @staticmethod
    def _fork_remote(repo: str, identity: Optional[str]) -> tuple[str, str]:
        """The remote whose push URL is the run's fork (``repo.identity``); refuse anything else."""
        if not identity:
            raise DeliveryFailed("the run records no fork identity (repo.identity); refusing to push anywhere")
        listed = _git(repo, "remote")
        for name in (listed.stdout or "").split():
            push = (_git(repo, "remote", "get-url", "--push", name).stdout or "").strip()
            fetch = (_git(repo, "remote", "get-url", name).stdout or "").strip()
            if _norm_url(push) == _norm_url(identity) and _norm_url(fetch) == _norm_url(identity):
                return name, push
        raise DeliveryFailed(f"no remote of {repo} fetches from and pushes to the run's fork {identity}; "
                             "refusing to push to any other remote")

    # -- the branch ------------------------------------------------------------

    @staticmethod
    def _remote_sha(repo: str, remote: str, head: str) -> Optional[str]:
        listed = _git(repo, "ls-remote", "--heads", remote, f"refs/heads/{head}")
        if listed.returncode != 0:
            raise RuntimeError(f"cannot read the fork's branches: {_tail(listed.stderr)}")
        for line in (listed.stdout or "").splitlines():
            sha, _, ref = line.partition("\t")
            if ref.strip() == f"refs/heads/{head}":
                return sha.strip()
        return None

    def _push(self, repo: str, remote: str, sha: str, head: str) -> None:
        if self._remote_sha(repo, remote, head) == sha:
            return  # already published: a re-run pushes nothing
        try:
            pushed = _git(repo, "push", "--porcelain", "--no-verify", remote, f"{sha}:refs/heads/{head}",
                          timeout=self.timeout)
        except OSError as exc:
            raise DeliveryFailed(f"git push could not start: {exc}") from exc
        if pushed.returncode == 0:
            return
        report = f"{pushed.stdout}\n{pushed.stderr}"
        if any(line.startswith("!") for line in (pushed.stdout or "").splitlines()) or "[rejected]" in report:
            raise DeliveryFailed(f"the fork refused the push to {head}: {_tail(report)}")
        raise RuntimeError(f"git push to {remote} ended without a clear answer: {_tail(report)}")

    # -- the PR ----------------------------------------------------------------

    def _gh(self, *args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([self.gh, *args], capture_output=True, text=True, timeout=self.timeout,
                                  stdin=subprocess.DEVNULL, check=False,
                                  env={**os.environ, "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"})
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeliveryFailed(f"gh could not run: {exc}") from exc

    def _find_pr(self, slug: str, head: str, base: str) -> Optional[tuple[str, Optional[int]]]:
        found = self._gh("pr", "list", "--repo", slug, "--head", head, "--base", base, "--state", "open",
                         "--json", "url,number", "--limit", "1")
        if found.returncode != 0:
            raise DeliveryFailed(f"gh pr list failed: {_tail(found.stderr)}")
        try:
            rows = json.loads(found.stdout or "[]")
        except ValueError as exc:
            raise DeliveryFailed(f"gh pr list answered something unreadable: {_tail(found.stdout)}") from exc
        if rows and isinstance(rows[0], dict) and rows[0].get("url"):
            number = rows[0].get("number")
            return str(rows[0]["url"]), int(number) if isinstance(number, int) else None
        return None

    @staticmethod
    def _body(request: PublishRequest) -> str:
        lines = [f"Epic run {request.run_id} for {request.epic_id or 'the epic'}, at {request.sha}.", ""]
        if request.issues:
            lines += ["Required issues:", *(f"- {i}" for i in request.issues), ""]
        if request.follow_ups:
            lines += ["Follow-ups filed:", *(f"- {f}" for f in request.follow_ups), ""]
        lines.append("Opened by the Hermes epic runner.")
        return "\n".join(lines)

    def _open_pr(self, request: PublishRequest, slug: str, head: str, base: str) -> tuple[str, Optional[int]]:
        found = self._find_pr(slug, head, base)
        if found:
            return found
        created = self._gh("pr", "create", "--repo", slug, "--head", head, "--base", base,
                           "--title", request.title or f"Epic run {request.run_id}", "--body", self._body(request))
        if created.returncode != 0:
            found = self._find_pr(slug, head, base)  # created after all, or opened meanwhile
            if found:
                return found
            raise DeliveryFailed(f"gh pr create failed: {_tail(created.stderr) or _tail(created.stdout)}")
        url = next((w for w in (created.stdout or "").split() if w.startswith("http")), "")
        if not url:
            found = self._find_pr(slug, head, base)
            if found:
                return found
            raise DeliveryFailed(f"gh pr create named no PR: {_tail(created.stdout)}")
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        return url, int(tail) if tail.isdigit() else None

    def _result(self, request: PublishRequest, push_url: str, head: str,
                pr: Optional[tuple[str, Optional[int]]]) -> PublishResult:
        if pr is None:
            return PublishResult(published_ref=f"refs/heads/{head}", published_sha=request.sha, pr_url="",
                                 no_pr_reason=f"the fork {push_url} is not on GitHub, so only the branch is published")
        return PublishResult(published_ref=f"refs/heads/{head}", published_sha=request.sha, pr_url=pr[0],
                             pr_number=pr[1])

    # -- the adapter -------------------------------------------------------------

    def publish(self, request: PublishRequest) -> PublishResult:
        repo, remote, push_url, head = self._checked(request)
        self._push(repo, remote, request.sha, head)
        slug = self.github_repo(push_url)
        base = request.fork_branch.removeprefix("refs/heads/")
        return self._result(request, push_url, head, self._open_pr(request, slug, head, base) if slug else None)

    def observe(self, request: PublishRequest) -> Optional[PublishResult]:
        """Read-only: the branch at the SHA and its open PR mean it happened; anything less is a
        definite no, so the next round publishes again (which finds whatever exists)."""
        repo, remote, push_url, head = self._checked(request)
        if self._remote_sha(repo, remote, head) != request.sha:
            raise DeliveryFailed(f"the fork's {head} is not at {request.sha}")
        slug = self.github_repo(push_url)
        if not slug:
            return self._result(request, push_url, head, None)
        pr = self._find_pr(slug, head, request.fork_branch.removeprefix("refs/heads/"))
        if pr is None:
            raise DeliveryFailed(f"{head} is pushed but no PR is open for it")
        return self._result(request, push_url, head, pr)


# --------------------------------------------------------------------------
# Wiring
# --------------------------------------------------------------------------

def adapters_from_config(kanban_cfg: Any) -> dict:
    """The adapters the gateway installs: ``{publisher, deployer, smoker}``. A malformed staging
    target is logged and left out; a run naming it fails its deploy and asks."""
    targets, errors = load_staging_targets(kanban_cfg)
    for error in errors:
        _log.warning("epic run delivery: %s", error)
    return {"publisher": GitPublisher(), "deployer": CommandDeployer(targets), "smoker": CommandSmoker(targets)}


def install_from_config(kanban_cfg: Any, **kwargs: Any) -> None:
    """Install the delivery phase with the real adapters chosen from ``kanban_cfg``."""
    from gateway import epic_run_delivery
    epic_run_delivery.install(**adapters_from_config(kanban_cfg), **kwargs)


__all__ = [
    "CONFIG_KEY", "CommandDeployer", "CommandSmoker", "GitPublisher", "StagingTarget", "adapters_from_config",
    "command_operation_id", "find_target", "github_repo", "install_from_config", "load_staging_targets",
]
