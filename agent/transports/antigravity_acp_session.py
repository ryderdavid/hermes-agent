"""One Antigravity ACP worker session: spawn ``agy acp``, handshake, option selection, prompt turns,
cancel and teardown.

Hermes is an unmodified ACP client here: ``initialize`` advertises no client capabilities (no file
system, no terminal), ``session/new`` gets the owning workspace and no MCP servers (unless a
:class:`Launch` names them: the epic-run adapter's one Hermes server; or the caller passes
``mcp_servers``: the surfaces bridge, :mod:`agent.transports.surface_mcp_bridge`), and a prompt is the
task text only. The worker's own agent loop, tools, sign-in and billing stay Antigravity's.
Every failure raises :class:`AntigravityWorkerError` naming the stage; nothing is retried elsewhere.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, NoReturn, Optional

from agent.transports.antigravity_acp import (
    AntigravityACPClient, AntigravityACPError, AntigravityACPTransportError, AntigravityWorkerError,
)
from agent.transports.antigravity_acp_options import (
    EFFORT_CATEGORY, MODEL_CATEGORY, Requested, ensure_default_mode, select_options,
)
from agent.transports import antigravity_served as served_store

SUPPORTED_PROTOCOL_VERSIONS = frozenset({1})
AUTH_REQUIRED_CODE = -32000
AUTH_FIX = "Run `agy` or `agy acp --login` once in a terminal to sign in, then retry."

#: Google/Gemini credentials agy would otherwise pick up instead of its own cached sign-in (a metered key or a
#: Cloud project would bill per call instead of the subscription: gemini-chat-routes GR12).
GOOGLE_KEY_STRIP = frozenset({
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION", "GOOGLE_GEMINI_API_KEY", "GOOGLE_GENAI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI",
})
GOOGLE_KEY_STRIP_PREFIXES = ("GOOGLE_GENAI_", "GOOGLE_CLOUD_", "GEMINI_", "VERTEX_")
API_KEY_SIGN_IN = "Antigravity is signed in with an API key; this route runs only on the subscription"
#: GR5: ``stopReason: max_tokens`` completes the turn with this warning.
OUTPUT_LIMIT_WARNING = "Antigravity stopped at its output limit"
REFUSAL_TEXT = "Antigravity declined this request"

#: agy versions whose mid-turn ``session/prompt`` steering was verified by the live release smoke.
#: Empty until that smoke passes (docs/releases); steering is refused for every other version.
VERIFIED_STEER_VERSIONS: frozenset[str] = frozenset()

#: agy versions whose ``session/resume`` was shown by the live smoke to restore the conversation (gemini-chat-routes
#: GR4, task 2.5): 1.5.25 on 2026-12-07, after a ``session/close`` and a new process, replaying nothing. Any other
#: version: a chat that lost its session is re-seeded from the Hermes transcript instead.
VERIFIED_RESUME_VERSIONS: frozenset[str] = frozenset({"1.5.25"})

_SIGN_IN_KEYS = ("tier", "authMethod", "auth_method", "signIn", "sign_in")


def _names_api_key(value: Any) -> bool:
    """A sign-in value naming an API key. agy 1.5.25's tier is an object: only its ``id`` and ``name`` count (its
    ``upgradeUri`` is a link, not the sign-in)."""
    if isinstance(value, dict):
        return any(_names_api_key(value.get(key)) for key in ("id", "name"))
    if isinstance(value, bool) or value is None:
        return False
    text = str(value).strip().lower().replace("_", "-").replace(" ", "-")
    return "api-key" in text or "apikey" in text


def api_key_sign_in(*metas: Any) -> bool:
    """Whether agy reports that it is signed in with an API key (GR12). agy reports no sign-in method as such over
    ACP. 1.5.25 (live smoke, 2026-12-07) answers ``session/new`` and ``session/resume`` with
    ``_meta.antigravity.tier`` = ``{"name": "Google AI …", "id": "g1-…-tier", "upgradeUri": …}`` on the subscription,
    and ``agentCapabilities._meta.antigravity.tier`` is ``true``. A tier (or an ``authMethod`` field) whose id or
    name names an API key counts; how a key sign-in reports itself is still a guess (none was recorded)."""
    for meta in metas:
        own = meta.get("antigravity") if isinstance(meta, dict) else None
        if isinstance(own, dict) and any(_names_api_key(own.get(key)) for key in _SIGN_IN_KEYS):
            return True
    return False

PermissionHandler = Callable[[dict], Optional[str]]  # request params -> "once" | "deny" | None (no answer)


@dataclass(frozen=True)
class Launch:
    """How a caller other than delegation starts ``agy acp`` (the epic-run ACP adapter): a wrapper
    around the argv (OS confinement), the child environment, and the MCP servers ``session/new``
    offers. Delegation passes none: plain argv, the scrubbed env and no MCP servers."""

    wrap: Callable[[list[str]], list[str]]
    child_env: Callable[[dict[str, str]], dict[str, str]]
    mcp_servers: tuple[dict, ...] = ()

    def argv(self, argv: list[str]) -> list[str]:
        return self.wrap(list(argv))

    def env(self, env: dict[str, str]) -> dict[str, str]:
        return self.child_env(dict(env))


def worker_env(owner_home: Optional[str]) -> dict[str, str]:
    """The ``agy acp`` child environment: the served profile's scrubbed env (no Hermes secrets, no
    provider credentials), minus Google/Gemini keys, with the delegated-child marker."""
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER, delegated_child_subprocess_env
    from tools.environments.local import served_profile_child_env
    env = served_profile_child_env(target_home=owner_home, inherit_credentials=False)
    for key in list(env):
        upper = key.upper()
        if upper in GOOGLE_KEY_STRIP or upper.startswith(GOOGLE_KEY_STRIP_PREFIXES):
            del env[key]
    env[DELEGATED_CHILD_ENV_MARKER] = "1"
    return delegated_child_subprocess_env(env)


def build_argv(path: str, settings: Any) -> list[str]:
    argv = [path, "acp"]
    if settings.sandbox:
        argv.append("--sandbox")
    for directory in settings.add_dirs:
        argv += ["--add-dir", str(directory)]
    if settings.agent:
        argv += ["--agent", settings.agent]
    return argv


# -- crash-orphan records ---------------------------------------------------------------------------

def _orphan_dir() -> Path:
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home()) / "cache" / "external-workers"


def write_orphan_record(pid: int, argv: list[str], owner_home: Optional[str]) -> Optional[Path]:
    try:
        import psutil
        create_time = psutil.Process(pid).create_time()
    except Exception:
        return None
    directory = _orphan_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(directory, 0o700)
    path = directory / f"antigravity-{pid}.json"
    path.write_text(json.dumps({"pid": pid, "create_time": create_time, "argv": argv,
                                "owner_home": owner_home}), encoding="utf-8")
    return path


def reap_orphan_records() -> list[int]:
    """Terminate recorded worker processes left by a crashed Hermes, only when pid, start time and
    the full argv all match the record. Returns the reaped pids; every record is removed."""
    directory = _orphan_dir()
    if not directory.is_dir():
        return []
    import psutil

    from agent.transports.process_tree import reap_snapshotted, snapshot_descendants
    reaped: list[int] = []
    for record_path in directory.glob("antigravity-*.json"):
        proc = None
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
            candidate = psutil.Process(int(record["pid"]))
            if (abs(candidate.create_time() - float(record["create_time"])) < 0.01
                    and candidate.cmdline() == list(record["argv"])):
                proc = candidate
        except Exception:
            proc = None
        if proc is not None:
            descendants = snapshot_descendants(proc.pid)
            with contextlib.suppress(Exception):
                proc.terminate()
                proc.wait(timeout=3)
            with contextlib.suppress(Exception):
                if proc.is_running():
                    proc.kill()
            reap_snapshotted(descendants)
            reaped.append(proc.pid)
        with contextlib.suppress(OSError):
            record_path.unlink()
    # A crashed Hermes also leaves its sessions' agy logs, which may hold prompt text.
    for log in (directory / "logs").glob("agy-acp-*.log"):
        with contextlib.suppress(OSError):
            if time.time() - log.stat().st_mtime > 3600:
                log.unlink()
    return reaped


# -- session ----------------------------------------------------------------------------------------

@dataclass
class TurnOutcome:
    status: str  # completed | interrupted | error | timeout
    stop_reason: Optional[str] = None
    forced_termination: bool = False
    error: Optional[str] = None
    stage: Optional[str] = None
    # Why an error turn failed: ``lost`` (the process or transport went away), ``rpc_error`` (agy answered the
    # prompt with a JSON-RPC error, kept in ``rpc_error``), ``refusal`` (stopReason refusal).
    kind: Optional[str] = None
    rpc_error: Optional[dict] = None
    usage: Optional[dict] = None  # the prompt result's token ``usage`` (ACP Usage), when agy reported it


@dataclass
class _OpenPermission:
    request: dict
    answer: list = field(default_factory=list)
    done: threading.Event = field(default_factory=threading.Event)


class AntigravitySession:
    """A live ``agy acp`` process holding one ACP session for one worker."""

    def __init__(self, settings: Any, executable: str, agent_version: Optional[str], *, cwd: str,
                 owner_home: Optional[str] = None, on_update: Optional[Callable[[dict], None]] = None,
                 on_permission: Optional[PermissionHandler] = None,
                 on_permission_cancel: Optional[Callable[[dict], None]] = None,
                 on_state: Optional[Callable[[str], None]] = None,
                 launch: Optional[Launch] = None, mcp_servers: tuple[dict, ...] = (),
                 require_subscription: bool = False, keep_on_cancel: bool = False,
                 require_default_mode: bool = False, keep_on_turn_error: bool = False) -> None:
        self.settings = settings
        # Route A (gemini-chat-routes): refuse an API-key sign-in (GR12); keep the session when agy honours a
        # cancel in time (GR5); run only in agy's ``default`` mode (GR6); keep the session when agy answers a
        # prompt with an error, for the caller to decide (a quota error keeps it, GR11). Threads keep today's
        # behaviour (all False).
        self.require_subscription = require_subscription
        self.keep_on_cancel = keep_on_cancel
        self.require_default_mode = require_default_mode
        self.keep_on_turn_error = keep_on_turn_error
        self.mode: Optional[str] = None
        self.resumed = False
        self.launch = launch
        self.mcp_servers = tuple(mcp_servers)  # delegation's: the surfaces bridge (a Launch names its own)
        self.executable = executable
        self.agent_version = agent_version
        self.cwd = cwd
        self.owner_home = owner_home
        self.on_update = on_update
        self.on_permission = on_permission
        self.on_permission_cancel = on_permission_cancel
        self.on_state = on_state
        self.client: Optional[AntigravityACPClient] = None
        self.protocol_version: Optional[int] = None
        self.agent_capabilities: dict = {}
        self.session_id: Optional[str] = None
        self.config_options: list[dict] = []
        self.legacy_models: list[dict] = []
        self.model: Optional[dict] = None
        self.effort: Optional[dict] = None
        self.state = "starting"
        self.terminal_reason: Optional[str] = None
        self.forced_termination = False
        self._prompted = False
        self._turn_lock = threading.Lock()
        self._record: Optional[Path] = None
        self._open_permissions: dict[Any, _OpenPermission] = {}
        self._tool_names: dict[str, str] = {}  # this turn's toolCallId -> agy's ``name`` (``mcp_hermes_<tool>``)
        self._active_pending: Any = None
        # Served-model record (agy's conversation store), its own log, and mid-session option changes.
        self.log_path: Optional[Path] = None
        self._log_offset = 0
        self._store_dirs: list[Path] = []
        self._step_mark = -1
        self._turns = 0
        self._turn_options: Optional[list[dict]] = None  # the last config_option_update in this turn
        self.last_turn: Optional[dict[str, Any]] = None
        self.turn_log_lines: list[str] = []  # capacity and retry lines agy logged during the last turn
        # agy 1.5.25 also reports the title it generated (``session_info_update``) and the context it holds
        # (``usage_update`` ``{used, size}``); the latest of each, for a chat to use (gemini-chat-routes GR5).
        self.title: Optional[str] = None
        self.context_usage: Optional[dict[str, int]] = None

    # -- state --------------------------------------------------------------------------------
    def _set_state(self, state: str) -> None:
        self.state = state
        if self.on_state:
            with contextlib.suppress(Exception):
                self.on_state(state)

    @property
    def accepting_steer(self) -> bool:
        return self.agent_version in VERIFIED_STEER_VERSIONS and self.state in ("active", "waiting")

    def provenance(self) -> dict[str, Any]:
        """Runtime identity for results, transcripts and roster rows (no secrets: ids and versions only)."""
        prov: dict[str, Any] = {
            "kind": "external", "agent": "antigravity", "agent_version": self.agent_version,
            "protocol_version": self.protocol_version, "acp_session_id": self.session_id,
        }
        if self.model is not None:
            prov["model"] = dict(self.model)
        if self.effort is not None:
            prov["effort"] = dict(self.effort)
        if self.terminal_reason:
            prov["terminal_reason"] = self.terminal_reason
        if self.forced_termination:
            prov["forced_termination"] = True
        return prov

    # -- startup ------------------------------------------------------------------------------
    def start(self, resume_session_id: Optional[str] = None) -> None:
        """Spawn ``agy acp``, ``initialize`` and ``session/new`` within the startup timeout. With
        ``resume_session_id`` (a verified agy only), ``session/resume`` is tried first; updates agy replays while
        resuming are dropped, never projected again. A refused resume falls back to ``session/new``."""
        argv = inner = build_argv(self.executable, self.settings)
        env = worker_env(self.owner_home)
        mcp_servers: list[dict] = list(self.mcp_servers)
        if self.launch is not None:
            argv, env, mcp_servers = self.launch.argv(argv), self.launch.env(env), list(self.launch.mcp_servers)
        else:
            # Delegation only: a sealed launch (the epic-run adapter) cannot write outside its own folders.
            with contextlib.suppress(OSError):
                self.log_path = served_store.log_path_for(_orphan_dir() / "logs", f"{os.getpid()}-{id(self):x}")
                argv = inner = argv + ["--log-file", str(self.log_path)]
        self._store_dirs = served_store.conversation_dirs(env)
        deadline = time.monotonic() + float(self.settings.startup_timeout_seconds)
        try:
            self.client = AntigravityACPClient(argv, env=env, cwd=self.cwd)
        except OSError as exc:
            self._fail("startup", f"Could not start Antigravity CLI ({self.executable} acp): {exc}.")
        # A wrapper (``sandbox-exec``) execs agy in place, so the live process's argv is ``inner``.
        self._record = write_orphan_record(self.client.pid, inner, self.owner_home)
        try:
            init = self._startup_request("initialize", {
                "protocolVersion": 1, "clientCapabilities": {},
                "clientInfo": {"name": "hermes-agent", "title": "Hermes Agent", "version": _hermes_version()},
            }, deadline)
            version = init.get("protocolVersion")
            if version not in SUPPORTED_PROTOCOL_VERSIONS:
                self._fail("handshake", (
                    f"Antigravity ACP handshake failed: server speaks protocol version {version!r}, Hermes "
                    f"supports {sorted(SUPPORTED_PROTOCOL_VERSIONS)}. Update Hermes or agy."))
            self.protocol_version = version
            self.agent_capabilities = init.get("agentCapabilities") or {}
            agent_info = init.get("agentInfo") or {}
            self.agent_version = str(agent_info.get("version") or self.agent_version or "") or None
            new = self._resume(resume_session_id, mcp_servers, deadline) if resume_session_id else None
            if new is None:
                new = self._startup_request("session/new", {"cwd": self.cwd, "mcpServers": mcp_servers}, deadline)
        except AntigravityACPError as exc:
            if exc.code == AUTH_REQUIRED_CODE and not isinstance(exc, AntigravityACPTransportError):
                self._fail("auth", f"Antigravity is not signed in (ACP error -32000: {exc.message}). {AUTH_FIX} "
                           "Hermes never signs in for you or uses other credentials.")
            self._fail("handshake", f"Antigravity ACP handshake failed: {exc}.{self._stderr_hint()}")
        self.session_id = str(new.get("sessionId") or "") or self.session_id or None
        if self.require_subscription and api_key_sign_in(new.get("_meta"), init.get("_meta"),
                                                         self.agent_capabilities.get("_meta")):
            self._fail("auth", f"{API_KEY_SIGN_IN}. Sign agy in with your Google account (run `agy` once on the "
                       "Mac); Hermes never uses an API key for this route.")
        if not self.session_id:
            self._fail("handshake", "Antigravity ACP handshake failed: session/new returned no sessionId.")
        self.config_options = list(new.get("configOptions") or [])
        legacy = new.get("models")
        self.legacy_models = list(legacy.get("availableModels") or []) if isinstance(legacy, dict) else []
        self._set_state("idle")

    def _resume(self, session_id: str, mcp_servers: list[dict], deadline: float) -> Optional[dict]:
        """``session/resume`` of ``session_id`` (None when agy cannot resume or refuses: start a new session)."""
        if "resume" not in (self.agent_capabilities.get("sessionCapabilities") or {}):
            return None
        try:
            result = self._startup_request("session/resume", {"sessionId": session_id, "cwd": self.cwd,
                                                              "mcpServers": mcp_servers}, deadline)
        except AntigravityACPError as exc:
            if exc.code == AUTH_REQUIRED_CODE and not isinstance(exc, AntigravityACPTransportError):
                raise
            return None
        if self.client is not None:  # what agy replayed while resuming is already in the transcript
            while self.client.take_notification() is not None:
                pass
        self.resumed = True
        return {**result, "sessionId": result.get("sessionId") or session_id}

    def _startup_request(self, method: str, params: dict, deadline: float) -> dict:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._fail("handshake", self._timeout_text(method), kind="startup_timeout")
        try:
            return self.client.request(method, params, timeout=remaining)  # type: ignore[union-attr]
        except TimeoutError:
            self._fail("handshake", self._timeout_text(method), kind="startup_timeout")

    def _timeout_text(self, method: str) -> str:
        return (f"Antigravity ACP handshake failed: no reply to {method} within the "
                f"{self.settings.startup_timeout_seconds:g}s startup timeout.{self._stderr_hint()}")

    def select(self, model: Requested, effort: Requested, *, reselect: bool = False) -> None:
        """Set and confirm the requested model and thinking level (before the first prompt only, unless
        ``reselect``: a chat that switched between Antigravity models keeps its session, GR3)."""
        if self._prompted and not reselect:
            raise AntigravityWorkerError("model_selection", (
                "Model and thinking level are fixed for the life of an Antigravity worker session; they can "
                "be chosen only before its first prompt. Start a new worker to use different values."))
        try:
            self.model, self.effort, self.config_options = select_options(
                self._request, self.session_id or "", self.config_options, model, effort,
                legacy_models=self.legacy_models)
            if self.require_default_mode:
                self.mode, self.config_options = ensure_default_mode(
                    self._request, self.session_id or "", self.config_options)
        except AntigravityWorkerError:
            self.close("selection_failed")
            raise

    def _request(self, method: str, params: dict) -> dict:
        return self.client.request(method, params, timeout=float(self.settings.startup_timeout_seconds))  # type: ignore[union-attr]

    def _fail(self, stage: str, message: str, *, kind: Optional[str] = None) -> NoReturn:
        self.close(f"{stage}_failed")
        raise AntigravityWorkerError(stage, message, kind=kind)

    def _stderr_hint(self) -> str:
        if self.client is None:
            return ""
        from agent.redact import redact_sensitive_text
        tail = " | ".join(self.client.stderr_tail(5))
        return f" agy stderr: {redact_sensitive_text(tail)[:400]}" if tail else ""

    # -- turns --------------------------------------------------------------------------------
    def prompt(self, text: str, *, interrupted: Callable[[], bool] = lambda: False,
               timeout: Optional[float] = None) -> TurnOutcome:
        """Send one ``session/prompt`` and pump its updates and permission requests until it ends."""
        if self.client is None or self.state == "terminal":
            raise AntigravityWorkerError("turn", "Antigravity worker session ended; it cannot take another prompt.")
        with self._turn_lock:
            self._prompted = True
            self._set_state("active")
            self.last_turn = None
            self._tool_names = {}
            self._turn_options = None  # reports before this turn (the selection's echo) are not switches
            started = time.time()
            try:
                pending = self.client.send_request("session/prompt", {
                    "sessionId": self.session_id, "prompt": [{"type": "text", "text": text}]})
            except AntigravityACPTransportError as exc:
                return self._turn_failure("turn", f"Antigravity ACP transport lost while sending the prompt: {exc}",
                                          kind="lost")
            self._active_pending = pending
            try:
                outcome = self._pump(pending, interrupted, timeout)
            finally:
                self._active_pending = None
            with contextlib.suppress(Exception):  # a display record must never break the turn
                self._record_turn(outcome, started)
            if outcome.status == "completed" or outcome.kind == "refusal":  # agy ended the turn; the session is good
                self._set_state("idle")
            return outcome

    def _record_turn(self, outcome: TurnOutcome, started: float) -> None:
        """``last_turn``: the requested model, what agy's store says answered this turn, and warnings."""
        self._turns += 1
        model = (self.model or {}).get("value")
        effort = (self.effort or {}).get("value")
        store = served_store.find_store(self.session_id, self._store_dirs)
        turn = served_store.TurnModels()
        if store is not None:
            turn, self._step_mark = served_store.read_turn(store, self._step_mark)
        logged, self._log_offset = served_store.scan_log(self.log_path, self._log_offset)
        self.turn_log_lines = list(logged)
        mismatch = served_store.mismatch(turn.served, turn.label, model, effort)
        warnings = self._option_switches() + ([OUTPUT_LIMIT_WARNING] if outcome.stop_reason == "max_tokens" else []) \
            + logged
        if mismatch:
            warnings.insert(0, f"agy records {turn.label or ', '.join(turn.served)} for this turn, not "
                               f"{model}{f' ({effort})' if effort else ''}")
        requested = (self.model or {}).get("requested") or model or "antigravity default"
        self.last_turn = {
            "run_id": f"acp:{self.session_id}:{self._turns}", "cli": "agy acp", "requested": requested,
            "served": turn.served or None, "mismatch": mismatch,
            **({"served_label": turn.label} if turn.label else {}),
            **({"source": "conversation_db"} if turn.served else {}),
            "ok": outcome.status == "completed", "started_at": round(started, 3),
            "duration_seconds": round(time.time() - started, 1),
            **({"warnings": warnings} if warnings else {}),
        }

    def _on_config_update(self, update: dict) -> None:
        """agy reported its options (``config_option_update``; ``models.currentModelId`` never moves). It also
        echoes Hermes's own selection, passing through the new model's default level on the way, so only the
        turn's last report counts (:meth:`_option_switches`)."""
        options = update.get("configOptions")
        if isinstance(options, list):
            self.config_options = list(options)
            self._turn_options = self.config_options

    def _on_session_report(self, update: dict) -> None:
        """agy's own title (``session_info_update``; a null title leaves the last one) and its context in use
        (``usage_update``; both counts must be whole numbers, ``size`` above zero)."""
        if update.get("sessionUpdate") == "session_info_update":
            title = update.get("title")
            if isinstance(title, str) and title.strip():
                self.title = title.strip()
            return
        used, size = update.get("used"), update.get("size")
        if all(isinstance(v, int) and not isinstance(v, bool) for v in (used, size)) and size > 0 and used >= 0:
            self.context_usage = {"used": used, "size": size}

    def _option_switches(self) -> list[str]:
        """A model or thinking level that ended this turn different from the confirmed one (e.g. a fallback)."""
        options, self._turn_options = self._turn_options, None
        if options is None:
            return []
        from agent.transports.antigravity_acp_options import find_option
        switches = []
        for category, held, label in ((MODEL_CATEGORY, self.model, "model"),
                                      (EFFORT_CATEGORY, self.effort, "thinking level")):
            option = find_option(options, category)
            new, old = (option.get("currentValue") if option else None), (held or {}).get("value")
            if new and old and new != old:
                switches.append(f"Antigravity switched the {label} from {old} to {new}")
        return switches

    def steer(self, text: str) -> None:
        """A concurrent ``session/prompt`` into the running turn (verified versions only)."""
        if not self.accepting_steer or self.client is None:
            raise AntigravityWorkerError("turn", (
                f"Steering is not verified for Antigravity CLI {self.agent_version}; send a follow-up after "
                "this turn ends instead."))
        self.client.send_request("session/prompt", {
            "sessionId": self.session_id, "prompt": [{"type": "text", "text": text}]})

    def _pump(self, pending: Any, interrupted: Callable[[], bool], timeout: Optional[float]) -> TurnOutcome:
        client = self.client
        assert client is not None
        deadline = None if not timeout else time.monotonic() + float(timeout)
        while True:
            self._drain(client)
            try:
                result = pending.poll(timeout=0.05)
            except AntigravityACPTransportError:
                self._drain(client)
                return self._turn_failure("turn", self._lost_text(client), kind="lost")
            except AntigravityACPError as exc:
                rpc = {"code": exc.code, "message": exc.message, "data": exc.data}
                if self.keep_on_turn_error and client.is_alive():  # the turn ended; the session is still good
                    self._drain(client)
                    self._set_state("idle")
                    return TurnOutcome("error", error=f"Antigravity turn failed: {exc}.", stage="turn",
                                       kind="rpc_error", rpc_error=rpc)
                return self._turn_failure("turn", f"Antigravity turn failed: {exc}.", kind="rpc_error", rpc_error=rpc)
            if result is not None:
                self._drain(client)
                return self._finish_turn(result)
            if interrupted():
                return self.cancel()
            if deadline is not None and time.monotonic() > deadline:
                outcome = self.cancel()
                return TurnOutcome("timeout", outcome.stop_reason, outcome.forced_termination, (
                    f"Antigravity turn exceeded the {timeout:g}s turn timeout and was cancelled."), "turn")
            if not client.is_alive():
                self._drain(client)
                return self._turn_failure("turn", self._lost_text(client), kind="lost")

    def _finish_turn(self, result: dict) -> TurnOutcome:
        stop = result.get("stopReason")
        usage = dict(result["usage"]) if isinstance(result.get("usage"), dict) else None
        if stop == "cancelled":
            return TurnOutcome("interrupted", stop, usage=usage)
        if stop in ("refusal",):
            return TurnOutcome("error", stop, error=f"{REFUSAL_TEXT} (stopReason: refusal).", stage="turn",
                               kind="refusal", usage=usage)
        return TurnOutcome("completed", stop, usage=usage)  # end_turn; max_tokens completes with OUTPUT_LIMIT_WARNING

    def _lost_text(self, client: AntigravityACPClient) -> str:
        return (f"Antigravity worker process ended during the turn (exit code {client.returncode()}); "
                f"the ACP transport was lost.{self._stderr_hint()} No replacement worker was started.")

    def _turn_failure(self, stage: str, message: str, *, kind: Optional[str] = None,
                      rpc_error: Optional[dict] = None) -> TurnOutcome:
        self.close(f"{stage}_error")
        return TurnOutcome("error", error=message, stage=stage, kind=kind, rpc_error=rpc_error)

    def _drain(self, client: AntigravityACPClient) -> None:
        self._drain_updates(client)
        while (req := client.take_agent_request()) is not None:
            self._drain_updates(client)  # agy's tool_call read before this request names the call it asks about
            self._on_agent_request(client, req)
        for rid, open_perm in list(self._open_permissions.items()):
            if open_perm.done.is_set():
                self._open_permissions.pop(rid, None)
                client.respond(rid, {"outcome": _permission_outcome(open_perm.request, open_perm.answer[0])})
                if not self._open_permissions and self.state == "waiting":
                    self._set_state("active")

    def _on_agent_request(self, client: AntigravityACPClient, req: dict) -> None:
        if req.get("method") != "session/request_permission":
            client.respond_error(req.get("id"), -32601, "Method not supported by Hermes")
            return
        params = self._named(req.get("params") or {})
        open_perm = _OpenPermission(params)
        self._open_permissions[req.get("id")] = open_perm
        self._set_state("waiting")

        def ask() -> None:
            try:
                answer = self.on_permission(params) if self.on_permission else None
            except Exception:
                answer = None
            open_perm.answer.append(answer)
            open_perm.done.set()
        threading.Thread(target=ask, daemon=True, name="agy-acp-permission").start()

    def _named(self, params: dict) -> dict:
        """A permission request whose ``toolCall`` has no ``name`` gets the one agy's own tool_call reported for the
        same toolCallId (agy 1.5.25 names an MCP call ``mcp_<server>_<tool>`` there); a shallow copy."""
        tool = params.get("toolCall")
        if not isinstance(tool, dict) or tool.get("name") or not tool.get("toolCallId"):
            return params
        name = self._tool_names.get(str(tool["toolCallId"]))
        return {**params, "toolCall": {**tool, "name": name}} if name else params

    # -- cancel / close -----------------------------------------------------------------------
    def cancel(self) -> TurnOutcome:
        """``session/cancel``, withdraw open permissions, wait up to the cancel timeout for the turn to
        end, else terminate the process tree. The turn ends ``interrupted`` either way."""
        client = self.client
        if client is None:
            return TurnOutcome("interrupted", forced_termination=False)
        for rid, open_perm in list(self._open_permissions.items()):
            self._open_permissions.pop(rid, None)
            with contextlib.suppress(AntigravityACPError):
                client.respond(rid, {"outcome": {"outcome": "cancelled"}})
            if self.on_permission_cancel:
                with contextlib.suppress(Exception):
                    self.on_permission_cancel(open_perm.request)
        with contextlib.suppress(AntigravityACPError):
            client.notify("session/cancel", {"sessionId": self.session_id})
        deadline = time.monotonic() + float(self.settings.cancel_timeout_seconds)
        pending = self._active_pending
        while pending is not None and time.monotonic() < deadline and client.is_alive():
            self._drain_updates(client)
            try:
                result = pending.poll(timeout=0.05)
            except AntigravityACPError:
                break
            if result is not None:
                if self.keep_on_cancel and client.is_alive():  # agy ended the turn in time: the session stays
                    self._drain_updates(client)
                    self._set_state("idle")
                    return TurnOutcome("interrupted", result.get("stopReason"))
                self.close("interrupted")
                return TurnOutcome("interrupted", result.get("stopReason"))
        if pending is None or not client.is_alive():
            self.close("interrupted")
            return TurnOutcome("interrupted")
        self.forced_termination = True
        self.close("interrupted")
        return TurnOutcome("interrupted", None, True, "Antigravity did not end the turn within the "
                           f"{self.settings.cancel_timeout_seconds:g}s cancel timeout; the process was terminated.")

    def _drain_updates(self, client: AntigravityACPClient) -> None:
        while (note := client.take_notification()) is not None:
            if note.get("method") != "session/update":
                continue
            update = (note.get("params") or {}).get("update") or {}
            kind = update.get("sessionUpdate")
            if kind == "config_option_update":
                with contextlib.suppress(Exception):
                    self._on_config_update(update)
            elif kind in ("session_info_update", "usage_update"):
                self._on_session_report(update)
            elif kind in ("tool_call", "tool_call_update") and isinstance(update.get("name"), str) \
                    and update.get("toolCallId"):
                self._tool_names[str(update["toolCallId"])] = update["name"]
            if self.on_update:
                with contextlib.suppress(Exception):
                    self.on_update(update)

    def close(self, reason: str = "closed") -> bool:
        """Close the ACP session and tear the process tree down (idempotent). True when forced."""
        if self.state == "terminal":
            return self.forced_termination
        self.terminal_reason = self.terminal_reason or reason
        client = self.client
        if client is not None:
            if client.is_alive() and self.session_id and "close" in (
                    self.agent_capabilities.get("sessionCapabilities") or {}):
                with contextlib.suppress(Exception):
                    client.request("session/close", {"sessionId": self.session_id}, timeout=2.0)
            forced = client.terminate(grace=2.0)
            self.forced_termination = self.forced_termination or forced
        if self._record is not None:
            with contextlib.suppress(OSError):
                self._record.unlink()
        if self.log_path is not None:  # agy's log may hold prompt text: it lives only as long as the session
            with contextlib.suppress(OSError):
                self.log_path.unlink()
        self._set_state("terminal")
        return self.forced_termination


def _permission_outcome(request: dict, answer: Optional[str]) -> dict:
    """``once`` → the server's ``allow_once`` option; anything else → ``reject_once``. ``allow_always`` /
    ``reject_always`` are never selected. No identifiable one-time option → ``cancelled``."""
    kind = "allow_once" if answer == "once" else "reject_once"
    for option in request.get("options") or []:
        if isinstance(option, dict) and option.get("kind") == kind and option.get("optionId"):
            return {"outcome": "selected", "optionId": option["optionId"]}
    return {"outcome": "cancelled"}


def _hermes_version() -> str:
    try:
        from hermes_cli import __version__
        return str(__version__)
    except Exception:
        return "unknown"
