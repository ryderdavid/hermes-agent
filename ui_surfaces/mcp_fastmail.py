"""Rung 1 mappers for Fastmail's hosted MCP server (openspec mcp-apps-host, design M2; docs/ui-surfaces.md §14).

Fastmail's server (``https://api.fastmail.com/mcp``) sends no A2UI and Hermes cannot make it, so these turn
five known read results into Hermes catalog cards: email search, one email, one thread, calendar events and
contacts (owner decision 2026-12-06, design M2). Tools that send, change or delete never get a card. The shapes are the ones the tools' own descriptions state (JMAP names: ``subject``,
``receivedAt``, ``preview``; ``{results, hasMore}``); fields the descriptions leave open, such as the shape of
``from`` or of an event's ``locations``, are read in every form seen in JMAP, JSCalendar and JSContact.

A result that does not match is not drawn (``None``): the user sees the tool's text. Every value comes from a
third party, so it is only ever a plain string literal in a component, never a binding, a function call or an
action, and the cards carry no actions. No card shows a Chart, Metric or Sparkline, so none needs the
catalog 1.1 honesty fields. Times read as a short date and clock in the zone the server gave (``_when``); a
value that does not parse is shown as given.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .mcp_results import Mapped, register

SERVER = "fastmail"
LABEL = "Fastmail"
_CELL_CHARS = 200  # a Table cell takes 500; a row stays one readable line
_BODY_CHARS = 6000
_FALLBACK_ROWS = 10


def _clip(value: Any, limit: int = _CELL_CHARS) -> str:
    text = " ".join(str(value).split()) if value is not None else ""
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _address(value: Any) -> str:
    """One sender or recipient list: a string, ``{name, email}``, or a list of either."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        name, email = value.get("name"), value.get("email") or value.get("address")
        return f"{name} <{email}>" if name and email else str(name or email or "")
    if isinstance(value, list):
        return ", ".join(part for part in map(_address, value) if part)
    return ""


def _is_text(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _results(data: Any, *keys: str) -> list | None:
    """The result list: ``data`` itself, or under the first of *keys* it has. ``None`` unless every item is an object."""
    items = data if isinstance(data, list) else next(
        (data[key] for key in keys if isinstance(data, dict) and isinstance(data.get(key), list)), None)
    if not items or not all(isinstance(item, dict) for item in items):
        return None
    return items


def _table(columns: list[tuple[str, str]], rows: list[dict], caption: str = "") -> dict:
    table = {"id": "table", "component": "Table", "columns": [{"key": k, "label": label} for k, label in columns],
             "rows": rows}
    if caption:
        table["caption"] = caption
    return table


def _messages(components: list[dict]) -> list[dict]:
    """One ``createSurface`` holding *components*, the first of which is the root's only child."""
    root = {"id": "root", "component": "Card", "child": components[0]["id"]}
    return [{"version": "1.0", "createSurface": {"surfaceId": "pending", "catalogId": "pending",
                                                 "components": [root, *components]}}]


def _fallback(head: str, lines: list[str]) -> str:
    shown = [f"- {line}" for line in lines[:_FALLBACK_ROWS]]
    if len(lines) > _FALLBACK_ROWS:
        shown.append(f"- and {len(lines) - _FALLBACK_ROWS} more")
    return "\n".join([head, *shown])


def _more(data: Any) -> bool:
    return isinstance(data, dict) and data.get("hasMore") is True


_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_DURATION = re.compile(r"^-?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def _day(moment: datetime, year: bool = True) -> str:
    """``Tue 8 Dec 2026``; English names whatever the locale, as the rest of the card's words are."""
    text = f"{_DAYS[moment.weekday()]} {moment.day} {_MONTHS[moment.month - 1]}"
    return f"{text} {moment.year}" if year else text


def _span(value: Any) -> timedelta | None:
    """A positive ISO 8601 duration (``PT45M``) as a timedelta; ``None`` for anything else."""
    match = _DURATION.match(value) if isinstance(value, str) and not value.startswith("-") else None
    if not match or not any(match.groups()):
        return None
    weeks, days, hours, minutes, seconds = (int(n or 0) for n in match.groups())
    try:
        span = timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)
    except OverflowError:
        return None
    return span if span > timedelta(0) else None


def _zone(moment: datetime, zone: Any) -> str:
    """The zone label: the value's own offset (``UTC``), the JSCalendar ``timeZone``'s abbreviation (``GMT``),
    nothing for a floating time, or the zone id as given when the zone is unknown."""
    if moment.tzinfo is not None:
        return moment.tzname() or ""
    if not isinstance(zone, str) or not zone:
        return ""
    try:
        return moment.replace(tzinfo=ZoneInfo(zone)).tzname() or zone
    except (KeyError, ValueError, OSError):  # ZoneInfoNotFoundError is a KeyError
        return _clip(zone, 40)


def _when(value: Any, zone: Any = None, duration: Any = None, all_day: bool = False) -> str:
    """A start (JSCalendar ``start`` + ``timeZone``, or a JMAP UTC time) as ``Tue 8 Dec 2026, 09:30–10:15 GMT``.

    The end shows when *duration* gives one; an all-day event reads ``Thu 24 Dec 2026 – Fri 25 Dec, all day``.
    The clock stays in the zone the server gave: the gateway does not know where the phone is. A value that
    does not parse is returned as given."""
    try:
        moment = datetime.fromisoformat(value.strip()) if isinstance(value, str) else None
    except ValueError:
        moment = None
    if moment is None:
        return _clip(value, 60)
    span = _span(duration)
    try:
        end = moment + span if span else None
    except OverflowError:
        end = None
    if all_day:
        last = end - timedelta(days=1) if end else moment  # the end is exclusive: P1D is one day
        days = _day(moment) if last.date() <= moment.date() else \
            f"{_day(moment)} – {_day(last, year=last.year != moment.year)}"
        return f"{days}, all day"
    text = f"{_day(moment)}, {moment.hour:02d}:{moment.minute:02d}"
    if end and end.date() == moment.date():
        text += f"–{end.hour:02d}:{end.minute:02d}"
    elif end:
        text += f" – {_day(end, year=end.year != moment.year)}, {end.hour:02d}:{end.minute:02d}"
    return _clip(f"{text} {_zone(moment, zone)}".strip(), 60)


def search_email(data: Any) -> Mapped | None:
    items = _results(data, "results")
    if items is None or not all(isinstance(item.get("id"), str) and _is_text(item.get("subject"))
                                and isinstance(item.get("receivedAt"), str) for item in items):
        return None
    rows = [{"from": _clip(_address(item.get("from"))), "subject": _clip(item.get("subject") or "(no subject)"),
             "received": _when(item["receivedAt"])} for item in items]
    count = f"{len(rows)} message{'s' if len(rows) != 1 else ''}"
    caption = count + ("; more match" if _more(data) else "")
    return Mapped(
        title="Email search", fallback_text=_fallback(f"{LABEL} email search: {caption}.",
                                                      [f"{r['received']} · {r['from']} · {r['subject']}" for r in rows]),
        messages=_messages([_table([("from", "From"), ("subject", "Subject"), ("received", "Received")], rows,
                                   caption)]))


def read_email(data: Any) -> Mapped | None:
    if not (isinstance(data, dict) and isinstance(data.get("id"), str) and _is_text(data.get("subject"))
            and isinstance(data.get("receivedAt"), str) and _is_text(data.get("bodyText"))):
        return None
    attachments = data.get("attachments") or []
    if not isinstance(attachments, list) or not all(isinstance(a, dict) for a in attachments):
        return None
    subject = _clip(data.get("subject") or "(no subject)")
    fields = [("From", _address(data.get("from"))), ("To", _address(data.get("to"))),
              ("Cc", _address(data.get("cc"))), ("Received", _when(data["receivedAt"]))]
    header = [{"field": name, "value": _clip(value)} for name, value in fields if value]
    body = str(data.get("bodyText") or "").strip()
    if len(body) > _BODY_CHARS:
        body = body[:_BODY_CHARS].rstrip() + "\n\n[Shortened here; the full text is in the reply.]"
    components = [{"id": "column", "component": "Column", "children": ["subject", "header", "body"]},
                  {"id": "subject", "component": "Text", "text": subject},
                  {"id": "header", "component": "Table", "columns": [{"key": "field", "label": "Field"},
                                                                     {"key": "value", "label": "Value"}],
                   "rows": header},
                  {"id": "body", "component": "Text", "text": body or "(no text)"}]
    if attachments:
        components[0]["children"].append("attachments")
        components.append({
            "id": "attachments", "component": "Table",
            "columns": [{"key": "name", "label": "Attachment"}, {"key": "type", "label": "Type"},
                        {"key": "size", "label": "Bytes", "align": "end", "format": "number"}],
            "rows": [{"name": _clip(a.get("name") or "(unnamed)"), "type": _clip(a.get("type"), 80),
                      "size": a["size"] if isinstance(a.get("size"), (int, float)) and not isinstance(a.get("size"), bool)
                      else None} for a in attachments]})
    lines = [f"{name}: {_clip(value)}" for name, value in fields if value]
    if attachments:
        lines.append(f"{len(attachments)} attachment{'s' if len(attachments) != 1 else ''}")
    return Mapped(title="Email", fallback_text=_fallback(f"{LABEL} email: {subject}", lines),
                  messages=_messages(components))


_THREAD_MESSAGES = 20
_THREAD_BODY_CHARS = 1500


def _is_email(item: Any) -> bool:
    return (isinstance(item, dict) and isinstance(item.get("id"), str) and _is_text(item.get("subject"))
            and isinstance(item.get("receivedAt"), str) and _is_text(item.get("bodyText")))


def read_thread(data: Any) -> Mapped | None:
    items = _results(data, "emails", "results", "messages")
    if items is None or not all(map(_is_email, items)):
        return None
    subject = _clip(items[0].get("subject") or "(no subject)")
    shown = items[-_THREAD_MESSAGES:]  # oldest first, as the server sorts them; the latest are kept
    children, components = ["subject"], [{"id": "subject", "component": "Text", "text": subject}]
    if len(items) > len(shown):
        children.append("earlier")
        components.append({"id": "earlier", "component": "Text", "variant": "caption",
                           "text": f"{len(items) - len(shown)} earlier messages are in the reply."})
    for n, item in enumerate(shown):
        body = str(item.get("bodyText") or "").strip()
        if len(body) > _THREAD_BODY_CHARS:
            body = body[:_THREAD_BODY_CHARS].rstrip() + " …"
        children += [f"rule{n}", f"head{n}", f"body{n}"]
        components += [{"id": f"rule{n}", "component": "Divider"},
                       {"id": f"head{n}", "component": "Text", "variant": "caption",
                        "text": _clip(f"{_address(item.get('from')) or '(unknown sender)'} · {_when(item['receivedAt'])}")},
                       {"id": f"body{n}", "component": "Text", "text": body or "(no text)"}]
    count = f"{len(items)} message{'s' if len(items) != 1 else ''}"
    return Mapped(title="Email thread",
                  fallback_text=_fallback(f"{LABEL} thread: {subject} ({count}).",
                                          [f"{_when(item['receivedAt'])} · {_clip(_address(item.get('from')))}" for item in items]),
                  messages=_messages([{"id": "column", "component": "Column", "children": children}, *components]))


def _duration(value: Any) -> str:
    """An ISO 8601 duration (``PT1H30M``) in words; anything else as given."""
    match = _DURATION.match(value) if isinstance(value, str) else None
    if not match or not any(match.groups()):
        return _clip(value, 40)
    parts = [f"{n} {unit}" for n, unit in zip(match.groups(), ("w", "d", "h", "min", "s")) if n and int(n)]
    return " ".join(parts) or "0 min"


def _location(value: Any) -> str:
    """JSCalendar ``locations`` (a map of ``{name}``), a list of them, or a plain string."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return ", ".join(str(v.get("name")) if isinstance(v, dict) and v.get("name") else str(v)
                         for v in value if isinstance(v, (dict, str)) and (not isinstance(v, dict) or v.get("name")))
    return ""


def search_events(data: Any) -> Mapped | None:
    items = _results(data, "results", "events")
    if items is None or not all(_is_text(item.get("title")) and isinstance(item.get("start"), str)
                                for item in items):
        return None
    rows = []
    for item in items:
        rows.append({"when": _when(item["start"], item.get("timeZone"), item.get("duration"),
                                   item.get("showWithoutTime") is True), "title": _clip(item.get("title") or "(untitled)"),
                     "length": "all day" if item.get("showWithoutTime") is True and not item.get("duration")
                     else _duration(item.get("duration")),
                     "where": _clip(_location(item.get("locations")))})
    count = f"{len(rows)} event{'s' if len(rows) != 1 else ''}"
    return Mapped(
        title="Calendar", fallback_text=_fallback(f"{LABEL} calendar: {count}.",
                                                  [f"{r['when']} · {r['title']}" + (f" · {r['where']}" if r["where"] else "")
                                                   for r in rows]),
        messages=_messages([_table([("when", "When"), ("title", "Event"), ("length", "Length"), ("where", "Where")],
                                   rows, count + ("; more match" if _more(data) else ""))]))


def _name(value: Any) -> str:
    """A contact name: a string, ``{full}``, ``{given, surname}`` or JSContact ``components``."""
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    if isinstance(value.get("full"), str):
        return value["full"]
    if isinstance(value.get("components"), list):
        return " ".join(str(c.get("value")) for c in value["components"] if isinstance(c, dict) and c.get("value"))
    return " ".join(str(value[k]) for k in ("given", "surname") if isinstance(value.get(k), str))


def _first(value: Any, *keys: str) -> str:
    """The first entry of a list or map of strings or objects (JSContact ``emails``: ``{id: {address}}``)."""
    if isinstance(value, dict):
        value = list(value.values())
    for entry in value if isinstance(value, list) else [value]:
        if isinstance(entry, str) and entry:
            return entry
        if isinstance(entry, dict):
            found = next((entry[k] for k in keys if isinstance(entry.get(k), str) and entry[k]), "")
            if found:
                return found
    return ""


def search_contacts(data: Any) -> Mapped | None:
    items = _results(data, "results")
    if items is None:
        return None
    rows = [{"name": _clip(_name(item.get("name"))), "email": _clip(_first(item.get("emails"), "address", "email", "value")),
             "phone": _clip(_first(item.get("phones"), "number", "phone", "value"), 60),
             "org": _clip(_first(item.get("organization") or item.get("organizations"), "name"))} for item in items]
    if not all(row["name"] or row["email"] for row in rows):
        return None
    count = f"{len(rows)} contact{'s' if len(rows) != 1 else ''}"
    return Mapped(
        title="Contacts", fallback_text=_fallback(f"{LABEL} contacts: {count}.",
                                                  [" · ".join(v for v in r.values() if v) for r in rows]),
        messages=_messages([_table([("name", "Name"), ("email", "Email"), ("phone", "Phone"), ("org", "Organization")],
                                   rows, count + ("; more match" if _more(data) else ""))]))


# Read tools only (design M2): a tool that sends, changes or deletes stays text and keeps the approval flow,
# and ``mcp_results.register`` refuses one.
for _tool, _mapper in (("search_email", search_email), ("read_email", read_email), ("read_thread", read_thread),
                       ("search_events", search_events), ("search_contacts", search_contacts)):
    register(SERVER, _tool, _mapper, label=LABEL)
