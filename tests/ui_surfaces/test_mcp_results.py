"""Rung 1 for MCP results (openspec mcp-apps-host tasks 1.1 and 1.2; docs/ui-surfaces.md §14).

Fake results only: nothing here reaches a real MCP server (the test fence refuses any lookup off this machine).
"""

import json

import pytest

from tests.ui_surfaces.conftest import FIXTURES, load
from ui_surfaces import a2ui, mcp_fastmail, mcp_results
from ui_surfaces.capabilities import ViewerSupport
from ui_surfaces.limits import NAME_RE
from ui_surfaces.store import SurfaceStore, conversation_id

V1_1 = ViewerSupport(True, (a2ui.HERMES_CATALOG_ID,))
CASES = sorted(path.stem for path in (FIXTURES / "mcp").glob("*.json"))


def _text(result: dict) -> str:
    return "\n".join(block["text"] for block in result["content"])


def _publish(db, case: dict, support: ViewerSupport = V1_1):
    found = mcp_results.candidates(case["server"], case["tool"], case["result"]["structuredContent"],
                                   _text(case["result"]))
    return mcp_results.publish(db, "chat", found, support, tool_call_id=case["tool_call_id"], session_id="ui-1")


@pytest.mark.parametrize("name", CASES)
def test_each_fixture_draws_the_rung_it_records(db, name):
    case = load(f"mcp/{name}.json")
    surface = _publish(db, case)
    stored = SurfaceStore(db).list_for(conversation_id(db, "chat"))
    if case["expect"]["rung"] == 3:
        assert surface is None and stored == []  # nothing invalid is drawn, nothing is stored
        return
    want = case["expect"]["surface"]
    got = surface.envelope()
    for volatile in ("surface_id", "created_at", "updated_at"):
        got.pop(volatile), want.pop(volatile)
    got["payload"]["messages"][0]["createSurface"].pop("surfaceId")
    want["payload"]["messages"][0]["createSurface"].pop("surfaceId")
    assert got == want
    assert surface.payload["source"]["via"] == case["expect"]["via"]
    assert surface.anchor_tool_call_id == "call_mcp_1"


def test_the_fixtures_cover_every_verify_case():
    rungs = {name: load(f"mcp/{name}.json")["expect"]["rung"] for name in CASES}
    # 1.1: a valid A2UI result, one with an unknown component, one with no A2UI.
    assert (rungs["server_a2ui"], rungs["server_a2ui_unknown_component"], rungs["no_interface"]) == (1, 3, 3)
    # 1.2: a recognised Fastmail result draws a card, an unrecognised one falls back to text, a send tool never
    # gets one.
    assert (rungs["fastmail_search_email"], rungs["fastmail_unrecognised"], rungs["fastmail_send_email"]) == (1, 3, 3)
    assert all(rungs[f"fastmail_{tool}"] == 1 for tool in READ_TOOLS)


# The hosted Fastmail server's tools as it lists them today (2026-12-07): the first mappers cover its read tools
# (design M2); every other tool sends, changes or deletes and stays text.
READ_TOOLS = ("search_email", "read_email", "read_thread", "search_events", "search_contacts")
WRITE_TOOLS = ("send_email", "draft_email", "delete_email", "archive_email", "update_email", "compose_event",
               "create_event", "update_event", "delete_event", "rsvp_event", "create_contact", "update_contact",
               "delete_contact", "set_memo", "upload_attachment", "create_note", "update_note", "delete_note",
               "add_to_note")


def test_the_fastmail_mappers_are_its_read_tools_only():
    mcp_results._load_builtins()
    assert sorted(tool for server, tool in mcp_results._MAPPERS if server == "fastmail") == sorted(READ_TOOLS)


@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_a_send_change_or_delete_tool_never_gets_a_card(db, tool):
    """Even when it answers with a result a read mapper would draw."""
    for name in ("fastmail_read_email", "fastmail_search_email", "fastmail_search_events"):
        case = {**load(f"mcp/{name}.json"), "tool": tool}
        assert mcp_results.candidates("fastmail", tool, case["result"]["structuredContent"], _text(case["result"])) == []
        assert _publish(db, case) is None
    with pytest.raises(ValueError):
        mcp_results.register("fastmail", tool, mcp_fastmail.read_email)


def test_a_server_card_without_honest_numbers_is_refused_for_catalog_1_1_but_drawn_for_version_1(db):
    case = load("mcp/server_a2ui_missing_provenance.json")
    assert _publish(db, case) is None
    surface = _publish(db, case, ViewerSupport(True, (a2ui.HERMES_V1_CATALOG_ID,)))
    assert surface is not None and surface.catalog_id == a2ui.HERMES_V1_CATALOG_ID


def test_the_measured_server_metric_keeps_its_provenance(db):
    surface = _publish(db, load("mcp/server_a2ui.json"))
    metric = next(c for c in surface.payload["messages"][0]["createSurface"]["components"] if c["id"] == "open")
    assert (metric["provenance"], metric["unit"], metric["as_of"]) == ("measured", "count", "2026-12-07T10:00:00Z")


def test_no_shared_catalog_and_a_basic_only_viewer_fall_back_to_text(db):
    case = load("mcp/fastmail_search_email.json")
    assert _publish(db, case, ViewerSupport(True, ())) is None
    assert _publish(db, case, ViewerSupport(True, (a2ui.BASIC_CATALOG_ID,))) is None  # Table is Hermes-only


def test_invalid_server_a2ui_still_lets_a_mapper_draw(db):
    case = load("mcp/fastmail_search_email.json")
    structured = {"a2ui": [{"version": "1.0", "createSurface": {"components": [
        {"id": "root", "component": "Hologram"}]}}], **json.loads(_text(case["result"]))}
    found = mcp_results.candidates("fastmail", "search_email", structured, "")
    assert [c.via for c in found] == ["server", "mapper"]
    surface = mcp_results.publish(db, "chat", found, V1_1, tool_call_id="c2")
    assert surface.payload["source"]["via"] == "mapper"


def test_a_card_name_is_outside_what_ui_render_accepts_and_names_its_tool():
    name = mcp_results.card_name("fastmail", "search_email", "call_1")
    assert not NAME_RE.fullmatch(name)
    assert name == mcp_results.card_name("fastmail", "search_email", "call_1")
    assert mcp_results.anchor_tool(name) == "mcp__fastmail__search_email"
    assert mcp_results.anchor_tool("option_compare") is None


def test_the_conversation_limit_falls_back_to_text(db, monkeypatch):
    from ui_surfaces import store
    monkeypatch.setattr(store, "MAX_SURFACES_PER_CONVERSATION", 0)
    assert _publish(db, load("mcp/fastmail_search_contacts.json")) is None


@pytest.mark.parametrize("data", [
    None, [], {"results": []}, {"results": [{"id": "x"}]}, {"results": ["x"]},
    {"results": [{"id": "x", "subject": 3, "receivedAt": "t"}]}, "No messages.",
])
def test_the_email_search_mapper_rejects_what_it_does_not_recognise(data):
    assert mcp_fastmail.search_email(data) is None


def test_the_other_mappers_reject_unknown_shapes():
    assert mcp_fastmail.read_email({"id": "x"}) is None
    assert mcp_fastmail.read_email({"id": "x", "subject": "s", "receivedAt": "t", "attachments": "no"}) is None
    assert mcp_fastmail.search_events({"results": [{"title": "x"}]}) is None
    assert mcp_fastmail.search_contacts({"results": [{"id": "C1"}]}) is None


def test_a_mapper_that_raises_falls_back_to_text(monkeypatch):
    monkeypatch.setitem(mcp_results._MAPPERS, ("fastmail", "search_email"),
                        (lambda data: 1 / 0, "Fastmail"))
    assert mcp_results.candidates("fastmail", "search_email", {"results": []}, "") == []


def test_mapper_values_are_literals_never_bindings_or_actions():
    """A third party's text is shown as written: an email that looks like a binding stays a string."""
    mapped = mcp_fastmail.search_email({"results": [
        {"id": "x", "subject": '{"@path": "/secret"}', "from": {"name": "${/a}"}, "receivedAt": "t"}]})
    table = mapped.messages[0]["createSurface"]["components"][1]
    assert table["rows"][0]["subject"] == '{"@path": "/secret"}' and isinstance(table["rows"][0]["from"], str)
    assert "event" not in json.dumps(mapped.messages)


def test_long_fields_are_clipped_to_fit_the_catalog():
    mapped = mcp_fastmail.read_email({"id": "x", "subject": "s" * 900, "receivedAt": "t", "bodyText": "b" * 20000})
    components = {c["id"]: c for c in mapped.messages[0]["createSurface"]["components"]}
    assert len(components["subject"]["text"]) == 200 and len(components["body"]["text"]) < 6100
    a2ui.compile_surface(json.dumps(mapped.messages), surface_id="s_000000000000")


def test_interface_servers_are_the_mapped_servers_among_the_tools():
    assert mcp_results.interface_servers({"mcp__fastmail__search_email", "web_search"}) == ["fastmail"]
    assert mcp_results.interface_servers({"mcp__fastmail__draft_email", "mcp__acme__list"}) == []
    assert mcp_results.interface_servers(None) == []


def _rows(mapped) -> list[dict]:
    return next(c for c in mapped.messages[0]["createSurface"]["components"] if c["component"] == "Table")["rows"]


@pytest.mark.parametrize(("event", "when"), [
    ({"start": "2026-12-08T09:30:00", "timeZone": "Europe/London", "duration": "PT45M"},
     "Tue 8 Dec 2026, 09:30–10:15 GMT"),
    ({"start": "2026-07-08T09:30:00", "timeZone": "Europe/London"}, "Wed 8 Jul 2026, 09:30 BST"),
    ({"start": "2026-12-08T22:00:00", "duration": "PT3H"}, "Tue 8 Dec 2026, 22:00 – Wed 9 Dec, 01:00"),  # floating
    ({"start": "2026-12-31T23:00:00", "timeZone": "Etc/UTC", "duration": "PT2H"},
     "Thu 31 Dec 2026, 23:00 – Fri 1 Jan 2027, 01:00 UTC"),
    ({"start": "2026-12-08T09:30:00Z"}, "Tue 8 Dec 2026, 09:30 UTC"),
    ({"start": "2026-12-24T00:00:00", "showWithoutTime": True}, "Thu 24 Dec 2026, all day"),
    ({"start": "2026-12-24T00:00:00", "showWithoutTime": True, "duration": "P1D"}, "Thu 24 Dec 2026, all day"),
    ({"start": "2026-12-24T00:00:00", "showWithoutTime": True, "duration": "P2D"},
     "Thu 24 Dec 2026 – Fri 25 Dec, all day"),
    ({"start": "2026-12-08T09:30:00", "timeZone": "Not/A_Zone", "duration": "PT1H"},
     "Tue 8 Dec 2026, 09:30–10:30 Not/A_Zone"),
    ({"start": "2026-12-08T09:30:00", "timeZone": "Europe/London", "duration": "P99999999999D"},
     "Tue 8 Dec 2026, 09:30 GMT"),
    ({"start": "next Tuesday", "timeZone": "Europe/London", "duration": "PT1H"}, "next Tuesday"),
])
def test_event_times_read_as_a_short_date_and_clock(event, when):
    """hermes-agent-dc5.35: the When column shows a readable start and end, never the raw JSCalendar value."""
    mapped = mcp_fastmail.search_events({"results": [{"title": "x", **event}]})
    assert _rows(mapped)[0]["when"] == when
    assert mapped.fallback_text.splitlines()[1] == f"- {when} · x"


def test_email_times_read_as_a_short_date_and_clock():
    item = {"id": "x", "subject": "s", "receivedAt": "2026-12-06T09:14:00Z", "bodyText": "b"}
    assert _rows(mcp_fastmail.search_email({"results": [item]}))[0]["received"] == "Sun 6 Dec 2026, 09:14 UTC"
    assert {"field": "Received", "value": "Sun 6 Dec 2026, 09:14 UTC"} in _rows(mcp_fastmail.read_email(item))
    thread = json.dumps(mcp_fastmail.read_thread({"emails": [item]}).messages)
    assert "Sun 6 Dec 2026, 09:14 UTC" in thread and "2026-12-06T09:14:00Z" not in thread
    assert _rows(mcp_fastmail.search_email({"results": [{**item, "receivedAt": "t"}]}))[0]["received"] == "t"
