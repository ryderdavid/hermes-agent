"""The S0a fixture cards: ten fixed requests, one per kind of card (openspec surface-guardrails-and-baseline
task 0.2, GB-D7). Each carries all the data it needs, so a run never touches owner data, and each names
the result it wants rather than a component, so the model still has to pick from the catalog."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Card:
    id: str
    kind: str
    prompt: str


_DRAW = " Draw it as a card with ui_render."

CARDS: tuple[Card, ...] = (
    Card("nas_compare", "comparison", (
        "Help me compare three NAS boxes for a home lab. Synology DS925+: 4 bays, AMD Ryzen V1500B, 4 GB RAM, "
        "2x 2.5GbE, $640. QNAP TS-464: 4 bays, Intel N5095, 8 GB RAM, 2x 2.5GbE, two M.2 slots, $580. "
        "UGREEN DXP4800 Plus: 4 bays, Intel Pentium Gold 8505, 8 GB RAM, 10GbE + 2.5GbE, $700. I care most "
        "about 10GbE and RAM; recommend one." + _DRAW)),
    Card("pg_upgrade", "decision", (
        "We have to decide when to upgrade the main database from Postgres 16 to 18. Option A: this weekend, "
        "before the 2.4 release (risk: release prep overlaps). Option B: the weekend after the release "
        "(risk: two more weeks on a version with a known replication bug). Option C: skip 18 and wait for "
        "18.2 in February. I lean towards B. Let me pick one with a tap." + _DRAW)),
    Card("home_services", "status", (
        "Status of my home services as of 14:02: gateway is up (p95 210 ms); dashboard is degraded (two of "
        "three workers responding); Obsidian sync is up; the backup job failed at 03:00 (disk full on the "
        "target); the Tailscale exit node is up; the media server is restarting." + _DRAW)),
    Card("launch_timeline", "timeline", (
        "Lay out the app launch timeline: design freeze Jan 12 (done), beta build Jan 26 (done), external "
        "beta Feb 2 to Feb 16 (in progress), store review Feb 18 (planned), launch Feb 24 (planned), first "
        "patch Mar 3 (planned). The store review date slipped from Feb 16 because the beta ran long." + _DRAW)),
    Card("savings_calc", "calculator", (
        "Give me a small savings calculator: I type a monthly amount (start at 250) and a number of months "
        "(start at 18), and it shows the total saved, updating as I type, with no interest." + _DRAW)),
    Card("bug_report", "form", (
        "I want to file a bug report. Give me a form with a title (required), a severity (low, medium, high, "
        "critical; default medium), steps to reproduce, a checkbox for 'happens every time', and a Submit "
        "button that sends the answers back to you." + _DRAW)),
    Card("weekly_steps", "chart", (
        "Chart my daily steps for the last week against my partner's. Me: Mon 8200, Tue 10400, Wed 6100, "
        "Thu 9300, Fri 12000, Sat 15200, Sun 7400. Partner: Mon 9100, Tue 8800, Wed 9900, Thu 10200, "
        "Fri 8700, Sat 11300, Sun 9600." + _DRAW)),
    Card("deploy_pipeline", "diagram", (
        "Show the deploy pipeline as a flow: a push to main runs CI; CI passing builds a release; the "
        "release deploys to staging; staging runs smoke tests; smoke passing promotes to production; a CI or "
        "smoke failure goes to 'notify owner' instead." + _DRAW)),
    Card("server_metrics", "dashboard", (
        "Summarise the build server right now (as of 09:15): CPU 63% (up from 41% an hour ago), memory 11.2 "
        "of 16 GB, disk 71% used, load average over the last 8 readings 1.2, 1.4, 1.9, 2.6, 3.1, 2.8, 2.9, "
        "3.3. Disk is the one to watch." + _DRAW)),
    Card("release_checklist", "checklist", (
        "Track the 2.4 release checklist: changelog written (done), version bumped (done), migrations tested "
        "(done), translations updated (done), screenshots refreshed (not done), store listing updated (not "
        "done), release notes approved (not done). Show how far along it is and let me tick items off." + _DRAW)),
)

KINDS = tuple(card.kind for card in CARDS)


def by_id(card_id: str) -> Card:
    for card in CARDS:
        if card.id == card_id:
            return card
    raise KeyError(card_id)
