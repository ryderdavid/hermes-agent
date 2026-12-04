"""Install/status/uninstall logic behind ``install.sh``.

Renders the LaunchAgent plist and the helper config with absolute paths and prints the
``launchctl`` line the user runs from a real terminal. It never loads or unloads the job: from
inside the gateway that is refused (and it should be a deliberate human step anyway).
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape

HERE = Path(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, str(HERE))

from restart_helper_config import ConfigError, config_from_mapping
from restart_helper_protocol import HelperPaths, atomic_write_json, ensure_private_dir

LABEL = "ai.hermes.restart-helper"
TEMPLATE = HERE / f"{LABEL}.plist.template"
DAEMON = HERE / "restart_helper_daemon.py"
MIN_PYTHON = (3, 9)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="install.sh", description="Install the Hermes restart helper LaunchAgent")
    parser.add_argument("action", nargs="?", default="install", choices=("install", "status", "uninstall"))
    parser.add_argument("--dry-run", action="store_true", help="print what would change; write nothing")
    parser.add_argument("--hermes-home", type=Path, help="defaults to $HERMES_HOME")
    parser.add_argument("--python", help="interpreter for the daemon (default: this one)")
    parser.add_argument("--hermes-bin", help="default: <HERMES_HOME>/hermes-agent/.hermes/bin/hermes")
    parser.add_argument("--checkout", help="default: <HERMES_HOME>/hermes-agent")
    parser.add_argument("--gateway-port", type=int, default=8642)
    parser.add_argument("--dashboard-label", default="ai.hermes.dashboard")
    parser.add_argument("--dashboard-url", help="http://host:port; default: discovered at runtime")
    parser.add_argument("--rewrite-config", action="store_true", help="overwrite an existing config.json")
    parser.add_argument("--purge", action="store_true", help="uninstall: also remove spool, results and audit log")
    parser.add_argument("--launch-agents-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--launchctl-bin", default="/bin/launchctl", help=argparse.SUPPRESS)
    return parser


def _home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def _hermes_home(args: argparse.Namespace) -> Path:
    if args.hermes_home:
        return args.hermes_home.expanduser().resolve()
    configured = os.environ.get("HERMES_HOME", "").strip()
    return Path(configured).expanduser().resolve() if configured else _home() / ".hermes"


def _plist_path(args: argparse.Namespace) -> Path:
    directory = args.launch_agents_dir or _home() / "Library" / "LaunchAgents"
    return Path(directory) / f"{LABEL}.plist"


def _which(name: str) -> Optional[str]:
    found = shutil.which(name)
    return os.path.realpath(found) if found else None


def resolve_config(args: argparse.Namespace, hermes_home: Path) -> dict[str, Any]:
    default_bin = hermes_home / "hermes-agent" / ".hermes" / "bin" / "hermes"
    hermes_bin = args.hermes_bin or (str(default_bin) if os.access(default_bin, os.X_OK) else _which("hermes"))
    config: dict[str, Any] = {
        "hermes_bin": hermes_bin and os.path.abspath(hermes_bin),
        "checkout": os.path.abspath(args.checkout or str(hermes_home / "hermes-agent")),
        "git_bin": _which("git") or "/usr/bin/git",
        "launchctl_bin": "/bin/launchctl",
        "dashboard_label": args.dashboard_label,
        "gateway_port": args.gateway_port,
    }
    if args.dashboard_url:
        config["dashboard_url"] = args.dashboard_url.rstrip("/")
    return config


def render_plist(python: str, hermes_home: Path) -> str:
    values = {
        "__LABEL__": LABEL,
        "__PYTHON__": python,
        "__DAEMON__": str(DAEMON),
        "__HERMES_HOME__": str(hermes_home),
        "__HOME__": str(_home()),
        "__LOG_DIR__": str(hermes_home / "logs"),
    }
    text = TEMPLATE.read_text(encoding="utf-8")
    for placeholder, value in values.items():
        text = text.replace(placeholder, escape(value))
    plistlib.loads(text.encode("utf-8"))  # fail here, not at load time, on a malformed render
    return text


def _python_ok(python: str) -> bool:
    probe = f"import sys; sys.exit(0 if sys.version_info >= {MIN_PYTHON!r} else 1)"
    try:
        return subprocess.run([python, "-I", "-c", probe], capture_output=True, timeout=30, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _write_if_changed(path: Path, text: str, mode: int, dry_run: bool) -> str:
    current = path.read_text(encoding="utf-8") if path.exists() else None
    if current == text:
        return "unchanged"
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    return "created" if current is None else "updated"


def cmd_install(args: argparse.Namespace) -> int:
    hermes_home = _hermes_home(args)
    paths = HelperPaths.for_home(hermes_home)
    python = args.python or sys.executable
    if not _python_ok(python):
        print(f"error: {python} is not Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+", file=sys.stderr)
        return 1
    config = resolve_config(args, hermes_home)
    try:
        config_from_mapping(config)
    except ConfigError as exc:
        print(f"error: {exc} (see --hermes-bin / --checkout)", file=sys.stderr)
        return 1
    plist_text = render_plist(python, hermes_home)
    plist_path = _plist_path(args)
    prefix = "[dry-run] " if args.dry_run else ""
    if not args.dry_run:
        for directory in (paths.root, paths.requests, paths.results):
            ensure_private_dir(directory)
        (hermes_home / "logs").mkdir(parents=True, exist_ok=True)
    if paths.config_file.exists() and not args.rewrite_config:
        print(f"{prefix}config: kept existing {paths.config_file} (use --rewrite-config to replace)")
    else:
        if not args.dry_run:
            atomic_write_json(paths.config_file, config)
        print(f"{prefix}config: wrote {paths.config_file}")
        if args.dry_run:
            print(json.dumps(config, indent=2, sort_keys=True))
    state = _write_if_changed(plist_path, plist_text, 0o644, args.dry_run)
    print(f"{prefix}plist: {state} {plist_path}")
    if args.dry_run:
        print(plist_text)
    _print_load_instructions(plist_path)
    return 0


def _print_load_instructions(plist_path: Path) -> None:
    uid = os.getuid()
    print()
    print("Next step: run this from a real terminal (not from inside Hermes):")
    print(f"  launchctl bootstrap gui/{uid} {plist_path}")
    print("If the helper is already loaded, reload it to pick up changes:")
    print(f"  launchctl bootout gui/{uid}/{LABEL}; launchctl bootstrap gui/{uid} {plist_path}")


def _launchd_summary(args: argparse.Namespace) -> list[str]:
    try:
        completed = subprocess.run([args.launchctl_bin, "print", f"gui/{os.getuid()}/{LABEL}"],
                                   capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"launchd: could not query ({exc})"]
    if completed.returncode != 0:
        return ["launchd: not loaded"]
    wanted = ("state =", "pid =", "last exit code =")
    return ["launchd: loaded"] + [f"  {line.strip()}" for line in completed.stdout.splitlines()
                                  if line.strip().startswith(wanted)]


def _mode(path: Path) -> str:
    return oct(path.stat().st_mode & 0o777) if path.exists() else "missing"


def cmd_status(args: argparse.Namespace) -> int:
    paths = HelperPaths.for_home(_hermes_home(args))
    plist_path = _plist_path(args)
    print(f"plist: {plist_path} ({'present' if plist_path.exists() else 'missing'})")
    for line in _launchd_summary(args):
        print(line)
    print(f"config: {paths.config_file} ({_mode(paths.config_file)})")
    print(f"spool: {paths.requests} ({_mode(paths.requests)}), results: {paths.results} ({_mode(paths.results)})")
    pending = sorted(p.name for p in paths.requests.glob("*.json")) if paths.requests.exists() else []
    print(f"pending requests: {len(pending)}")
    if paths.audit_log.exists():
        print("last audit entries:")
        for line in paths.audit_log.read_text(encoding="utf-8").splitlines()[-5:]:
            print(f"  {line}")
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    paths = HelperPaths.for_home(_hermes_home(args))
    plist_path = _plist_path(args)
    prefix = "[dry-run] " if args.dry_run else ""
    print("First, from a real terminal, unload the helper:")
    print(f"  launchctl bootout gui/{os.getuid()}/{LABEL}")
    if plist_path.exists():
        if not args.dry_run:
            plist_path.unlink()
        print(f"{prefix}removed {plist_path}")
    else:
        print(f"plist already absent: {plist_path}")
    if args.purge and paths.root.exists():
        if not args.dry_run:
            shutil.rmtree(paths.root)
        print(f"{prefix}removed {paths.root}")
    elif paths.root.exists():
        print(f"kept {paths.root} (results and audit log); add --purge to remove it")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {"install": cmd_install, "status": cmd_status, "uninstall": cmd_uninstall}
    return handlers[args.action](args)


if __name__ == "__main__":
    sys.exit(main())
