"""Rung 1 mappers for Fastmail's hosted MCP server (openspec mcp-apps-host, design M2; docs/ui-surfaces.md §14).

Fastmail's server (``https://api.fastmail.com/mcp``) sends no A2UI and Hermes cannot make it, so these turn
five known read results into Hermes catalog cards: email search, one email, one thread, calendar events and
contacts (owner decision 2026-12-06, design M2). Tools that send, change or delete never get a card. The shapes are the ones the tools' own descriptions state (JMAP names: ``subject``,
``receivedAt``, ``preview``; ``{results, hasMore}``); fields the descriptions leave open, such as the shape of
``from`` or of an event's ``locations``, are read in every form seen in JMAP, JSCalendar and JSContact.

A result that does not match is not drawn (``None``): the user sees the tool's text. Every value comes from a
third party, so it is only ever a plain string literal in a component, never a binding, a function call or an
action, and the cards carry no actions. No card shows a Chart, Metric or Sparkline, so none needs the
catalog 1.1 honesty fields; times are shown as the server gave them.
"""

from __future__ import annotations

import re
from typing import Any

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


def search_email(data: Any) -> Mapped | None:
    items = _results(data, "results")
    if items is None or not all(isinstance(item.get("id"), str) and _is_text(item.get("subject"))
                                and isinstance(item.get("receivedAt"), str) for item in items):
        return None
    rows = [{"from": _clip(_address(item.get("from"))), "subject": _clip(item.get("subject") or "(no subject)"),
             "received": _clip(item["receivedAt"], 40)} for item in items]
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
              ("Cc", _address(data.get("cc"))), ("Received", data["receivedAt"])]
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
                        "text": _clip(f"{_address(item.get('from')) or '(unknown sender)'} · {item['receivedAt']}")},
                       {"id": f"body{n}", "component": "Text", "text": body or "(no text)"}]
    count = f"{len(items)} message{'s' if len(items) != 1 else ''}"
    return Mapped(title="Email thread",
                  fallback_text=_fallback(f"{LABEL} thread: {subject} ({count}).",
                                          [f"{item['receivedAt']} · {_clip(_address(item.get('from')))}" for item in items]),
                  messages=_messages([{"id": "column", "component": "Column", "children": children}, *components]))


_DURATION = re.compile(r"^-?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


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
        zone = item.get("timeZone") if isinstance(item.get("timeZone"), str) else ""
        when = item["start"][:10] if item.get("showWithoutTime") is True else item["start"]
        rows.append({"when": _clip(f"{when} {zone}".strip(), 60), "title": _clip(item.get("title") or "(untitled)"),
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
