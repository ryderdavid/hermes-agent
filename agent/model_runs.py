"""Model runs a worker made, for its thread (hermes-agent-1ag.27): each ``model_cli.py run`` (Claude, Codex)
and each turn of an Antigravity ACP worker (``cli: "agy acp"``, built by
:mod:`agent.transports.antigravity_acp_session` from agy's conversation store, with ``warnings``).

The model-cli-runs helper prints one JSON report per run with ``"kind": "model_cli.run"``: the requested
model and, from each CLI's own record, the model that actually served it. A worker reads that report in a
tool result (a foreground ``terminal`` call, ``process`` output of a background run, or a file read). This
module finds those reports in tool results and reduces each to the thread's row::

    {"run_id", "cli", "requested", "served": [..] | None, "served_label"?, "source"?, "mismatch": bool | None,
     "ok"?, "started_at"?, "duration_seconds"?}

``served`` stays None when the CLI kept no record; a client then says "not reported", never the requested
ID. Display only: nothing here reaches a model's context.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Optional

REPORT_KIND = "model_cli.run"
# Bound the scan: a tool result can be large, and a report is a few hundred bytes.
_MAX_SCAN = 400_000
MAX_RUNS = 32


def _str(v: Any) -> Optional[str]:
    return v.strip() if isinstance(v, str) and v.strip() else None


def _num(v: Any) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def normalize(report: Any) -> Optional[dict[str, Any]]:
    """The thread row for one helper report, or None when ``report`` is not one."""
    if not isinstance(report, dict) or report.get("kind") != REPORT_KIND:
        return None
    cli, requested = _str(report.get("cli")), _str(report.get("requested"))
    if not cli or not requested:
        return None
    served = report.get("served")
    served = [s for s in (_str(x) for x in served) if s] if isinstance(served, list) else None
    mismatch = report.get("mismatch")
    row: dict[str, Any] = {
        "run_id": _str(report.get("run_id")) or f"{cli}:{requested}:{_num(report.get('started_at')) or ''}",
        "cli": cli, "requested": requested, "served": served or None,
        "mismatch": mismatch if isinstance(mismatch, bool) and served else None,
    }
    if label := _str(report.get("served_label")):
        row["served_label"] = label
    if source := _str(report.get("served_source")):
        row["source"] = source
    if isinstance(report.get("ok"), bool):
        row["ok"] = report["ok"]
    for key in ("started_at", "duration_seconds"):
        if (value := _num(report.get(key))) is not None:
            row[key] = value
    return row


def _reports_in_text(text: str) -> Iterable[dict]:
    if REPORT_KIND not in text:
        return
    decoder = json.JSONDecoder()
    text = text[:_MAX_SCAN]
    marker = 0
    while (marker := text.find(REPORT_KIND, marker)) >= 0:
        # The report object opens at the nearest "{" before the marker that decodes to a dict holding it.
        start = text.rfind("{", 0, marker)
        found = None
        tries = 0
        while start >= 0 and tries < 8:
            tries += 1
            try:
                obj, end = decoder.raw_decode(text, start)
            except ValueError:
                obj, end = None, start
            if isinstance(obj, dict) and obj.get("kind") == REPORT_KIND and end > marker:
                found = obj
                break
            start = text.rfind("{", 0, start)
        marker += len(REPORT_KIND)
        if found is not None:
            yield found


def _strings(value: Any, depth: int = 0) -> Iterable[str]:
    """Every string in a tool result: the raw text, and the strings inside it when it is JSON (a ``terminal``
    result nests the command's stdout in ``output``)."""
    if depth > 4:
        return
    if isinstance(value, str):
        yield value
        if value.lstrip().startswith(("{", "[")) and REPORT_KIND in value:
            try:
                inner = json.loads(value)
            except ValueError:
                return
            if not isinstance(inner, str):
                yield from _strings(inner, depth + 1)
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v, depth + 1)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v, depth + 1)


def runs_in_result(result: Any) -> list[dict[str, Any]]:
    """The model runs a tool result reports, in order, one per ``run_id``."""
    runs: dict[str, dict[str, Any]] = {}
    for text in _strings(result):
        for report in _reports_in_text(text):
            if (row := normalize(report)) is not None:
                runs.setdefault(row["run_id"], row)
    return list(runs.values())


def merge(into: list[dict[str, Any]], runs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """``into`` plus ``runs`` not already in it (by ``run_id``), oldest first, at most ``MAX_RUNS``."""
    seen = {r.get("run_id") for r in into}
    for run in runs:
        if run.get("run_id") not in seen:
            seen.add(run.get("run_id"))
            into.append(run)
    del into[:-MAX_RUNS]
    return into


def runs_in_messages(messages: Iterable[Any]) -> list[dict[str, Any]]:
    """The model runs reported by a conversation's tool rows (``role: tool``), oldest first."""
    runs: list[dict[str, Any]] = []
    for message in messages or ():
        if isinstance(message, dict) and message.get("role") == "tool":
            merge(runs, runs_in_result(message.get("content")))
    return runs


def coerce_runs(value: Any) -> Optional[list[dict[str, Any]]]:
    """Wire coercion for ``model_runs``: rows already normalized pass through their known keys; junk drops."""
    if not isinstance(value, list):
        return None
    keys = ("run_id", "cli", "requested", "served", "served_label", "source", "mismatch", "ok", "started_at",
            "duration_seconds", "warnings")
    rows = []
    for item in value:
        if isinstance(item, dict) and _str(item.get("cli")) and _str(item.get("requested")):
            rows.append({k: item[k] for k in keys if k in item})
    return rows or None
