"""S0a: Direct JSON against A2UI Express on the ten fixture cards (openspec surface-guardrails-and-baseline 0.2).

    scripts/run-in-hermes-env python3 -m evals.surface_payload_form.run live --route claude --model claude-opus-5-5
    scripts/run-in-hermes-env python3 -m evals.surface_payload_form.run live --route codex --model gpt-6.2-sol
    scripts/run-in-hermes-env python3 -m evals.surface_payload_form.run live --route antigravity --model gemini-4-neon
    scripts/run-in-hermes-env python3 -m evals.surface_payload_form.run report evals/surface_payload_form/runs/*.jsonl

With ``--streaming`` (openspec surface-streaming SS9, bead dc5.21) each turn also goes through the gateway's
streaming path and the run file is ``runs/streaming/...``; ``report --streaming`` adds the streaming tables.

``live`` runs every card once per form (cards in order, the two forms back to back per card), appending one JSON
line per run to ``runs/<route>-<model>-<UTC stamp>.jsonl``. Each line has the run id, route, model, client
version, timestamps, every attempt's latency, tokens, refusal code and request id. Prompts and payloads are not
written (the fixtures are in ``cards.py``).

The process runs with ``HERMES_HOME`` on a scratch home (unless one is set), so nothing is written to the
owner's Hermes home. The installed DirectSDK plugin and the Codex sign-in are read from the live home
(``S0A_LIVE_HERMES_HOME``, default ``~/.hermes``), read only.

``--route antigravity`` runs each card in a fresh ``agy acp`` session through the surfaces MCP bridge
(:mod:`.acp_bridge`, hermes-agent-dc5.23) and writes ``runs/antigravity/...``; agy works in an empty scratch
folder next to the scratch home.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone, UTC
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNS = HERE / "runs"


def _scratch_home() -> None:
    live = Path.home() / ".hermes"
    current = os.environ.get("HERMES_HOME")
    if current and Path(current).expanduser().resolve() == live.resolve():
        sys.exit("HERMES_HOME is the live Hermes home; unset it (a scratch home is used) or point it elsewhere.")
    if not current:
        home = Path(tempfile.gettempdir()) / "s0a-hermes-home"
        home.mkdir(mode=0o700, exist_ok=True)
        os.environ["HERMES_HOME"] = str(home)


def _route(name: str, model: str):
    from . import routes
    if name == "claude":
        return routes.ClaudeDirectSdkRoute(model)
    if name == "codex":
        return routes.CodexRoute(model)
    if name == "antigravity":
        from .acp_bridge import AntigravityBridgeRoute
        cwd = Path(os.environ["HERMES_HOME"]).parent / "s0b-agy-cwd"
        cwd.mkdir(mode=0o700, exist_ok=True)
        return AntigravityBridgeRoute(model, cwd=cwd)
    raise SystemExit(f"unknown route {name}")


def live(args) -> int:
    _scratch_home()
    from . import cards as cardmod
    from .harness import run_card
    from .prompts import FORMS
    from .routes import RouteUnavailable

    try:
        route = _route(args.route, args.model)
    except RouteUnavailable as exc:
        print(f"route unavailable: {exc}", file=sys.stderr)
        return 3
    selected = [cardmod.by_id(c) for c in args.cards] if args.cards else list(cardmod.CARDS)
    forms = args.forms or list(FORMS)
    RUNS.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    folder = RUNS / "streaming" if args.streaming else RUNS / "antigravity" if args.route == "antigravity" else RUNS
    folder.mkdir(exist_ok=True)
    out = Path(args.out) if args.out else folder / f"{args.route}-{args.model}-{stamp}.jsonl"
    print(f"writing {out}", file=sys.stderr)
    with out.open("a") as handle:
        for card in selected:
            for form in forms:
                record = (route.run_card(card, form) if args.route == "antigravity"
                          else run_card(route, card, form, streaming=args.streaming))
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                handle.flush()
                first = record["attempts"][0] if record["attempts"] else {}
                print(f"{record['run_id']} {card.id:18} {form:7} first={'ok' if first.get('ok') else first.get('code')} "
                      f"repairs={record['repair_turns']} ttfc={record['ttfc_s']} ttfsp={record.get('ttfsp_s')} "
                      f"ttfc_stream={record.get('ttfc_stream_s')} error={record['error']}", file=sys.stderr)
    return 0


def report(args) -> int:
    from . import report as rep
    records = rep.load(args.files)
    labels = {"claude-subscription-directsdk-experimental": "1. Claude", "openai-codex": "2. Codex",
              "antigravity": "3. Antigravity"}
    print("### Per model\n")
    print(rep.table(records, lambda r: f"{labels.get(r['provider'], r['provider'])} {r['model']}"))
    print("\n### Per provider (decision)\n")
    print(rep.table(records, lambda r: labels.get(r["provider"], r["provider"])))
    print("\n### Secondary measures\n")
    print(rep.detail_table(records))
    print("\n### Every run\n")
    print(rep.per_card_table(records))
    if args.streaming:
        print("\n### Streaming on: per model\n")
        print(rep.streaming_table(records, lambda r: f"{labels.get(r['provider'], r['provider'])} {r['model']}"))
        print("\n### Streaming on: per provider (decision)\n")
        print(rep.streaming_table(records, lambda r: labels.get(r["provider"], r["provider"])))
        print("\n### Streaming on: every run\n")
        print(rep.streaming_runs_table(records))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="evals.surface_payload_form.run")
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("live")
    run_p.add_argument("--route", choices=("claude", "codex", "antigravity"), required=True)
    run_p.add_argument("--model", required=True)
    run_p.add_argument("--cards", nargs="*")
    run_p.add_argument("--forms", nargs="*", choices=("json", "express"))
    run_p.add_argument("--out")
    run_p.add_argument("--streaming", action="store_true", help="also run each turn through the gateway's streaming path")
    run_p.set_defaults(func=live)
    rep_p = sub.add_parser("report")
    rep_p.add_argument("files", nargs="+", type=Path)
    rep_p.add_argument("--streaming", action="store_true")
    rep_p.set_defaults(func=report)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
