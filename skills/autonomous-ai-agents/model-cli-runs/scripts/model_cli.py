#!/usr/bin/env python3
"""Check and run a named model headless through its own CLI (claude, codex, agy, gemini).

    model_cli.py probe claude:claude-opus-5-5 agy:gemini-4-hydrogen-medium codex:gpt-5.5
    model_cli.py run --cli claude --model claude-sonnet-5-5 --prompt-file p.txt --out /abs/card.html [--web]

Both print one JSON object. ``probe`` reports, per model, whether this machine can reach it on a
subscription route and why not. ``run`` probes first, runs the model with a tested command (the model
saves with its own file tool; shell is off where the CLI allows it), then checks that the file exists,
which model the CLI says served it, and whether the file names the requested model. It never swaps in
another model: an unreachable one is reported, not replaced. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Optional

EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh)$")
# Keys that would move a CLI off its subscription login onto metered API billing.
API_KEY_ENV = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
               "GOOGLE_APPLICATION_CREDENTIALS")
PROBE_PROMPT = "Reply with exactly OK. Do not use any tools or read any files."
SAVE_NOTE = "\n\nSave the result to {out}."
NO_SHELL_NOTE = ("\n\nSave the result with your file-writing tool to {out}. Shell commands are not "
                 "available in this run, so do not try them.")

Runner = Callable[..., subprocess.CompletedProcess]


def _env() -> dict:
    return {k: v for k, v in os.environ.items() if k not in API_KEY_ENV}


def _run(cmd: list[str], *, stdin: str = "", cwd: Optional[str] = None, timeout: float = 120,
         runner: Runner = subprocess.run) -> subprocess.CompletedProcess:
    try:
        return runner(cmd, input=stdin, cwd=cwd, env=_env(), capture_output=True, text=True,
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

def probe_claude(model: str, runner: Runner = subprocess.run) -> dict:
    proc = _run(["claude", "-p", "--model", model, "--output-format", "json"], stdin=PROBE_PROMPT,
                timeout=120, runner=runner)
    data = _json(proc.stdout)
    served = list(data.get("modelUsage") or {})
    if proc.returncode or data.get("is_error") or not served:
        return {"reachable": False, "reason": _tail(data.get("result") or proc.stderr or proc.stdout)}
    if model not in served:
        return {"reachable": False, "served": served, "reason": f"claude served {served}, not {model}"}
    return {"reachable": True, "served": served}


def probe_codex(model: str, runner: Runner = subprocess.run,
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


def _agy_models(runner: Runner) -> tuple[dict, str]:
    proc = _run(["agy", "models"], timeout=90, runner=runner)
    found = {}
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[0].strip() and " " not in parts[0].strip():
            found[parts[0].strip()] = parts[1].strip()
    return found, (proc.stderr if proc.returncode else "")


def probe_agy(model: str, runner: Runner = subprocess.run) -> dict:
    models, err = _agy_models(runner)
    if not models:
        return {"reachable": False, "reason": _tail(err) or "agy listed no models; sign in with agy"}
    if model in models:
        return {"reachable": True, "display": models[model]}
    close = sorted(m for m in models if m.startswith(model))
    reason = (f"agy has no {model}; pick one of {close}" if close
              else f"agy has no {model}; it offers {sorted(models)}")
    return {"reachable": False, "candidates": close, "reason": reason}


def probe_gemini(model: str, runner: Runner = subprocess.run) -> dict:
    """The Gemini CLI on a personal login needs a Cloud project, which can bill: never a free route."""
    return {"reachable": False,
            "reason": "the Gemini CLI needs a Google Cloud project (GOOGLE_CLOUD_PROJECT), which can bill; "
                      "use agy for Google models"}


PROBES: dict[str, Callable[..., dict]] = {
    "claude": probe_claude, "codex": probe_codex, "agy": probe_agy, "gemini": probe_gemini,
}


def probe(cli: str, model: str, runner: Runner = subprocess.run) -> dict:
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


def agy_cmd(model: str, out: Path, web: bool, timeout: int = 600) -> list[str]:
    allow = [f"write_file({out.parent}/**)", f"read_file({out.parent}/**)"]
    if web:
        allow += ["read_url(*)", "search_web(*)"]
    # accept-edits denies shell in print mode: the prompt says so, or the model tries and stops.
    settings = {"useG1Credits": False, "permissions": {"allow": allow}}
    return ["agy", "--mode", "accept-edits", "--add-dir", str(out.parent), "--settings",
            json.dumps(settings), "--model", model, "--output-format", "json",
            "--print-timeout", f"{timeout}s", "--print"]


def name_hint(model: str) -> str:
    """The model's name as prose writes it, normalized: ``claude-opus-5-5`` -> ``opus 5 5``."""
    base = EFFORT_SUFFIX.sub("", model.lower())
    base = re.sub(r"^(claude|openai|google)[-_]", "", base)
    return " ".join(re.split(r"[-_.\s]+", base))


def names_model(text: str, model: str) -> bool:
    flat = " ".join(re.split(r"[-_.\s]+", text.lower()))
    return name_hint(model) in flat


def _served(cli: str, model: str, stdout: str) -> tuple[list[str], bool]:
    if cli == "claude":
        return list(_json(stdout).get("modelUsage") or {}), True
    return [model], False  # codex and agy do not report it; codex refuses a model it cannot serve


def run(cli: str, model: str, prompt: str, out: Path, *, web: bool = False, timeout: int = 900,
        runner: Runner = subprocess.run) -> dict:
    report: dict[str, Any] = {"cli": cli, "requested": model, "out": str(out)}
    checked = probe(cli, model, runner)
    if not checked.get("reachable"):
        return {**report, "ok": False, "reason": checked.get("reason"), "probe": checked}
    out.parent.mkdir(parents=True, exist_ok=True)
    full = prompt + (SAVE_NOTE if cli == "codex" else NO_SHELL_NOTE).format(out=out)
    if cli == "claude":
        cmd, stdin = claude_cmd(model, out, web), full
    elif cli == "codex":
        cmd, stdin = codex_cmd(model, out, web), full
    else:
        cmd, stdin = agy_cmd(model, out, web, timeout) + [full], ""
    proc = _run(cmd, stdin=stdin, cwd=str(out.parent), timeout=timeout + 60, runner=runner)
    log = out.with_suffix(out.suffix + ".run.log")
    log.write_text(f"$ {' '.join(cmd[:-1] if cli == 'agy' else cmd)}\n--- stdout\n{proc.stdout}\n"
                   f"--- stderr\n{proc.stderr}\n")
    served, reported = _served(cli, model, proc.stdout)
    warnings = []
    if reported and model not in served:
        warnings.append(f"the CLI reports {served} served this run, not {model}")
    exists = out.is_file()
    text = out.read_text(errors="replace") if exists else ""
    if exists and not names_model(text, model):
        warnings.append(f"the file never names {model} ({name_hint(model)!r}); it may describe another model")
    ok = proc.returncode == 0 and exists
    return {**report, "ok": ok, "exit": proc.returncode, "served": served, "served_reported": reported,
            "bytes": len(text.encode()) if exists else 0, "names_model": bool(exists and names_model(text, model)),
            "warnings": warnings, "log": str(log),
            **({} if ok else {"reason": "no file written" if proc.returncode == 0 else _tail(proc.stderr or proc.stdout)})}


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
    r.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args(argv)
    if args.action == "probe":
        results = [probe(*t.split(":", 1)) if ":" in t else
                   {"target": t, "reachable": False, "reason": "write targets as cli:model"} for t in args.targets]
        print(json.dumps({"results": results}, indent=2))
        return 0 if all(x.get("reachable") for x in results) else 1
    report = run(args.cli, args.model, args.prompt_file.read_text(), args.out.resolve(), web=args.web,
                 timeout=args.timeout)
    print(json.dumps(report, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
