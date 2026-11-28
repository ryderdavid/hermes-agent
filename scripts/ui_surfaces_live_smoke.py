#!/usr/bin/env python3
"""Live end-to-end smoke of UI surfaces (cards, blocking forms, canvas) against a TEST gateway.

It talks to a running gateway that drives a real model, so a check can fail because the model
did not do what the prompt asked: every model step gets up to three attempts and each attempt
is printed. Nothing here is a unit test; run it by hand:

    HERMES_HOME=~/.hermes-staging scripts/run-in-hermes-env python3 \
        scripts/ui_surfaces_live_smoke.py [--only s3] [--evidence ~/.hermes-staging/EVIDENCE.md]

The login is read from ``$HERMES_HOME/TEST-LOGIN.txt`` and the API-server key from
``$HERMES_HOME/.env``; neither is ever printed. ``s7`` restarts the TEST gateway (the listeners
on the two test ports, started again with ``$HERMES_HOME/start.sh`` / ``start-gateway.sh``).
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

import websockets

HOME = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes-staging")
HOST = os.environ.get("HERMES_TEST_HOST", "100.110.97.44")
DASH_PORT = int(os.environ.get("HERMES_TEST_PORT", "9129"))
API_PORT = int(os.environ.get("HERMES_TEST_API_PORT", "8652"))
BASE = f"http://{HOST}:{DASH_PORT}"
API = f"http://{HOST}:{API_PORT}"
FORBIDDEN_PORTS = {9119, 8642}  # production
HERMES_CATALOG = "https://github.com/ryderdavid/hermes-agent/a2ui/catalogs/hermes/v1/catalog.json"
SURFACES = {"schema": 1, "max_payload_bytes": 262144, "renderers": {
    "a2ui": {"versions": ["1.0"], "catalogs": [HERMES_CATALOG]},
    "canvas": {"versions": ["1"]}}}
TURN_TIMEOUT = 300
ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
TONES = {"neutral", "ok", "warn", "bad", "info"}

RESULTS: dict[str, tuple[str, str]] = {}   # check -> (verdict, sentence)
DETAILS: dict[str, list[str]] = {}         # check -> detail lines
S3_TRACE: list[str] = []
CUR = {"check": ""}


def out(line: str = "") -> None:
    print(line, flush=True)


def note(line: str) -> None:
    """A detail line of the running check (printed and kept for the evidence file)."""
    DETAILS.setdefault(CUR["check"], []).append(line)
    out(f"    {line}")


def verdict(check: str, v: str, sentence: str) -> None:
    RESULTS[check] = (v, sentence)
    out(f"[{check.upper()}] {v}: {sentence}")


def short(value, n: int = 300) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    text = text.replace("\n", " ")
    return text if len(text) <= n else text[:n] + "…"


# ── HTTP ────────────────────────────────────────────────────────────────────
COOKIE = {"v": ""}


def _post(path: str, body: dict | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if COOKIE["v"]:
        headers["Cookie"] = COOKIE["v"]
    req = urllib.request.Request(BASE + path, data=json.dumps(body or {}).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        if cookies := resp.headers.get_all("Set-Cookie") or []:
            COOKIE["v"] = "; ".join(c.split(";")[0] for c in cookies)
        return json.loads(resp.read() or b"{}")


def login() -> None:
    text = open(os.path.join(HOME, "TEST-LOGIN.txt")).read()
    user = re.search(r"username: (.+)", text).group(1).strip()
    password = re.search(r"password: (.+)", text).group(1).strip()
    COOKIE["v"] = ""
    _post("/auth/password-login", {"provider": "basic", "username": user, "password": password})


def ws_ticket() -> str:
    if not COOKIE["v"]:
        login()
    try:
        return _post("/api/auth/ws-ticket")["ticket"]
    except urllib.error.HTTPError:
        login()
        return _post("/api/auth/ws-ticket")["ticket"]


def api_history(stored_id: str) -> list[dict]:
    key = next(line.split("=", 1)[1].strip().strip('"').strip("'")
               for line in open(os.path.join(HOME, ".env")) if line.startswith("API_SERVER_KEY="))
    req = urllib.request.Request(f"{API}/api/sessions/{stored_id}/messages", headers={"Authorization": "Bearer " + key})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())["data"]


def http_code(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:
        return 0


# ── WebSocket client ────────────────────────────────────────────────────────
class Client:
    """One socket. A reader task files every frame: responses resolve their call, the rest are events."""

    def __init__(self, label: str):
        self.label, self.ws, self.reader = label, None, None
        self.next_id, self.pending, self.events = 0, {}, []   # events: (time, type, params)
        self.caps_result = None

    async def connect(self, surfaces: bool = True) -> "Client":
        ticket = await asyncio.to_thread(ws_ticket)
        self.ws = await websockets.connect(f"ws://{HOST}:{DASH_PORT}/api/ws?ticket={ticket}", max_size=64_000_000)
        self.reader = asyncio.create_task(self._read())
        params = {"server_requests": True}
        if surfaces:
            params["surfaces"] = SURFACES
        self.caps_result = await self.call("client.capabilities", params)
        return self

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if "method" not in msg and msg.get("id") in self.pending:
                    self.pending.pop(msg["id"]).set_result(msg)
                    continue
                params = msg.get("params") or {}
                kind = params.get("type") if msg.get("method") == "event" else "request:" + str(msg.get("method"))
                self.events.append((time.time(), str(kind), params))
        except Exception:
            pass
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError("socket closed"))

    async def call(self, method: str, params: dict, timeout: float = 90) -> dict:
        self.next_id += 1
        fut = asyncio.get_running_loop().create_future()
        self.pending[self.next_id] = fut
        await self.ws.send(json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}))
        return await asyncio.wait_for(fut, timeout)

    async def ok(self, method: str, params: dict, timeout: float = 90) -> dict:
        resp = await self.call(method, params, timeout)
        if "error" in resp:
            raise RuntimeError(f"{method} refused: {short(resp['error'])}")
        return resp.get("result") or {}

    async def refusal(self, method: str, params: dict) -> dict:
        """The ``error`` object of a call that is expected to be refused ({} when it was accepted)."""
        resp = await self.call(method, params)
        return resp.get("error") or {}

    def mark(self) -> int:
        return len(self.events)

    async def wait(self, pred, timeout: float, start: int = 0):
        """Index of the first event at or after ``start`` for which ``pred(type, payload, params)``; -1 on timeout."""
        deadline, i = time.time() + timeout, start
        while True:
            while i < len(self.events):
                _, kind, params = self.events[i]
                if pred(kind, params.get("payload") or {}, params):
                    return i
                i += 1
            if time.time() > deadline or self.ws is None or self.ws.state.name != "OPEN":
                return -1
            await asyncio.sleep(0.1)

    def since(self, start: int, end: int | None = None) -> list[tuple[str, dict, dict]]:
        return [(k, p.get("payload") or {}, p) for _, k, p in self.events[start:end]]

    async def close(self) -> None:
        if self.ws is not None:
            await self.ws.close()
        if self.reader is not None:
            await asyncio.wait({self.reader}, timeout=5)


class Turn:
    def __init__(self, events: list, done: bool):
        self.events, self.done = events, done
        self.text = "".join(str(p.get("text") or p.get("delta") or "") for k, p, _ in events if k == "message.delta")
        self.complete = next((p for k, p, _ in reversed(events) if k == "message.complete"), {})
        if not self.text:
            self.text = str(self.complete.get("text") or "")
        self.snapshots = [p["surface"] for k, p, _ in events if k == "ui.surface.snapshot" and "surface" in p]
        self.tool_starts = [p for k, p, _ in events if k == "tool.start"]
        self.tool_completes = [p for k, p, _ in events if k == "tool.complete"]
        self.errors = [p for k, p, _ in events if k == "error"]

    def tools(self, name: str | None = None) -> list[str]:
        """One line per tool call: name, arguments, result (each truncated)."""
        lines = []
        for done in self.tool_completes:
            if name and done.get("name") != name:
                continue
            tid = done.get("tool_id")
            start = next((s for s in self.tool_starts if s.get("tool_id") == tid and tid), {})
            args = start.get("args") or done.get("args") or {}
            result = done.get("result", done.get("summary", done.get("output", "")))
            if result in ("", None):
                result = {k: v for k, v in done.items() if k not in ("name", "tool_id", "args")}
            lines.append(f"{done.get('name')} args={short(args, 300)} -> {short(result, 300)}")
        return lines

    def calls(self, name: str) -> list[dict]:
        found = []
        for done in self.tool_completes:
            if done.get("name") != name:
                continue
            tid = done.get("tool_id")
            start = next((s for s in self.tool_starts if s.get("tool_id") == tid and tid), {})
            found.append({"args": start.get("args") or done.get("args") or {}, "complete": done})
        return found


async def run_turn(c: Client, sid: str, text: str, timeout: float = TURN_TIMEOUT) -> Turn:
    start = c.mark()
    await c.ok("prompt.submit", {"session_id": sid, "text": text})
    end = await c.wait(lambda k, p, pr: k == "message.complete" and pr.get("session_id") == sid, timeout, start)
    await asyncio.sleep(1.5)  # trailing events (usage, session.info, row annotation)
    return Turn(c.since(start), end >= 0)


async def new_session(c: Client, title: str, **extra) -> tuple[str, str, dict]:
    res = await c.ok("session.create", {"source": "smoke", "title": title, **extra})
    return res["session_id"], res.get("stored_session_id") or "", res.get("info") or {}


def describe_turn(turn: Turn) -> str:
    kinds: dict[str, int] = {}
    for k, _, _ in turn.events:
        kinds[k] = kinds.get(k, 0) + 1
    return f"done={turn.done} events={kinds} reply={short(turn.text, 200)!r}"


def trace_lines(events: list[tuple[str, dict, dict]]) -> list[str]:
    """The event sequence in order; runs of one type are collapsed, message.start/complete are spelled out."""
    lines, run_kind, run_n = [], None, 0

    def flush():
        nonlocal run_kind, run_n
        if run_kind is not None:
            lines.append(f"{run_kind}" + (f" x{run_n}" if run_n > 1 else ""))
        run_kind, run_n = None, 0

    for kind, payload, params in events:
        if kind in ("message.start", "message.complete"):
            flush()
            scalars = {k: (short(v, 80) if isinstance(v, str) else v) for k, v in payload.items()
                       if isinstance(v, (str, int, float, bool)) or v is None}
            nested = {k: (f"keys {sorted(v.keys())}" if k == "usage" and isinstance(v, dict) else v)
                      for k, v in payload.items() if isinstance(v, (dict, list))}
            envelope = {k: v for k, v in params.items() if k not in ("payload",)}
            lines.append(f"{kind}  params(without payload)={json.dumps(envelope, sort_keys=True)}  "
                         f"payload_keys={sorted(payload.keys())}  payload_scalars={json.dumps(scalars, sort_keys=True, ensure_ascii=False)}"
                         + (f"  payload_nested={json.dumps(nested, sort_keys=True)}" if nested else ""))
            continue
        label = kind
        if kind in ("message.delta", "message.interim", "thinking.delta", "reasoning.delta"):
            label = f"{kind} payload_keys={sorted(payload.keys())}"
        if label != run_kind:
            flush()
            run_kind = label
        run_n += 1
    flush()
    return lines


# ── shared state ────────────────────────────────────────────────────────────
class State:
    main: Client | None = None
    sid = stored = ""
    card: dict | None = None      # envelope of the S1 card
    canvas: dict | None = None    # envelope of the S5 canvas (payload may be old; revision is kept current)
    s1_trace: list[str] = []


async def ensure_main() -> Client:
    if State.main is None or State.main.ws.state.name != "OPEN":
        State.main = await Client("main").connect()
        if State.stored:
            res = await State.main.ok("session.resume", {"session_id": State.stored})
            State.sid = res["session_id"]
        else:
            State.sid, State.stored, info = await new_session(State.main, "ui surfaces live smoke")
            note(f"main session created; capabilities advertised by the gateway: "
                 f"{[x for x in info.get('capabilities', []) if x.startswith('ui.')]}; model={info.get('model')}")
    return State.main


CARD_PROMPTS = [
    "Use the ui_render tool to show a card named `disk_check` titled 'Disk check' with three Metric components "
    "(Used 412 GB, Free 88 GB, Health OK). These are example values. Then reply with one short sentence.",
    "Call the ui_render tool now: name `disk_check`, title 'Disk check', a fallback_text, and A2UI with a Column of "
    "three Metric components: label 'Used' value '412 GB', label 'Free' value '88 GB', label 'Health' value 'OK'. "
    "Example values. Call no other tool.",
    "Call ui_render exactly once with name=disk_check, title=Disk check, fallback_text='Used 412 GB, Free 88 GB, Health OK', "
    "and a2ui Express text drawing three Metric components (Used / 412 GB, Free / 88 GB, Health / OK) inside a Column.",
]


async def render_card(c: Client, sid: str, prompts: list[str], want_name: str | None = None, tool: str = "ui_render",
                      timeout: float = TURN_TIMEOUT) -> tuple[dict | None, Turn | None, int]:
    """Up to three attempts at a turn that must produce a surface snapshot. Returns (envelope, turn, attempts)."""
    turn = None
    for attempt, prompt in enumerate(prompts[:3], 1):
        turn = await run_turn(c, sid, prompt, timeout)
        snaps = [s for s in turn.snapshots if not want_name or s.get("name") == want_name] or turn.snapshots
        calls = turn.tools(tool) or turn.tools()
        note(f"attempt {attempt}: {describe_turn(turn)}")
        for line in calls[:6]:
            note(f"attempt {attempt} tool: {line}")
        for err in turn.errors:
            note(f"attempt {attempt} error event: {short(err)}")
        if snaps:
            return snaps[-1], turn, attempt
    return None, turn, min(3, len(prompts))


async def ensure_card() -> dict | None:
    if State.card is None:
        c = await ensure_main()
        State.card, turn, _ = await render_card(c, State.sid, CARD_PROMPTS)
        if turn is not None:
            State.s1_trace = trace_lines(turn.events)
    return State.card


def surface_rows(rows: list[dict], surface_id: str | None = None) -> list[dict]:
    return [r for r in rows if r.get("display_kind") == "ui_surface"
            and (surface_id is None or (r.get("display_metadata") or {}).get("surface_id") == surface_id)]


# ── S1 ──────────────────────────────────────────────────────────────────────
async def s1() -> None:
    c = await ensure_main()
    caps = (c.caps_result or {}).get("result") or {}
    note(f"client.capabilities result: {short(caps)}")
    State.card = None
    State.card, turn, attempts = await render_card(c, State.sid, CARD_PROMPTS)
    if State.card is None:
        return verdict("s1", "FAIL", f"no ui.surface.snapshot after {attempts} attempt(s)")
    State.s1_trace = trace_lines(turn.events)
    card, sid = State.card, State.card["surface_id"]
    components = [x.get("component") for m in card["payload"].get("messages", [])
                  for x in (m.get("createSurface") or m.get("updateComponents") or {}).get("components", [])]
    note(f"snapshot: surface_id={sid} name={card.get('name')} renderer={card.get('renderer')} revision={card.get('revision')} "
         f"status={card.get('status')} catalog_id={'hermes' if card.get('catalog_id') == HERMES_CATALOG else card.get('catalog_id')} "
         f"message_id_in_snapshot={'message_id' in card} components={components}")
    in_complete = any(sid in json.dumps(p) for p in turn.tool_completes)
    got = await c.call("ui.surface.get", {"session_id": State.sid, "surface_id": sid})
    get_ok = (got.get("result") or {}).get("surface", {}).get("surface_id") == sid
    note(f"ui.surface.get: ok={get_ok} message_id={(got.get('result') or {}).get('surface', {}).get('message_id')!r}")
    rows = await asyncio.to_thread(api_history, State.stored)
    srows = surface_rows(rows)
    meta = (srows[0].get("display_metadata") or {}) if srows else {}
    note(f"history: rows={len(rows)} ui_surface rows={len(srows)} first row role={srows[0].get('role') if srows else None} "
         f"tool_name={srows[0].get('tool_name') if srows else None} id={srows[0].get('id') if srows else None} metadata={short(meta, 400)}")
    problems = []
    if not in_complete:
        problems.append("tool.complete does not carry the surface id")
    if not get_ok:
        problems.append(f"ui.surface.get failed: {short(got.get('error'))}")
    if len(srows) != 1:
        problems.append(f"{len(srows)} ui_surface history rows, expected 1")
    elif meta.get("surface_id") != sid:
        problems.append("history metadata surface_id differs")
    if "Metric" not in components:
        problems.append("no Metric component in the card")
    tail = f" ({attempts} attempt(s))"
    if problems:
        return verdict("s1", "FAIL", "; ".join(problems) + tail)
    verdict("s1", "PASS", f"snapshot, tool.complete with {sid}, ui.surface.get and exactly one ui_surface history row" + tail)


# ── S2 ──────────────────────────────────────────────────────────────────────
async def s2() -> None:
    card = await ensure_card()
    if card is None:
        return verdict("s2", "NOT DONE", "no card from S1 to update")
    c, sid, name = State.main, card["surface_id"], card["name"]
    prompts = [
        f"Update that same card: call ui_render again with the same name `{name}`, changing Used to 430 GB and Free to 70 GB. Keep Health OK.",
        f"Call ui_render once more with name `{name}` (exactly that name, so the existing card is updated, not a new one), "
        "title 'Disk check', Metrics: Used 430 GB, Free 70 GB, Health OK.",
        f"ui_render(name='{name}') again, same structure as before, but the Used metric's value must be '430 GB' and Free '70 GB'.",
    ]
    for attempt, prompt in enumerate(prompts, 1):
        turn = await run_turn(c, State.sid, prompt)
        note(f"attempt {attempt}: {describe_turn(turn)}")
        for line in turn.tools()[:4]:
            note(f"attempt {attempt} tool: {line}")
        same = [s for s in turn.snapshots if s.get("surface_id") == sid]
        if same:
            break
    else:
        others = [(s.get("name"), s.get("surface_id")) for s in turn.snapshots]
        return verdict("s2", "FAIL", f"no snapshot for {sid} after 3 attempts (other snapshots: {others})")
    snap = same[-1]
    has_430 = "430" in json.dumps(snap["payload"])
    got = (await c.ok("ui.surface.get", {"session_id": State.sid, "surface_id": sid}))["surface"]
    rows = await asyncio.to_thread(api_history, State.stored)
    srows = surface_rows(rows, sid)
    meta_rev = (srows[0].get("display_metadata") or {}).get("revision") if srows else None
    note(f"snapshot revision={snap.get('revision')} same surface_id=True payload has 430={has_430}; get revision={got.get('revision')}; "
         f"history ui_surface rows for it={len(srows)} metadata.revision={meta_rev}; all ui_surface rows={len(surface_rows(rows))}")
    State.card = got
    problems = []
    expect = card["revision"] + 1
    if snap.get("revision") != expect:
        problems.append(f"revision {snap.get('revision')}, expected {expect}")
    if not has_430:
        problems.append("the changed value is not in the payload")
    if meta_rev != got.get("revision"):
        problems.append(f"history metadata revision {meta_rev} != surface revision {got.get('revision')}")
    if len(srows) != 1:
        problems.append(f"{len(srows)} history rows for the surface")
    if problems:
        return verdict("s2", "FAIL", "; ".join(problems) + f" ({attempt} attempt(s))")
    verdict("s2", "PASS", f"same surface_id, revision {card['revision']} -> {snap['revision']}, history metadata revision {meta_rev} ({attempt} attempt(s))")


# ── S3 ──────────────────────────────────────────────────────────────────────
async def s3() -> None:
    c = await ensure_main()
    prompts = [
        "Use ui_render to show a card named `fruit_pick` titled 'Pick a fruit' with a Text 'Which fruit?' and two Buttons, "
        "'Apple' and 'Banana'. Each Button's action must be an event named `pick` whose context is {\"option\": \"apple\"} "
        "for the first and {\"option\": \"banana\"} for the second. After drawing it reply 'Drawn.' and do nothing else.",
        "Call ui_render: name `fruit_pick`, title 'Pick a fruit'. Two Button components labelled Apple and Banana. "
        "Both buttons use an event action with name `pick`; the Apple button's event context is {\"option\":\"apple\"}, "
        "the Banana button's is {\"option\":\"banana\"}. The surface's actions must therefore be [\"pick\"].",
        "ui_render name=fruit_pick title='Pick a fruit' with JSON A2UI if Express is giving trouble: a Column with two Buttons; "
        "each Button has action {\"event\": {\"name\": \"pick\", \"context\": {\"option\": \"apple\"}}} (and \"banana\" for the second).",
    ]
    surface = None
    for attempt, prompt in enumerate(prompts, 1):
        turn = await run_turn(c, State.sid, prompt)
        note(f"attempt {attempt}: {describe_turn(turn)}")
        for line in turn.tools()[:4]:
            note(f"attempt {attempt} tool: {line}")
        good = [s for s in turn.snapshots if "pick" in (s.get("actions") or [])]
        if good:
            surface = good[-1]
            break
    if surface is None:
        return verdict("s3", "FAIL", "no card with a `pick` action after 3 attempts")
    sfid, rev = surface["surface_id"], surface["revision"]
    note(f"card {sfid} revision={rev} actions={surface.get('actions')}")
    base = {"session_id": State.sid, "surface_id": sfid}
    problems = []

    err = await c.refusal("ui.surface.action", {**base, "revision": rev, "action": "nope", "request_id": str(uuid.uuid4())})
    note(f"unknown action -> {short(err)}")
    if (err.get("data") or {}).get("reason") != "unknown_action":
        problems.append("unknown_action not refused as documented")
    err = await c.refusal("ui.surface.action", {**base, "revision": rev - 1, "action": "pick", "request_id": str(uuid.uuid4()),
                                                 "context": {"option": "apple"}})
    note(f"stale revision ({rev - 1}) -> {short(err)}")
    if (err.get("data") or {}).get("reason") != "stale_revision" or (err.get("data") or {}).get("revision") != rev:
        problems.append("stale_revision refusal lacks reason or current revision")

    await asyncio.sleep(1)
    request_id, start = str(uuid.uuid4()), c.mark()
    action = {**base, "revision": rev, "action": "pick", "request_id": request_id, "context": {"option": "banana"}}
    first = await c.call("ui.surface.action", action)
    note(f"action pick banana -> {short(first.get('result') or first.get('error'))}")
    if (first.get("result") or {}).get("kind") != "follow_up":
        problems.append("action result kind is not follow_up")
    end = await c.wait(lambda k, p, pr: k == "message.complete", TURN_TIMEOUT, start)
    await asyncio.sleep(2)
    hidden = Turn(c.since(start), end >= 0)
    S3_TRACE.clear()
    S3_TRACE.append(f"ui.surface.action request: {json.dumps({**action, 'session_id': '<live id>', 'request_id': '<uuid>'}, sort_keys=True)}")
    S3_TRACE.append(f"ui.surface.action result: {short(first.get('result') or first.get('error'))}")
    S3_TRACE.append("events after the action call, in order (runs of one type collapsed):")
    S3_TRACE.extend("  " + line for line in trace_lines(hidden.events))
    S3_TRACE.append(f"assistant reply text (deltas joined): {short(hidden.text, 300)!r}")
    keys_seen = sorted({k for _, _, pr in hidden.events for k in pr.keys()})
    S3_TRACE.append(f"keys seen on event params in this turn: {keys_seen}")
    announces_user = [k for k, p, _ in hidden.events if "user" in k or p.get("role") == "user" or "user_message_id" in p or "user_row_id" in p]
    S3_TRACE.append(f"events that announce a user row / user message id: {announces_user or 'none'}")
    if State.s1_trace:
        S3_TRACE.append("for comparison, the events of an ordinary prompt.submit turn (S1):")
        S3_TRACE.extend("  " + line for line in State.s1_trace)
    for line in S3_TRACE:
        note(line)
    if not hidden.done:
        problems.append("no message.complete for the hidden turn")
    if "banana" not in hidden.text.lower():
        problems.append("the reply does not mention the chosen option")

    start2 = c.mark()
    again = await c.call("ui.surface.action", action)
    note(f"same request_id again -> {short(again.get('result') or again.get('error'))}")
    extra = await c.wait(lambda k, p, pr: k == "message.start", 20, start2)
    note(f"second turn started after the repeat: {extra >= 0}")
    if again.get("result") != first.get("result") or extra >= 0:
        problems.append("repeat with the same request_id was not idempotent")

    rows = await asyncio.to_thread(api_history, State.stored)
    idx = next((i for i, r in enumerate(rows) if "[surface action]" in str(r.get("content") or "")), -1)
    marked = [r for r in rows if "[surface action]" in str(r.get("content") or "")]
    if idx < 0:
        hidden_kinds = [(r.get("role"), r.get("display_kind")) for r in rows if r.get("display_kind") not in (None, "", "ui_surface")]
        note(f"history: no row containing '[surface action]'; rows with other display kinds: {hidden_kinds}")
        problems.append("hidden user row not found in history")
    else:
        row = rows[idx]
        after = [r for r in rows[idx + 1:] if r.get("role") == "assistant" and str(r.get("content") or "").strip()]
        note(f"history hidden row: id={row.get('id')} role={row.get('role')} display_kind={row.get('display_kind')!r} "
             f"display_metadata={short(row.get('display_metadata'))} content={short(row.get('content'), 200)!r}; rows with that block={len(marked)}")
        note(f"history assistant reply after it: id={after[0].get('id') if after else None} display_kind={after[0].get('display_kind') if after else None!r} "
             f"content={short(after[0].get('content'), 200) if after else None!r}")
        if row.get("display_kind") != "hidden":
            problems.append(f"hidden row display_kind is {row.get('display_kind')!r}")
        if len(marked) != 1:
            problems.append(f"{len(marked)} hidden rows (expected one turn)")
        if not after or "banana" not in str(after[0].get("content")).lower():
            problems.append("assistant reply row missing or does not mention the option")
    if problems:
        return verdict("s3", "FAIL", "; ".join(problems) + f" (card after {attempt} attempt(s))")
    verdict("s3", "PASS", f"follow_up turn ran and replied about banana; idempotent, stale_revision and unknown_action refusals "
                          f"as documented; hidden row in history (card after {attempt} attempt(s))")


# ── S4 ──────────────────────────────────────────────────────────────────────
ASK_PROMPTS = [
    "Use the ui_ask tool (not ui_render, not clarify) to show a form named `{name}` titled 'Sign up' with two TextFields, "
    "'Name' and 'City', and a Submit Button whose action is an event named `submit` whose context carries both field values. "
    "Wait for my answer. Only after the answer arrives, reply with one sentence that repeats the submitted name and city.",
    "Call ui_ask now: name `{name}`, title 'Sign up', fallback_text 'Please give your name and city'. The form: TextField "
    "label Name bound to /name, TextField label City bound to /city, Button label Submit with an event action named `submit` "
    "and context {{\"name\": <binding to /name>, \"city\": <binding to /city>}}. Do not ask in text. After the tool returns, "
    "repeat the name and city in one sentence.",
    "ui_ask(name='{name}', title='Sign up', ...) with a form of two text inputs (name, city) and one Button whose action is "
    "{{\"event\": {{\"name\": \"submit\", \"context\": {{\"name\": {{\"path\": \"/name\"}}, \"city\": {{\"path\": \"/city\"}}}}}}}}. "
    "Then tell me the submitted name and city.",
]


async def open_form(c: Client, sid: str, name: str) -> tuple[dict | None, int, int]:
    """Submit up to three prompts until a waiting form appears. Returns (envelope, attempts, event mark of the turn)."""
    for attempt, template in enumerate(ASK_PROMPTS, 1):
        start = c.mark()
        await c.ok("prompt.submit", {"session_id": sid, "text": template.format(name=name)})
        hit = await c.wait(lambda k, p, pr: (k == "ui.surface.snapshot" and (p.get("surface") or {}).get("status") == "waiting")
                           or k == "message.complete", TURN_TIMEOUT, start)
        turn = Turn(c.since(start), False)
        waiting = [s for s in turn.snapshots if s.get("status") == "waiting"]
        note(f"attempt {attempt}: waiting form={bool(waiting)} {describe_turn(turn)}")
        for line in turn.tools()[:4]:
            note(f"attempt {attempt} tool: {line}")
        if waiting:
            return waiting[-1], attempt, start
        if hit < 0:
            note(f"attempt {attempt}: neither a form nor the end of the turn within {TURN_TIMEOUT}s; interrupting")
            await c.call("session.interrupt", {"session_id": sid})
            await asyncio.sleep(3)
        await asyncio.sleep(1.5)
    return None, 3, c.mark()


async def s4() -> None:
    await s4_answer()
    await s4_interrupt()
    a, b = RESULTS.pop("s4a", ("NOT DONE", "not run")), RESULTS.pop("s4b", ("NOT DONE", "not run"))
    overall = "PASS" if a[0] == b[0] == "PASS" else ("FAIL" if "FAIL" in (a[0], b[0]) else "NOT DONE")
    verdict("s4", overall, f"answer run: {a[0]} - {a[1]} | interrupt run: {b[0]} - {b[1]}")


async def s4_answer() -> None:
    c = await Client("ask").connect()
    sid, stored, _ = await new_session(c, "ui surfaces smoke: ask")
    form, attempts, start = await open_form(c, sid, "signup_form")
    if form is None:
        await c.close()
        return verdict("s4a", "FAIL", "the model never produced a waiting ui_ask form in 3 attempts")
    sfid, rev, problems = form["surface_id"], form["revision"], []
    note(f"form {sfid} revision={rev} status={form.get('status')} actions={form.get('actions')} message_id present={'message_id' in form}")
    listed = await c.ok("ui.surface.list", {"session_id": sid})
    note(f"ui.surface.list open_asks={listed.get('open_asks')} statuses={[(s.get('name'), s.get('status')) for s in listed.get('surfaces', [])]}")
    if sfid not in (listed.get("open_asks") or []):
        problems.append("open_asks does not list the form")
    await asyncio.sleep(3)
    still_open = not any(k == "message.complete" for k, _, _ in c.since(start))
    note(f"turn still open 3 s after the form appeared: {still_open}")
    if not still_open:
        problems.append("the turn ended while the form was waiting")

    await c.close()
    note("socket closed; reconnecting with a new ticket")
    await asyncio.sleep(2)
    c = await Client("ask2").connect()
    resumed = await c.call("session.resume", {"session_id": stored})
    res = resumed.get("result") or {}
    note(f"session.resume -> {short({k: v for k, v in res.items() if k not in ('messages', 'info')} or resumed.get('error'), 400)}")
    sid2 = res.get("session_id") or sid
    note(f"live session id after resume is the same: {sid2 == sid}; running={res.get('running')}")
    listed = await c.call("ui.surface.list", {"session_id": sid2})
    asks = (listed.get("result") or {}).get("open_asks")
    note(f"after reconnect: open_asks={asks} {short(listed.get('error')) if 'error' in listed else ''}")
    if sfid not in (asks or []):
        problems.append("open_asks lost the form after reconnect + session.resume")
    got = await c.call("ui.surface.get", {"session_id": sid2, "surface_id": sfid})
    cur = (got.get("result") or {}).get("surface") or {}
    note(f"after reconnect: ui.surface.get status={cur.get('status')} revision={cur.get('revision')} {short(got.get('error')) if 'error' in got else ''}")

    start = c.mark()
    action_name = "submit" if "submit" in (cur.get("actions") or form.get("actions") or []) else (form.get("actions") or ["submit"])[0]
    answer = await c.call("ui.surface.action", {"session_id": sid2, "surface_id": sfid, "revision": cur.get("revision", rev),
                                                "action": action_name, "request_id": str(uuid.uuid4()),
                                                "context": {"name": "Ada Lovelace", "city": "Turin"}})
    note(f"answering action `{action_name}` -> {short(answer.get('result') or answer.get('error'))}")
    if (answer.get("result") or {}).get("kind") != "answer":
        problems.append("action result kind is not answer")
    hit = await c.wait(lambda k, p, pr: k == "ui.surface.status" and p.get("surface_id") == sfid, 20, start)
    status = c.events[hit][2].get("payload") if hit >= 0 else None
    note(f"ui.surface.status event: {short(status)}")
    if not status or status.get("status") != "answered":
        problems.append("no ui.surface.status `answered` event on the reconnected socket")
    end = await c.wait(lambda k, p, pr: k == "message.complete", TURN_TIMEOUT, start)
    await asyncio.sleep(1.5)
    turn = Turn(c.since(start), end >= 0)
    note(f"after the answer: {describe_turn(turn)}")
    for line in turn.tools()[:3]:
        note(f"tool: {line}")
    text = turn.text
    if not turn.done or not ("ada" in text.lower() and "turin" in text.lower()):
        rows = await asyncio.to_thread(api_history, stored)
        last = [r for r in rows if r.get("role") == "assistant" and str(r.get("content") or "").strip()]
        text = str(last[-1].get("content")) if last else ""
        note(f"history's last assistant row instead: {short(text, 200)!r}")
        if turn.done is False:
            problems.append("no message.complete on the reconnected socket after the answer")
    if not ("ada" in text.lower() and "turin" in text.lower()):
        problems.append("the reply does not use the submitted values")
    rows = await asyncio.to_thread(api_history, stored)
    srows = surface_rows(rows, sfid)
    note(f"history ui_surface row for the form: {short([(r.get('role'), r.get('tool_name'), (r.get('display_metadata') or {}).get('status')) for r in srows])}")
    await c.close()
    if problems:
        return verdict("s4a", "FAIL", "; ".join(problems) + f" (form after {attempts} attempt(s))")
    verdict("s4a", "PASS", f"waiting form in open_asks, survived reconnect + resume, answer continued the turn with the values (form after {attempts} attempt(s))")


async def s4_interrupt() -> None:
    c = await Client("ask3").connect()
    sid, _, _ = await new_session(c, "ui surfaces smoke: ask interrupted")
    form, attempts, _ = await open_form(c, sid, "signup_form")
    if form is None:
        await c.close()
        return verdict("s4b", "FAIL", "the model never produced a waiting ui_ask form in 3 attempts")
    sfid, problems, start = form["surface_id"], [], c.mark()
    stopped = await c.call("session.interrupt", {"session_id": sid})
    note(f"session.interrupt -> {short(stopped.get('result') or stopped.get('error'))}")
    hit = await c.wait(lambda k, p, pr: k == "ui.surface.status" and p.get("surface_id") == sfid, 20, start)
    status = c.events[hit][2].get("payload") if hit >= 0 else None
    note(f"ui.surface.status event: {short(status)}")
    if not status or status.get("status") != "error" or status.get("reason") != "interrupted":
        problems.append("no status `error` / reason `interrupted` event")
    await c.wait(lambda k, p, pr: k == "message.complete", 30, start)
    got = (await c.ok("ui.surface.get", {"session_id": sid, "surface_id": sfid}))["surface"]
    listed = await c.ok("ui.surface.list", {"session_id": sid})
    note(f"after interrupt: status={got.get('status')} revision={got.get('revision')} open_asks={listed.get('open_asks')}")
    err = await c.refusal("ui.surface.action", {"session_id": sid, "surface_id": sfid, "revision": got.get("revision"),
                                                 "action": (form.get("actions") or ["submit"])[0], "request_id": str(uuid.uuid4()),
                                                 "context": {"name": "late", "city": "late"}})
    note(f"late action -> {short(err)}")
    if (err.get("data") or {}).get("reason") != "not_actionable":
        problems.append("late action was not refused as not_actionable")
    if got.get("status") != "error":
        problems.append(f"surface status is {got.get('status')}")
    await c.close()
    if problems:
        return verdict("s4b", "FAIL", "; ".join(problems) + f" (form after {attempts} attempt(s))")
    verdict("s4b", "PASS", f"session.interrupt ended the form as error/interrupted and a later action was not_actionable (form after {attempts} attempt(s))")


# ── S5 ──────────────────────────────────────────────────────────────────────
def validate_document(document: dict) -> list[str]:
    """Problems of a canvas document against the element rules of the contract (section 1 / C1)."""
    problems, ids = [], {}
    if document.get("schema") != 1:
        problems.append(f"schema is {document.get('schema')!r}")
    elements = document.get("elements")
    if not isinstance(elements, list):
        return problems + ["elements is not a list"]
    if len(elements) > 500:
        problems.append("more than 500 elements")
    if len(json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode()) > 262144:
        problems.append("document over 262144 bytes")
    if "engine_data" in document and not isinstance(document["engine_data"], dict):
        problems.append("engine_data is not an object")
    for el in elements:
        eid = el.get("id")
        if not isinstance(eid, str) or not ID_RE.match(eid):
            problems.append(f"bad id {eid!r}")
        if eid in ids:
            problems.append(f"duplicate id {eid}")
        ids[eid] = el
        if not isinstance(el.get("kind"), str):
            problems.append(f"{eid}: kind missing")
        if not isinstance(el.get("label"), str) or len(el.get("label", "")) > 500:
            problems.append(f"{eid}: label missing or over 500")
        if "data" in el and (not isinstance(el["data"], dict) or len(json.dumps(el["data"], separators=(",", ":")).encode()) > 2048):
            problems.append(f"{eid}: bad data")
    for el in elements:
        eid, kind = el.get("id"), el.get("kind")
        if kind == "edge":
            for end in ("source", "target"):
                if el.get(end) not in ids:
                    problems.append(f"{eid}: {end} {el.get(end)!r} is no element")
                elif ids[el[end]].get("kind") == "edge":
                    problems.append(f"{eid}: {end} is an edge")
            if "directed" in el and not isinstance(el["directed"], bool):
                problems.append(f"{eid}: directed not boolean")
            continue
        if kind not in ("node", "note", "image", "group", "card"):
            continue
        for field in ("x", "y", "w", "h"):
            v = el.get(field)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) == float("inf"):
                problems.append(f"{eid}: {field} is {v!r}")
            elif field in ("w", "h") and v < 0:
                problems.append(f"{eid}: negative {field}")
        if kind in ("node", "note") and el.get("tone", "neutral") not in TONES:
            problems.append(f"{eid}: tone {el.get('tone')!r}")
        if kind == "node" and el.get("shape", "box") not in ("box", "pill", "diamond"):
            problems.append(f"{eid}: shape {el.get('shape')!r}")
        if kind == "image" and not (isinstance(el.get("image_id"), str) and el["image_id"]):
            problems.append(f"{eid}: image_id missing")
        if kind == "card":
            ref = el.get("ref")
            if not (isinstance(ref, dict) and isinstance(ref.get("kind"), str) and ref["kind"]
                    and isinstance(ref.get("id"), str) and ref["id"] and len(ref["id"]) <= 1024):
                problems.append(f"{eid}: bad ref")
        if "parent" in el:
            parent = ids.get(el["parent"])
            if parent is None:
                problems.append(f"{eid}: parent {el['parent']!r} is no element")
            elif parent.get("kind") != "group" and not (kind == "note" and parent.get("kind") == "image"):
                problems.append(f"{eid}: parent is a {parent.get('kind')}")
    return problems


CANVAS_PROMPTS = [
    "Use the canvas_edit tool to create a canvas named `release_plan` titled 'Release plan' with exactly four node elements "
    "(ids n1, n2, n3, n4 with labels Plan, Build, Test, Ship), exactly three edges connecting them in order (ids e1, e2, e3) "
    "and exactly one note element (id note1, label 'Freeze on Friday'). Then reply with one short sentence.",
    "Call canvas_edit with surface `release_plan`, title 'Release plan', a fallback_text, no base_revision, and ops (a JSON array "
    "string): create node n1 'Plan', n2 'Build', n3 'Test', n4 'Ship' (each with x, y, w, h), connect e1 n1->n2, e2 n2->n3, "
    "e3 n3->n4, and create note note1 'Freeze on Friday' (with x, y, w, h). Nothing else.",
    "canvas_edit(surface='release_plan', title='Release plan', fallback_text='Plan, Build, Test, Ship', ops='[...]') where ops has "
    "4 {\"op\":\"create\",\"element\":{\"id\":\"n1\",\"kind\":\"node\",\"label\":\"Plan\",\"x\":0,\"y\":0,\"w\":160,\"h\":60}}-style "
    "creates for n1..n4, 3 {\"op\":\"connect\",\"id\":\"e1\",\"source\":\"n1\",\"target\":\"n2\"}-style connects, and one note create (note1).",
]


async def ensure_canvas() -> dict | None:
    if State.canvas is None:
        c = await ensure_main()
        listed = await c.ok("ui.surface.list", {"session_id": State.sid})
        if any(s.get("renderer") == "canvas" for s in listed.get("surfaces", [])):
            State.canvas = next(s for s in listed["surfaces"] if s.get("renderer") == "canvas")
        else:
            State.canvas, _, _ = await render_card(c, State.sid, CANVAS_PROMPTS, tool="canvas_edit")
    return State.canvas


async def canvas_now(c: Client) -> dict:
    return (await c.ok("ui.surface.get", {"session_id": State.sid, "surface_id": State.canvas["surface_id"]}))["surface"]


async def s5() -> None:
    c = await ensure_main()
    listed = await c.ok("ui.surface.list", {"session_id": State.sid})
    if any(s.get("renderer") == "canvas" for s in listed.get("surfaces", [])):
        note("the session already has a canvas; a new session is used so the create step is real")
        State.sid, State.stored, _ = await new_session(c, "ui surfaces live smoke (canvas)")
        State.card = None
    State.canvas, turn, attempts = await render_card(c, State.sid, CANVAS_PROMPTS, tool="canvas_edit")
    if State.canvas is None:
        return verdict("s5", "FAIL", f"no canvas snapshot after {attempts} attempt(s)")
    canvas, sfid, problems, facts = State.canvas, State.canvas["surface_id"], [], []
    doc = (canvas.get("payload") or {}).get("document") or {}
    kinds: dict[str, int] = {}
    for el in doc.get("elements", []):
        kinds[el.get("kind")] = kinds.get(el.get("kind"), 0) + 1
    invalid = validate_document(doc)
    note(f"canvas {sfid} renderer={canvas.get('renderer')} version={canvas.get('renderer_version')} revision={canvas.get('revision')} "
         f"actions={canvas.get('actions')} catalog_id present={'catalog_id' in canvas} kinds={kinds} payload keys={sorted((canvas.get('payload') or {}).keys())}")
    note(f"document validation problems: {invalid or 'none'}")
    if canvas.get("renderer") != "canvas":
        problems.append("renderer is not canvas")
    if invalid:
        problems.append(f"document invalid: {invalid[:3]}")
    if (kinds.get("node"), kinds.get("edge"), kinds.get("note")) != (4, 3, 1):
        problems.append(f"model drew {kinds}, asked for 4 nodes / 3 edges / 1 note")
    base = {"session_id": State.sid, "surface_id": sfid}
    node = next((el["id"] for el in doc.get("elements", []) if el.get("kind") == "node"), "n1")

    # client move
    rev, start = (await canvas_now(c))["revision"], c.mark()
    moved = await c.call("ui.canvas.apply", {**base, "base_revision": rev, "request_id": str(uuid.uuid4()),
                                             "ops": [{"op": "update", "id": node, "patch": {"x": 321, "y": 123}}]})
    hit = await c.wait(lambda k, p, pr: k == "ui.surface.patch" and p.get("surface_id") == sfid, 10, start)
    patch = c.events[hit][2].get("payload") if hit >= 0 else None
    note(f"client move of {node}: base {rev} -> {short(moved.get('result') or moved.get('error'))}; patch event: {short(patch)}")
    if (moved.get("result") or {}).get("revision") != rev + 1:
        problems.append("client update did not return revision + 1")
    if not patch or patch.get("base_revision") != rev or patch.get("revision") != rev + 1 or not patch.get("ops"):
        problems.append("no ui.surface.patch with ops for the client edit")
    else:
        facts.append("client move -> patch with ops")

    # model adds a node at the current revision
    target = next((el["id"] for el in doc.get("elements", []) if el.get("label") == "Ship"), node)
    add_prompts = [
        f"On the `release_plan` canvas add one node with id n5 and label 'Monitor', connected by an edge (id e4) from {target} to n5. "
        "I moved a node myself since your last edit, so the revision changed.",
        f"Use canvas_edit on `release_plan`: first read it with ops '[]' to learn the current revision, then create node n5 'Monitor' "
        f"(x, y, w, h) and connect e4 from {target} to n5 using that revision as base_revision.",
        f"canvas_edit(surface='release_plan', base_revision=<current revision>, ops=[create node n5 'Monitor', connect e4 {target}->n5]). "
        "If it answers stale_revision, use the revision it names and retry.",
    ]
    before = await canvas_now(c)
    added = False
    for attempt, prompt in enumerate(add_prompts, 1):
        turn = await run_turn(c, State.sid, prompt)
        note(f"add-node attempt {attempt}: {describe_turn(turn)}")
        for call in turn.calls("canvas_edit"):
            note(f"add-node attempt {attempt} canvas_edit base_revision={call['args'].get('base_revision')!r} ops={short(call['args'].get('ops'), 200)} "
                 f"-> {short({k: v for k, v in call['complete'].items() if k not in ('args', 'name', 'tool_id')}, 300)}")
        now = await canvas_now(c)
        ids = {el["id"]: el for el in now["payload"]["document"]["elements"]}
        new_nodes = [i for i, el in ids.items() if el.get("kind") == "node" and i not in {e["id"] for e in before["payload"]["document"]["elements"]}]
        new_edges = [el for i, el in ids.items() if el.get("kind") == "edge" and i not in {e["id"] for e in before["payload"]["document"]["elements"]}]
        if new_nodes and any(el.get("source") in new_nodes or el.get("target") in new_nodes for el in new_edges):
            added = True
            bases = [call["args"].get("base_revision") for call in turn.calls("canvas_edit")]
            note(f"node {new_nodes} added with an edge; revision {before['revision']} -> {now['revision']}; base_revision values the model sent: {bases} "
                 f"(current before the turn was {before['revision']})")
            break
    if not added:
        problems.append("the model did not add a connected node in 3 attempts")
    else:
        facts.append(f"model added a node ({attempt} attempt(s))")

    # forced conflict
    now = await canvas_now(c)
    other = next((el["id"] for el in now["payload"]["document"]["elements"] if el.get("kind") == "node" and el["id"] != node), node)
    rename = next((el["id"] for el in now["payload"]["document"]["elements"] if el.get("label") == "Test"), other)
    await c.ok("ui.canvas.apply", {**base, "base_revision": now["revision"], "request_id": str(uuid.uuid4()),
                                   "ops": [{"op": "update", "id": other, "patch": {"x": 555, "y": 44}}]})
    turn = await run_turn(c, State.sid,
                          f"On the `release_plan` canvas rename the node {rename} to 'Verify'. Do not read the canvas first: "
                          "send the edit straight away with the base_revision from your last canvas_edit result.")
    note(f"conflict turn (client moved {other} to revision {now['revision'] + 1} first): {describe_turn(turn)}")
    seq = []
    for call in turn.calls("canvas_edit"):
        done = {k: v for k, v in call["complete"].items() if k not in ("args", "name", "tool_id")}
        blob = json.dumps(done)
        seq.append(f"base_revision={call['args'].get('base_revision')!r} ops={short(call['args'].get('ops'), 120)} -> "
                   f"{'stale_revision' if 'stale_revision' in blob else ('error' if 'error' in blob else 'accepted')}: {short(done, 260)}")
    for line in seq:
        note(f"conflict canvas_edit: {line}")
    after = await canvas_now(c)
    label = next((el.get("label") for el in after["payload"]["document"]["elements"] if el["id"] == rename), None)
    kept = next((el for el in after["payload"]["document"]["elements"] if el["id"] == other), {})
    note(f"after the conflict turn: revision={after['revision']} {rename}.label={label!r} client's move kept={kept.get('x') == 555 and kept.get('y') == 44}")
    got_stale = any("stale_revision" in s for s in seq)
    facts.append(f"conflict: model {'got stale_revision and ' if got_stale else 'did not get stale_revision; '}"
                 f"{'ended with the rename applied' if label == 'Verify' else 'did not apply the rename'} in {len(seq)} canvas_edit call(s)")
    if label != "Verify":
        problems.append("after the forced conflict the model's rename was not applied")
    if not (kept.get("x") == 555 and kept.get("y") == 44):
        problems.append("the client's edit was lost in the conflict")

    # engine data, hint, limit, unknown element
    rev, start = after["revision"], c.mark()
    block = {"engine": "smoke", "version": "1", "data": {"zoom": 1.25}}
    res = await c.call("ui.canvas.apply", {**base, "base_revision": rev, "request_id": str(uuid.uuid4()),
                                           "ops": [{"op": "set_engine_data", "engine_data": block}]})
    stored_block = (await canvas_now(c))["payload"]["document"].get("engine_data")
    note(f"set_engine_data: {short(res.get('result') or res.get('error'))}; stored engine_data equals what was sent: {stored_block == block}")
    if (res.get("result") or {}).get("revision") != rev + 1 or stored_block != block:
        problems.append("set_engine_data not stored at revision + 1")
    rev, start = rev + 1 if "result" in res else rev, c.mark()
    res = await c.call("ui.canvas.apply", {**base, "base_revision": rev, "request_id": str(uuid.uuid4()),
                                           "ops": [{"op": "select", "ids": [node]}]})
    hit = await c.wait(lambda k, p, pr: k == "ui.canvas.hint", 5, start)
    patch_after_hint = any(k == "ui.surface.patch" for k, _, _ in c.since(start))
    note(f"select hint: {short(res.get('result') or res.get('error'))}; ui.canvas.hint event: {short(c.events[hit][2].get('payload')) if hit >= 0 else None}; "
         f"patch event sent: {patch_after_hint}; revision now {(await canvas_now(c))['revision']}")
    if (res.get("result") or {}).get("revision") != rev or (await canvas_now(c))["revision"] != rev or patch_after_hint:
        problems.append("a select hint changed the revision or produced a patch")
    if hit < 0:
        problems.append("no ui.canvas.hint event for the select hint")
    err = await c.refusal("ui.canvas.apply", {**base, "base_revision": rev, "request_id": str(uuid.uuid4()),
                                               "ops": [{"op": "update", "id": node, "patch": {"x": i}} for i in range(201)]})
    note(f"201 operations -> {short(err)}")
    if (err.get("data") or {}).get("reason") != "limit_exceeded":
        problems.append("over-limit batch not refused as limit_exceeded")
    err = await c.refusal("ui.canvas.apply", {**base, "base_revision": rev, "request_id": str(uuid.uuid4()),
                                               "ops": [{"op": "update", "id": "no_such_element", "patch": {"x": 1}}]})
    note(f"update of a missing element -> {short(err)}")
    if (err.get("data") or {}).get("reason") != "unknown_element":
        problems.append("missing element not refused as unknown_element")
    final = await canvas_now(c)
    note(f"revision after the two refusals: {final['revision']} (unchanged: {final['revision'] == rev})")
    State.canvas = final
    if problems:
        return verdict("s5", "FAIL", "; ".join(problems) + f" (canvas after {attempts} attempt(s); " + "; ".join(facts) + ")")
    verdict("s5", "PASS", f"canvas created (attempt {attempts}), document valid; " + "; ".join(facts)
            + "; set_engine_data, hint, limit and unknown_element as documented")


# ── S6 ──────────────────────────────────────────────────────────────────────
async def s6() -> None:
    canvas = await ensure_canvas()
    if canvas is None:
        return verdict("s6", "NOT DONE", "no canvas to put cards on")
    c, sfid = State.main, canvas["surface_id"]
    base = {"session_id": State.sid, "surface_id": sfid}
    now = await canvas_now(c)
    have = {el["id"] for el in now["payload"]["document"]["elements"]}
    ops = []
    if "card_session" not in have:
        ops.append({"op": "create", "element": {"id": "card_session", "kind": "card", "label": "This chat", "x": 0, "y": 400, "w": 220, "h": 90,
                                                 "ref": {"kind": "session", "id": State.stored}}})
    if "card_bogus" not in have:
        ops.append({"op": "create", "element": {"id": "card_bogus", "kind": "card", "label": "No such thread", "x": 260, "y": 400, "w": 220, "h": 90,
                                                 "ref": {"kind": "thread", "id": "sa-9-deadbeef"}}})
    problems = []
    if ops:
        res = await c.call("ui.canvas.apply", {**base, "base_revision": now["revision"], "request_id": str(uuid.uuid4()), "ops": ops})
        note(f"cards added from the client (only the agent can create a canvas; adding cards to it is an app edit): {short(res.get('result') or res.get('error'))}")
        if "error" in res:
            return verdict("s6", "FAIL", f"could not add cards: {short(res['error'])}")
    watch = await c.call("ui.canvas.watch", base)
    note(f"ui.canvas.watch -> {short(watch.get('result') or watch.get('error'), 600)}")
    if "error" in watch:
        problems.append("ui.canvas.watch refused")
    facts = (await canvas_now(c))["payload"].get("facts") or {}
    note(f"ui.surface.get payload.facts: {short(facts, 700)}")
    fs, fb = facts.get("card_session") or {}, facts.get("card_bogus")
    if not fs or fs.get("stale") is not False:
        problems.append("session card has no non-stale fact")
    if fb is not None and not (fb.get("stale") is True or fb.get("status") == "unknown"):
        problems.append("bogus thread card is not stale/unknown")
    if fb is None:
        note("bogus card has no entry in facts (the contract draws a card with no entry as stale)")

    thread_note = await s6_thread(c, base)
    un = await c.call("ui.canvas.unwatch", base)
    note(f"ui.canvas.unwatch -> {short(un.get('result') or un.get('error'))}")
    if (un.get("result") or {}).get("watching") is not False:
        problems.append("ui.canvas.unwatch did not answer watching=false")
    State.canvas = await canvas_now(c)
    if problems:
        return verdict("s6", "FAIL", "; ".join(problems) + f" | thread card: {thread_note}")
    verdict("s6", "PASS", f"session card fact status={fs.get('status')} stale=False, bogus thread card stale/unknown, watch and unwatch answered | thread card: {thread_note}")


async def s6_thread(c: Client, base: dict) -> str:
    """Best effort: coordinator mode, a short background thread, a card for it, and the facts events it causes."""
    mode = await c.call("session.mode.set", {"session_id": State.sid, "coordinator": True})
    note(f"session.mode.set coordinator=true -> {short(mode.get('result') or mode.get('error'))}")
    if "error" in mode:
        return f"NOT DONE (session.mode.set refused: {short(mode['error'], 120)})"
    start = c.mark()
    try:
        await c.ok("prompt.submit", {"session_id": State.sid, "text":
                   "Start one background thread with delegate_task. Its goal: 'Write a four-line poem about rivers, then a second "
                   "four-line poem about mountains, and report both.' Do not do that work yourself and do not touch the canvas. "
                   "Tell me the thread was started."})
    except RuntimeError as exc:
        return f"NOT DONE (prompt refused: {exc})"
    hit = await c.wait(lambda k, p, pr: k in ("subagent.spawn_requested", "subagent.start") and p.get("subagent_id"), 150, start)
    try:
        if hit < 0:
            await c.wait(lambda k, p, pr: k == "message.complete", 120, start)
            turn = Turn(c.since(start), True)
            note(f"no subagent event: {describe_turn(turn)}")
            for line in turn.tools()[:4]:
                note(f"tool: {line}")
            return "NOT DONE (the model started no background thread; no subagent.spawn_requested / subagent.start event arrived)"
        thread_id = c.events[hit][2]["payload"]["subagent_id"]
        note(f"{c.events[hit][1]} for thread {thread_id}")
        now = await canvas_now(c)
        add = await c.call("ui.canvas.apply", {**base, "base_revision": now["revision"], "request_id": str(uuid.uuid4()), "ops": [
            {"op": "create", "element": {"id": "card_thread", "kind": "card", "label": "Poems", "x": 520, "y": 400, "w": 220, "h": 90,
                                          "ref": {"kind": "thread", "id": thread_id}}}]})
        note(f"thread card added -> {short(add.get('result') or add.get('error'))}")
        done = await c.wait(lambda k, p, pr: k == "subagent.complete" and p.get("subagent_id") == thread_id, 240, start)
        await asyncio.sleep(20)  # one timed refresh and the completion's own turn
        seq = []
        for k, p, _ in c.since(start):
            if k == "ui.canvas.facts":
                seq.append("ui.canvas.facts " + short({i: {x: f.get(x) for x in ('status', 'stale', 'detail', 'title')} for i, f in (p.get("facts") or {}).items()}, 400))
            elif k.startswith("subagent.") and k not in ("subagent.tool", "subagent.message", "subagent.thinking", "subagent.progress", "subagent.text"):
                seq.append(f"{k} status={p.get('status')!r}")
        for line in seq:
            note(f"thread run: {line}")
        fact = ((await canvas_now(c))["payload"].get("facts") or {}).get("card_thread") or {}
        note(f"thread card fact at the end: {short(fact, 300)}")
        statuses = [s for s in seq if s.startswith("ui.canvas.facts") and "card_thread" in s]
        if done < 0:
            return f"NOT DONE (thread {thread_id} did not complete within 240 s; {len(statuses)} facts event(s) for its card)"
        return (f"{len(statuses)} ui.canvas.facts event(s) named the thread card while it ran and ended; final fact status={fact.get('status')!r} "
                f"stale={fact.get('stale')!r}")
    finally:
        await c.wait(lambda k, p, pr: k == "message.complete", 60, start)
        await asyncio.sleep(5)
        off = await c.call("session.mode.set", {"session_id": State.sid, "coordinator": False})
        note(f"session.mode.set coordinator=false -> {short(off.get('result') or off.get('error'))}")


# ── S7 ──────────────────────────────────────────────────────────────────────
def listener_pids(port: int) -> list[int]:
    if port in FORBIDDEN_PORTS:
        raise RuntimeError("refusing to touch a production port")
    found = subprocess.run(["lsof", "-nP", f"-tiTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True).stdout.split()
    pids = []
    for pid in found:
        cmd = subprocess.run(["ps", "-o", "command=", "-p", pid], capture_output=True, text=True).stdout
        if "hermes_cli.main" in cmd:
            pids.append(int(pid))
    return pids


def restart_test_gateway() -> str:
    killed = []
    for port in (DASH_PORT, API_PORT):
        for pid in listener_pids(port):
            os.kill(pid, 15)
            killed.append(f"{port}:{pid}")
    deadline = time.time() + 40
    while time.time() < deadline and (listener_pids(DASH_PORT) or listener_pids(API_PORT)):
        time.sleep(1)
    for port in (DASH_PORT, API_PORT):
        for pid in listener_pids(port):
            os.kill(pid, 9)
    time.sleep(2)
    for script, log in (("start.sh", "dashboard.log"), ("start-gateway.sh", "gateway.log")):
        with open(os.path.join(HOME, log), "ab") as fh:
            subprocess.Popen([os.path.join(HOME, script)], stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True, env={**os.environ, "HERMES_HOME": HOME})
    deadline = time.time() + 180
    while time.time() < deadline:
        if http_code(f"{BASE}/api/status") == 200 and http_code(f"{API}/health") == 200:
            return f"stopped {killed}; both answered again after {int(180 - (deadline - time.time()))} s"
        time.sleep(2)
    raise RuntimeError("the test gateway did not answer within 180 s of the restart")


def comparable(surface: dict) -> dict:
    """What must survive a restart: everything but facts (read live) and nothing else."""
    payload = dict(surface.get("payload") or {})
    payload.pop("facts", None)
    return {**{k: v for k, v in surface.items() if k != "payload"}, "payload": payload}


async def s7() -> None:
    card, canvas = await ensure_card(), await ensure_canvas()
    c = State.main
    if card is None and canvas is None:
        return verdict("s7", "NOT DONE", "no surfaces to compare")
    ids = [s["surface_id"] for s in (card, canvas) if s]
    before = {i: (await c.ok("ui.surface.get", {"session_id": State.sid, "surface_id": i}))["surface"] for i in ids}
    list_before = await c.ok("ui.surface.list", {"session_id": State.sid})
    rows_before = surface_rows(await asyncio.to_thread(api_history, State.stored))
    note(f"before: stored session {State.stored}; surfaces {[(i, s.get('renderer'), s.get('revision')) for i, s in before.items()]}; "
         f"listed={len(list_before.get('surfaces', []))}; ui_surface history rows={len(rows_before)}")
    old_live = State.sid
    await c.close()
    note("restart: " + await asyncio.to_thread(restart_test_gateway))
    await asyncio.sleep(3)
    COOKIE["v"] = ""
    State.main = None
    c = await ensure_main()
    note(f"reconnected and session.resume of the stored id answered; live session id changed: {State.sid != old_live}")
    problems = []
    list_after = await c.ok("ui.surface.list", {"session_id": State.sid})
    brief = lambda lst: [(s.get("surface_id"), s.get("revision"), s.get("status")) for s in lst.get("surfaces", [])]
    note(f"after: list {brief(list_after)} open_asks={list_after.get('open_asks')}")
    if brief(list_after) != brief(list_before):
        problems.append("ui.surface.list differs after the restart")
    for i in ids:
        got = await c.call("ui.surface.get", {"session_id": State.sid, "surface_id": i})
        after = (got.get("result") or {}).get("surface")
        if after is None:
            problems.append(f"{i}: {short(got.get('error'))}")
            continue
        same = comparable(after) == comparable(before[i])
        diff = [k for k in set(after) | set(before[i]) if k != "payload" and after.get(k) != before[i].get(k)]
        note(f"after: {i} renderer={after.get('renderer')} revision {before[i].get('revision')} -> {after.get('revision')} "
             f"content identical={same}" + (f" differing envelope keys={diff}" if diff else ""))
        if not same:
            problems.append(f"{i} changed across the restart")
    rows_after = surface_rows(await asyncio.to_thread(api_history, State.stored))
    key = lambda rows: sorted((r.get("id"), (r.get("display_metadata") or {}).get("surface_id"), (r.get("display_metadata") or {}).get("revision")) for r in rows)
    note(f"after: ui_surface history rows={key(rows_after)}")
    if key(rows_after) != key(rows_before) or not rows_after:
        problems.append("ui_surface history rows differ after the restart")
    if problems:
        return verdict("s7", "FAIL", "; ".join(problems))
    verdict("s7", "PASS", f"after a test-gateway restart and session.resume, {len(ids)} surface(s) read back with the same revision and content and the history rows are unchanged")


# ── S8 ──────────────────────────────────────────────────────────────────────
async def s8() -> None:
    c = await Client("plain").connect(surfaces=False)
    note(f"client.capabilities (no surfaces key) result: {short((c.caps_result or {}).get('result'))}")
    sid, stored, info = await new_session(c, "ui surfaces smoke: no surface support")
    turn = await run_turn(c, sid, "Show me a card titled 'Disk check' with three metrics (Used 412 GB, Free 88 GB, Health OK; example values). "
                                  "Use the ui_render tool if you have one. If you have no tool named ui_render, begin your reply with the exact "
                                  "words NO UI TOOL and then give the three values as plain text. Also say how many tools you have in total.")
    note(describe_turn(turn))
    for line in turn.tools()[:5]:
        note(f"tool: {line}")
    infos = [p for k, p, _ in c.events if k == "session.info"]
    tools = (infos[-1].get("tools") if infos else None) or info.get("tools") or {}
    names = sorted({n for v in (tools.values() if isinstance(tools, dict) else [tools]) for n in (v if isinstance(v, list) else [])})
    note(f"session.info tools: {len(names)} tool names in {len(tools) if isinstance(tools, dict) else 1} toolsets; "
         f"ui tools among them: {[n for n in names if n in ('ui_render', 'ui_ask', 'canvas_edit')]}; "
         f"ui capability keys: {[x for x in (infos[-1] if infos else info).get('capabilities', []) if x.startswith('ui.')]}")
    listed = await c.ok("ui.surface.list", {"session_id": sid})
    used = [p.get("name") for p in turn.tool_starts if p.get("name") in ("ui_render", "ui_ask", "canvas_edit")]
    await c.close()
    if turn.snapshots or used or listed.get("surfaces"):
        return verdict("s8", "FAIL", f"a client without surfaces still got a surface (tools used {used}, surfaces listed {len(listed.get('surfaces', []))})")
    if not turn.done:
        return verdict("s8", "FAIL", "the turn did not complete")
    verdict("s8", "PASS", f"no ui tool call and no surface; the model answered in text: {short(turn.text, 160)!r}")


# ── S9 ──────────────────────────────────────────────────────────────────────
async def s9() -> None:
    card, canvas = await ensure_card(), await ensure_canvas()
    if card is None or canvas is None:
        return verdict("s9", "NOT DONE", f"need a card and a canvas in the first session (card={bool(card)}, canvas={bool(canvas)})")
    c = await Client("other").connect()
    sid, _, _ = await new_session(c, "ui surfaces smoke: other session")
    checks = {
        "ui.surface.get (card)": ("ui.surface.get", {"session_id": sid, "surface_id": card["surface_id"]}),
        "ui.surface.get (canvas)": ("ui.surface.get", {"session_id": sid, "surface_id": canvas["surface_id"]}),
        "ui.surface.action": ("ui.surface.action", {"session_id": sid, "surface_id": card["surface_id"], "revision": card["revision"],
                                                    "action": (card.get("actions") or ["pick"])[0], "request_id": str(uuid.uuid4()), "context": {}}),
        "ui.canvas.apply": ("ui.canvas.apply", {"session_id": sid, "surface_id": canvas["surface_id"], "base_revision": canvas["revision"],
                                                "request_id": str(uuid.uuid4()), "ops": [{"op": "select", "ids": []}]}),
        "ui.canvas.apply (edit)": ("ui.canvas.apply", {"session_id": sid, "surface_id": canvas["surface_id"], "base_revision": canvas["revision"],
                                                       "request_id": str(uuid.uuid4()), "ops": [{"op": "delete", "id": "n1"}]}),
        "ui.canvas.watch": ("ui.canvas.watch", {"session_id": sid, "surface_id": canvas["surface_id"]}),
    }
    bad = []
    for label, (method, params) in checks.items():
        resp = await c.call(method, params)
        err = resp.get("error") or {}
        note(f"{label} from another session -> {short(err or resp.get('result'))}")
        if (err.get("data") or {}).get("reason") != "unknown_surface":
            bad.append(label)
    listed = await c.ok("ui.surface.list", {"session_id": sid})
    note(f"ui.surface.list of the other session: {len(listed.get('surfaces', []))} surfaces")
    await c.close()
    main = await ensure_main()
    still = (await main.ok("ui.surface.get", {"session_id": State.sid, "surface_id": canvas["surface_id"]}))["surface"]
    note(f"the canvas in its own session is untouched: revision {still.get('revision')} (was {canvas.get('revision')})")
    if bad or listed.get("surfaces") or still.get("revision") != canvas.get("revision"):
        return verdict("s9", "FAIL", f"not refused as unknown_surface: {bad}; other session lists {len(listed.get('surfaces', []))} surfaces")
    verdict("s9", "PASS", f"all {len(checks)} calls naming the first session's surfaces were refused as unknown_surface (4004)")


# ── S10 ─────────────────────────────────────────────────────────────────────
async def s10() -> None:
    try:
        with urllib.request.urlopen("http://127.0.0.1:1234/v1/models", timeout=10) as resp:
            models = [m["id"] for m in json.loads(resp.read())["data"]]
    except Exception as exc:
        return verdict("s10", "NOT DONE", f"LM Studio did not list models: {type(exc).__name__}")
    order = [m for m in ("qwen/qwen3.6-35b-a3b", "qwen/qwen3.6-27b", "google/gemma-4-26b-a4b-qat") if m in models]
    if not order:
        return verdict("s10", "NOT DONE", f"none of the expected tool-capable models is loaded ({len(models)} listed)")
    c = await Client("local").connect()
    model, created = order[0], None
    for model in order[:2]:
        created = await c.call("session.create", {"source": "smoke", "title": "ui surfaces smoke: local provider",
                                                  "provider": "local-lmstudio", "model": model})
        note(f"session.create provider=local-lmstudio model={model} -> "
             f"{short({k: v for k, v in (created.get('result') or {}).items() if k not in ('messages', 'info')} or created.get('error'))}")
        if "result" in created:
            break
    if not created or "result" not in created:
        await c.close()
        return verdict("s10", "NOT DONE", f"session.create refused the provider/model: {short((created or {}).get('error'), 160)}")
    sid, stored = created["result"]["session_id"], created["result"].get("stored_session_id")
    info = created["result"].get("info") or {}
    note(f"session info: model={info.get('model')} provider={info.get('provider')}")
    card, turn, attempts = await render_card(c, sid, CARD_PROMPTS, timeout=600)
    infos = [p for k, p, _ in c.events if k == "session.info"]
    if infos:
        note(f"last session.info: model={infos[-1].get('model')} provider={infos[-1].get('provider')}")
    served = f"model={infos[-1].get('model') if infos else info.get('model')} provider={infos[-1].get('provider') if infos else info.get('provider')}"
    if card is None:
        await c.close()
        return verdict("s10", "FAIL", f"local model produced no card in {attempts} attempt(s) ({served}); last reply: {short(turn.text if turn else '', 160)!r}")
    components = [x.get("component") for m in card["payload"].get("messages", [])
                  for x in (m.get("createSurface") or m.get("updateComponents") or {}).get("components", [])]
    got = await c.call("ui.surface.get", {"session_id": sid, "surface_id": card["surface_id"]})
    rows = surface_rows(await asyncio.to_thread(api_history, stored), card["surface_id"]) if stored else []
    note(f"card {card['surface_id']} revision={card.get('revision')} components={components} get ok={'result' in got} history rows={len(rows)}")
    await c.close()
    if "result" not in got or len(rows) != 1:
        return verdict("s10", "FAIL", f"card drawn but get ok={'result' in got}, history rows={len(rows)} ({served})")
    verdict("s10", "PASS", f"{served} drew a valid card ({components.count('Metric')} Metric components) in {attempts} attempt(s)")


CHECKS = {"s1": s1, "s2": s2, "s3": s3, "s4": s4, "s5": s5, "s6": s6, "s7": s7, "s8": s8, "s9": s9, "s10": s10}


async def run(names: list[str]) -> None:
    for name in names:
        CUR["check"] = name
        out(f"--- {name.upper()} ---")
        try:
            await CHECKS[name]()
        except Exception as exc:  # a broken check is reported, the rest still run
            verdict(name, "FAIL", f"the check itself stopped: {type(exc).__name__}: {short(str(exc), 300)}")
    if State.main is not None:
        try:
            await State.main.close()
        except Exception:
            pass


def write_evidence(path: str, names: list[str]) -> None:
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = ["", f"## Live smoke {stamp}", "", f"Script: scripts/ui_surfaces_live_smoke.py, checks run: {', '.join(names)}. "
             f"Gateway {BASE} (dashboard + socket), {API} (API server).", ""]
    for name in names:
        v, sentence = RESULTS.get(name, ("NOT DONE", "not run"))
        lines.append(f"- {name.upper()}: {v} - {sentence}")
    if S3_TRACE:
        lines += ["", "### S3 hidden-turn event trace", "", "```"] + S3_TRACE + ["```"]
    lines += ["", "### Details", ""]
    for name in names:
        lines.append(f"{name.upper()}:")
        lines += [f"    {d}" for d in DETAILS.get(name, [])]
    with open(os.path.expanduser(path), "a") as fh:
        fh.write("\n".join(lines) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--only", action="append", help="run only this check (s1..s10); may be repeated or comma-separated")
    parser.add_argument("--evidence", help="append a 'Live smoke <date time>' section to this file")
    args = parser.parse_args()
    names = [n.strip().lower() for part in (args.only or []) for n in part.split(",") if n.strip()] or list(CHECKS)
    if unknown := [n for n in names if n not in CHECKS]:
        parser.error(f"unknown check(s): {unknown}")
    if DASH_PORT in FORBIDDEN_PORTS or API_PORT in FORBIDDEN_PORTS:
        parser.error("refusing to run against production ports")
    if http_code(f"{BASE}/api/status") != 200 or http_code(f"{API}/health") != 200:
        out("NOT DONE: the test gateway does not answer on both ports")
        return 2
    asyncio.run(run(names))
    out("=== summary ===")
    for name in names:
        v, sentence = RESULTS.get(name, ("NOT DONE", "not run"))
        out(f"{name.upper()}: {v} - {sentence}")
    if args.evidence:
        write_evidence(args.evidence, names)
    return 0 if all(RESULTS.get(n, ("",))[0] == "PASS" for n in names) else 1


if __name__ == "__main__":
    sys.exit(main())
