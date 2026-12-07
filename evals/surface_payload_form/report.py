"""Aggregate run files into the design.md "Step 0 results" rows and apply GB-D5's clear-win rule.

GB-D5: a provider moves to Express only when Express's Pass@1 is no lower than Direct JSON's AND either its
mean repair turns are lower or its median time to first control is at least 20% faster. Anything else stays on
Direct JSON. Runs that failed for a route reason (``error`` set) are left out of every measure and counted
separately. A run that never became valid counts ``max_repairs`` repair turns in the mean (it used them all)
and has no time to first control.
"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .harness import MAX_REPAIRS

TTFC_WIN = 0.8  # Express's median TTFC at most 80% of Direct JSON's ("at least 20% faster")


@dataclass(frozen=True)
class Summary:
    n: int
    route_errors: int
    pass_at_1: int
    never_valid: int
    mean_repairs: float | None
    median_ttfc_s: float | None
    median_first_latency_s: float | None
    median_first_output_tokens: float | None
    median_first_chars: float | None
    form_followed: int

    @property
    def pass_rate(self) -> float | None:
        return self.pass_at_1 / self.n if self.n else None


def load(paths: Iterable[Path]) -> list[dict]:
    records = []
    for path in paths:
        for line in Path(path).read_text().splitlines():
            if line.strip():
                records.append(json.loads(line))
    return records


def _median(values: list) -> float | None:
    values = [v for v in values if v is not None]
    return round(statistics.median(values), 3) if values else None


def summarise(records: list[dict], max_repairs: int = MAX_REPAIRS) -> Summary:
    measured = [r for r in records if not r.get("error")]
    firsts = [r["attempts"][0] for r in measured if r["attempts"]]
    repairs = [r["repair_turns"] if r["valid"] else max_repairs for r in measured]
    return Summary(
        n=len(measured), route_errors=len(records) - len(measured),
        pass_at_1=sum(1 for r in measured if r["pass_at_1"]),
        never_valid=sum(1 for r in measured if not r["valid"]),
        mean_repairs=round(statistics.fmean(repairs), 2) if repairs else None,
        median_ttfc_s=_median([r["ttfc_s"] for r in measured if r["valid"]]),
        median_first_latency_s=_median([a.get("latency_s") for a in firsts]),
        median_first_output_tokens=_median([a.get("output_tokens") for a in firsts]),
        median_first_chars=_median([a.get("a2ui_chars") for a in firsts]),
        form_followed=sum(1 for r in measured if r.get("form_followed")),
    )


def clear_win(json_s: Summary, express_s: Summary) -> tuple[bool, str]:
    """GB-D5 for one provider: (flip to Express?, the reason in words)."""
    if not json_s.n or not express_s.n:
        return False, "not measured in both forms"
    if json_s.n != express_s.n:
        return False, f"unequal run counts ({json_s.n} Direct JSON, {express_s.n} Express): re-run before deciding"
    if express_s.pass_rate < json_s.pass_rate:
        return False, "Express Pass@1 is lower"
    fewer_repairs = express_s.mean_repairs < json_s.mean_repairs
    faster = (express_s.median_ttfc_s is not None and json_s.median_ttfc_s is not None
              and express_s.median_ttfc_s <= TTFC_WIN * json_s.median_ttfc_s)
    if fewer_repairs or faster:
        why = " and ".join(w for w, hit in (("fewer repair turns", fewer_repairs),
                                            ("median TTFC at least 20% faster", faster)) if hit)
        return True, f"Pass@1 no lower, {why}"
    return False, "Pass@1 no lower, but neither fewer repair turns nor a 20% faster median TTFC"


def _cell(summary: Summary) -> tuple[str, str, str]:
    pass_cell = f"{summary.pass_at_1}/{summary.n} ({summary.pass_rate:.0%})" if summary.n else ""
    repair_cell = "" if summary.mean_repairs is None else f"{summary.mean_repairs:.2f}"
    if summary.never_valid:
        repair_cell += f" ({summary.never_valid} never valid)"
    ttfc_cell = "" if summary.median_ttfc_s is None else f"{summary.median_ttfc_s:.1f} s"
    return pass_cell, repair_cell, ttfc_cell


def group(records: list[dict], key) -> dict:
    out: dict = {}
    for record in records:
        out.setdefault(key(record), []).append(record)
    return out


def table(records: list[dict], label_of) -> str:
    """Markdown rows in the design.md shape, one pair (Direct JSON, Express) per label, decision on Express."""
    lines = ["| Provider / model | Form | Pass@1 validation | Repair turns (mean) | Time to first control (median) | Decision |",
             "|---|---|---|---|---|---|"]
    for label, rows in group(records, label_of).items():
        forms = group(rows, lambda r: r["form"])
        json_s, express_s = summarise(forms.get("json", [])), summarise(forms.get("express", []))
        flip, why = clear_win(json_s, express_s)
        lines.append(f"| {label} | Direct JSON | {' | '.join(_cell(json_s))} | {'' if flip else 'default (stays)'} |")
        lines.append(f"| {label} | Express | {' | '.join(_cell(express_s))} | "
                     f"{'switch to Express' if flip else 'no clear win'}: {why} |")
    return "\n".join(lines)


def detail_table(records: list[dict]) -> str:
    """Secondary measures per model and form."""
    lines = ["| Provider | Model | Form | Runs | Route errors | Pass@1 | Mean repairs | Median TTFC | "
             "Median first-reply latency | Median first-reply output tokens | Median a2ui chars | Wrote the form asked |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for (provider, model, form), rows in group(records, lambda r: (r["provider"], r["model"], r["form"])).items():
        s = summarise(rows)
        fmt = lambda v, unit="": "" if v is None else f"{v:g}{unit}"
        lines.append(f"| {provider} | {model} | {'Direct JSON' if form == 'json' else 'Express'} | {s.n} | "
                     f"{s.route_errors} | {s.pass_at_1}/{s.n} | {fmt(s.mean_repairs)} | {fmt(s.median_ttfc_s, ' s')} | "
                     f"{fmt(s.median_first_latency_s, ' s')} | {fmt(s.median_first_output_tokens)} | "
                     f"{fmt(s.median_first_chars)} | {s.form_followed}/{s.n} |")
    return "\n".join(lines)


def per_card_table(records: list[dict]) -> str:
    """Each run: card x model x form, first-try code, repairs, TTFC."""
    lines = ["| Card (kind) | Model | Form | First try | Repairs | TTFC | Run id |", "|---|---|---|---|---|---|---|"]
    for r in sorted(records, key=lambda r: (r["provider"], r["model"], r["card"], r["form"])):
        first = r["attempts"][0] if r["attempts"] else {}
        status = "route error" if r.get("error") else ("valid" if first.get("ok") else first.get("code", ""))
        repairs = "" if r.get("error") else (r["repair_turns"] if r["valid"] else f">{MAX_REPAIRS}")
        ttfc = "" if r["ttfc_s"] is None else f"{r['ttfc_s']:.1f} s"
        lines.append(f"| {r['card']} ({r['kind']}) | {r['model']} | {r['form']} | {status} | {repairs} | {ttfc} | "
                     f"`{r['run_id']}` |")
    return "\n".join(lines)
