#!/usr/bin/env python3
"""Check and run a named model headless through its own CLI (claude, codex).

    model_cli.py probe claude:claude-opus-5-5 codex:gpt-5.5
    model_cli.py run --cli claude --model claude-sonnet-5-5 --prompt-file p.txt --out /abs/card.html \
        [--web] [--expect-name "Claude Sonnet 5.5"] [--skip-probe] [--timeout 480]

Both print one JSON object. ``probe`` reports, per model, whether this machine can reach it on a
subscription route and why not. ``run`` probes first, runs the model with a tested command (the model
saves with its own file tool; shell is off where the CLI allows it), then checks that a NEW file exists
(an earlier one is moved to ``<out>.prev`` first), which model actually served it, and with
``--expect-name`` whether the file names that model. The served model comes from each CLI's own record:
claude's ``modelUsage``, the ``response.model`` of Codex's server replies (read from its WebSocket trace on
stderr, which is then dropped from the log because it holds the prompt). ``served`` is null when the record is missing; ``mismatch`` is true when
the record names another model. The report carries ``kind: "model_cli.run"`` so a harness can find it. It never swaps in another model: an unreachable one
is reported, not replaced. The CLI runs in its own process group under a lock on ``<out>``, and stopping
the helper stops the CLI, so a killed run leaves no orphan writing the file. Stdlib only.

Google models never run here: Hermes reaches Antigravity only through its ACP worker
(``delegate_task`` with ``worker_runtime="antigravity"``), which records the served model itself. ``agy``
and ``gemini`` targets probe as unreachable with that pointer.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Optional

EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh)$")
# Keys that would move a CLI off its subscription login onto metered API billing.
API_KEY_ENV = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
               "GOOGLE_APPLICATION_CREDENTIALS")
PROBE_PROMPT = "Reply with exactly OK. Do not use any tools or read any files."
# Under the terminal tool's 600 s foreground cap, with 60 s of slack for startup and checks.
DEFAULT_TIMEOUT = 480
NAME_NOTE = "\n\nRefer to yourself as {name}."
SAVE_NOTE = "\n\nSave the result to {out}."
NO_SHELL_NOTE = ("\n\nSave the result with your file-writing tool to {out}. Shell commands are not "
                 "available in this run, so do not try them.")

REPORT_KIND = "model_cli.run"
# Codex's --json events never name the model; its server's replies do. This target logs each WebSocket frame
# on stderr (no auth headers; the frames hold the prompt, so the log keeps none of them).
CODEX_TRACE_ENV = {"RUST_LOG": "tungstenite::protocol=trace"}
CODEX_TRACE_LINE = "tungstenite::protocol"
# Models a CLI runs for itself next to the requested one: listed as ``aux``, never as served.
CODEX_AUX = {"codex-auto-review"}
ANTIGRAVITY_ROUTE = ("Google models run through Hermes's Antigravity ACP worker, not this helper: call "
                     "delegate_task with worker_runtime=\"antigravity\" and worker_model set to the model")
RUNNABLE = ("claude", "codex")

Runner = Callable[..., subprocess.CompletedProcess]


def _env(extra: Optional[dict] = None) -> dict:
    return {**{k: v for k, v in os.environ.items() if k not in API_KEY_ENV}, **(extra or {})}


_ACTIVE: dict[str, Any] = {"proc": None}


def _kill_group(proc: subprocess.Popen) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)


def _group_run(cmd: list[str], *, input: str = "", cwd: Optional[str] = None, env: Optional[dict] = None,
               timeout: Optional[float] = None, **_: Any) -> subprocess.CompletedProcess:
    """``subprocess.run`` with the CLI in its own process group, so a timeout or a stopped helper ends the
    CLI and everything it started, not just the direct child."""
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=cwd, env=env, text=True, start_new_session=True)
    _ACTIVE["proc"] = proc
    try:
        out, err = proc.communicate(input, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        with suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=5)
        raise
    finally:
        _ACTIVE["proc"] = None
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _on_stop(signum: int, _frame: Any) -> None:
    proc = _ACTIVE.get("proc")
    if proc is not None:
        _kill_group(proc)
    raise SystemExit(128 + signum)


def _run(cmd: list[str], *, stdin: str = "", cwd: Optional[str] = None, timeout: float = 120,
         runner: Runner = _group_run, env: Optional[dict] = None) -> subprocess.CompletedProcess:
    try:
        return runner(cmd, input=stdin, cwd=cwd, env=_env(env), capture_output=True, text=True,
                      timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]}: not installed")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timed out after {int(timeout)} s")


def _json(text: str) -> dict:
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _tail(text: str, n: int = 300) -> str:
    return " ".join((text or "").split())[-n:]


# --- probe ------------------------------------------------------------------------------------------

def probe_claude(model: str, runner: Runner = _group_run) -> dict:
    proc = _run(["claude", "-p", "--model", model, "--output-format", "json"], stdin=PROBE_PROMPT,
                timeout=120, runner=runner)
    data = _json(proc.stdout)
    served = list(data.get("modelUsage") or {})
    if proc.returncode or data.get("is_error") or not served:
        return {"reachable": False, "reason": _tail(data.get("result") or proc.stderr or proc.stdout)}
    if model not in served:
        return {"reachable": False, "served": served, "reason": f"claude served {served}, not {model}"}
    return {"reachable": True, "served": served}


def probe_codex(model: str, runner: Runner = _group_run,
                cache: Path = Path.home() / ".codex" / "models_cache.json") -> dict:
    """The account's model list is Codex's own cache, so no model call is needed."""
    try:
        slugs = [m.get("slug") for m in json.loads(cache.read_text()).get("models", [])]
    except (OSError, ValueError, AttributeError):
        return {"reachable": False, "reason": f"no Codex model list at {cache}; run codex once to sign in"}
    if model in slugs:
        return {"reachable": True}
    return {"reachable": False, "available": slugs,
            "reason": f"this Codex account does not offer {model}"}


def probe_agy(model: str, runner: Runner = _group_run) -> dict:
    """Antigravity runs only as a Hermes ACP worker: the bare ``agy --print`` route is gone."""
    return {"reachable": False, "reason": ANTIGRAVITY_ROUTE}


def probe_gemini(model: str, runner: Runner = _group_run) -> dict:
    """The Gemini CLI on a personal login needs a Cloud project, which can bill: never a free route."""
    return {"reachable": False,
            "reason": "the Gemini CLI needs a Google Cloud project (GOOGLE_CLOUD_PROJECT), which can bill. "
                      + ANTIGRAVITY_ROUTE}


PROBES: dict[str, Callable[..., dict]] = {
    "claude": probe_claude, "codex": probe_codex, "agy": probe_agy, "gemini": probe_gemini,
}


def probe(cli: str, model: str, runner: Runner = _group_run) -> dict:
    fn = PROBES.get(cli)
    result = fn(model, runner) if fn else {"reachable": False, "reason": f"unknown CLI {cli}"}
    return {"cli": cli, "model": model, **result}


# --- run --------------------------------------------------------------------------------------------

def claude_cmd(model: str, out: Path, web: bool) -> list[str]:
    tools = "Write,Edit,Read" + (",WebSearch,WebFetch" if web else "")
    # The prompt goes on stdin: --allowedTools takes several values and would swallow it.
    return ["claude", "-p", "--model", model, "--output-format", "json", "--permission-mode",
            "acceptEdits", "--allowedTools", tools, "--add-dir", str(out.parent)]


def codex_cmd(model: str, out: Path, web: bool) -> list[str]:
    return ["codex", "exec", "-m", model, "--skip-git-repo-check", "--ephemeral", "-s", "workspace-write",
            "-C", str(out.parent), "--json"]


def name_hint(model: str) -> str:
    """The model's name as prose writes it, normalized: ``claude-opus-5-5`` -> ``opus 5 5``."""
    base = EFFORT_SUFFIX.sub("", model.lower())
    base = re.sub(r"^(claude|openai|google)[-_\s]", "", base)
    return " ".join(re.split(r"[-_.\s]+", base))


def names_model(text: str, model: str) -> bool:
    flat = " ".join(re.split(r"[-_.\s]+", text.lower()))
    return name_hint(model) in flat


def _served_claude(model: str, stdout: str) -> dict:
    """``modelUsage`` keys come from the API's replies. Claude Code also runs a small model for its own chores
    (titles, summaries): a Haiku key is ``aux`` unless Haiku was requested."""
    keys = list(_json(stdout).get("modelUsage") or {})
    if not keys:
        return {}
    aux = [k for k in keys if "haiku" in k and "haiku" not in model]
    served = [k for k in keys if k not in aux] or keys
    return {"served": served, "aux": aux, "source": "model_usage"}


def _served_codex(stderr: str) -> dict:
    """``response.model`` from the server's ``response.completed`` frames (``response.created`` when no
    completed frame was logged), in order, without Codex's own review model."""
    found: dict[str, list[str]] = {"response.completed": [], "response.created": []}
    for line in (stderr or "").splitlines():
        at = line.find("Received message ")
        if at < 0 or '"response.c' not in line:
            continue
        frame = _json(line[at + len("Received message "):])
        kind, response = frame.get("type"), frame.get("response")
        if kind in found and isinstance(response, dict) and isinstance(response.get("model"), str):
            if response["model"] not in found[kind]:
                found[kind].append(response["model"])
    models = found["response.completed"] or found["response.created"]
    if not models:
        return {}
    served = [m for m in models if m not in CODEX_AUX]
    return {"served": served or None, "aux": [m for m in models if m in CODEX_AUX], "source": "api_response"}


def _mismatch(cli: str, requested: str, served: Optional[list[str]], label: Optional[str] = None) -> Optional[bool]:
    """True when the record names a model other than the requested one; None when there is no record."""
    if not served:
        return None
    if cli == "claude":
        return not any(m == requested or m.startswith(requested + "-") for m in served)
    return any(m != requested for m in served)


def _served(cli: str, model: str, proc: subprocess.CompletedProcess) -> dict:
    """``{served, aux?, label?, source}`` from the CLI's own record of the run; ``{}`` when it has none."""
    if cli == "claude":
        return _served_claude(model, proc.stdout)
    if cli == "codex":
        return _served_codex(proc.stderr)
    return {}


def _log_stderr(cli: str, stderr: str) -> str:
    """Codex's frame trace holds the whole prompt and every reply: keep only its other lines."""
    if cli != "codex":
        return stderr
    kept = [line for line in (stderr or "").splitlines() if CODEX_TRACE_LINE not in line]
    return "\n".join(kept) + ("\n" if kept else "")


def _lock(out: Path) -> Optional[str]:
    """Take ``<out>.lock`` for this process; the reason it is held when another live run owns it."""
    lock = out.with_name(out.name + ".lock")
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                pid = int(lock.read_text().strip() or 0)
                os.kill(pid, 0)
            except (ValueError, ProcessLookupError, OSError):
                lock.unlink(missing_ok=True)  # stale: its owner is gone
                continue
            return f"another run (pid {pid}) is writing {out}"
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()))
        return None
    return f"could not lock {out}"


def _unlock(out: Path) -> None:
    out.with_name(out.name + ".lock").unlink(missing_ok=True)


def _command(cli: str, model: str, out: Path, web: bool, prompt: str) -> tuple[list[str], str]:
    return (claude_cmd if cli == "claude" else codex_cmd)(model, out, web), prompt


def run(cli: str, model: str, prompt: str, out: Path, *, web: bool = False, timeout: int = DEFAULT_TIMEOUT,
        expect_name: Optional[str] = None, probe_first: bool = True,
        runner: Runner = _group_run) -> dict:
    report: dict[str, Any] = {"kind": REPORT_KIND, "run_id": uuid.uuid4().hex[:12], "cli": cli,
                              "requested": model, "out": str(out)}
    if cli not in RUNNABLE:
        return {**report, "ok": False, "reason": probe(cli, model, runner).get("reason")}
    if probe_first:
        checked = probe(cli, model, runner)
        if not checked.get("reachable"):
            return {**report, "ok": False, "reason": checked.get("reason"), "probe": checked}
    out.parent.mkdir(parents=True, exist_ok=True)
    held = _lock(out)
    if held:
        return {**report, "ok": False, "reason": held}
    try:
        if out.exists():  # a leftover must not pass as this run's output
            previous = out.with_name(out.name + ".prev")
            out.replace(previous)
            report["previous"] = str(previous)
        full = prompt + (SAVE_NOTE if cli == "codex" else NO_SHELL_NOTE).format(out=out)
        if expect_name:
            full += NAME_NOTE.format(name=expect_name)
        cmd, stdin = _command(cli, model, out, web, full)
        started = time.time()
        proc = _run(cmd, stdin=stdin, cwd=str(out.parent), timeout=timeout + 60, runner=runner,
                    env=CODEX_TRACE_ENV if cli == "codex" else None)
        report["started_at"], report["duration_seconds"] = round(started, 3), round(time.time() - started, 1)
        log = out.with_name(out.name + ".run.log")
        log.write_text(f"$ {' '.join(cmd)}\n--- stdout\n{proc.stdout}\n"
                       f"--- stderr\n{_log_stderr(cli, proc.stderr)}\n")
    finally:
        _unlock(out)
    record = _served(cli, model, proc)
    served = record.get("served")
    mismatch = _mismatch(cli, model, served, record.get("label"))
    warnings = []
    if mismatch:
        who = f"{served} ({record['label']})" if record.get("label") else f"{served}"
        warnings.append(f"{cli} records that {who} served this run, not {model}")
    exists = out.is_file()
    text = out.read_text(errors="replace") if exists else ""
    named: dict[str, Any] = {}
    if expect_name and exists:
        named["names_model"] = names_model(text, expect_name)
        if not named["names_model"]:
            warnings.append(f"the file never names {expect_name}; it may describe another model")
    ok = proc.returncode == 0 and exists
    failure = {} if ok else {"reason": "no file written" if proc.returncode == 0 else _tail(proc.stderr or proc.stdout)}
    served_fields = {"served": served, "served_label": record.get("label"), "served_source": record.get("source"),
                     "served_reported": served is not None, "mismatch": mismatch,
                     **({"aux": record["aux"]} if record.get("aux") else {}),
                     **({"configured": record["configured"]} if record.get("configured") else {})}
    return {**report, "ok": ok, "exit": proc.returncode, **served_fields,
            "bytes": len(text.encode()) if exists else 0, **named, "warnings": warnings, "log": str(log),
            **failure}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("probe", help="check models are reachable: cli:model ...")
    p.add_argument("targets", nargs="+")
    r = sub.add_parser("run", help="run one model and check its output file")
    r.add_argument("--cli", required=True, choices=sorted(PROBES))
    r.add_argument("--model", required=True)
    r.add_argument("--prompt-file", required=True, type=Path)
    r.add_argument("--out", required=True, type=Path, help="absolute path the model must write")
    r.add_argument("--web", action="store_true", help="allow web search and page reads")
    r.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="seconds for the model run")
    r.add_argument("--expect-name", help="the model's display name; warn when the file never names it")
    r.add_argument("--skip-probe", action="store_true", help="the caller already probed this model")
    args = parser.parse_args(argv)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _on_stop)
    if args.action == "probe":
        results = [probe(*t.split(":", 1)) if ":" in t else
                   {"target": t, "reachable": False, "reason": "write targets as cli:model"} for t in args.targets]
        print(json.dumps({"results": results}, indent=2))
        return 0 if all(x.get("reachable") for x in results) else 1
    report = run(args.cli, args.model, args.prompt_file.read_text(), args.out.resolve(), web=args.web,
                 timeout=args.timeout, expect_name=args.expect_name, probe_first=not args.skip_probe)
    print(json.dumps(report, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
