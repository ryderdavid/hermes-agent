"""Viewer capability negotiation: what one connection advertised, and the session-level answer over
every attached viewer."""

from types import SimpleNamespace

from ui_surfaces import capabilities as caps
from ui_surfaces.limits import MAX_PAYLOAD_BYTES

HERMES, BASIC = "https://example.org/hermes.json", "https://example.org/basic.json"


def _viewer(surfaces=None):
    transport = SimpleNamespace()
    if surfaces is not None:
        caps.advertise(transport, surfaces)
    return transport


def _a2ui(catalogs=(HERMES,), versions=("1.0",), limit=None, **extra):
    advert = {"schema": 1, "renderers": {"a2ui": {"versions": list(versions), "catalogs": list(catalogs)}}, **extra}
    return {**advert, "max_payload_bytes": limit} if limit is not None else advert


def test_one_connections_advertisement_is_parsed_defensively():
    parsed = caps.parse_client_surfaces({**_a2ui(limit=1000), "future_key": {"x": 1}})
    assert parsed.renderers["a2ui"] == caps.RendererSupport(("1.0",), (HERMES,)) and parsed.max_payload_bytes == 1000

    assert caps.parse_client_surfaces(None) is None
    assert caps.parse_client_surfaces({"schema": 2, "renderers": {"a2ui": {"versions": ["1.0"]}}}) is None
    assert caps.parse_client_surfaces({"schema": 1, "renderers": {}}) is None
    assert caps.parse_client_surfaces({"schema": 1, "renderers": {"a2ui": {"versions": []}}}) is None
    assert caps.parse_client_surfaces("yes") is None
    # A limit above the gateway's, or a nonsense one, never raises the gateway's own.
    assert caps.parse_client_surfaces(_a2ui(limit=10**9)).max_payload_bytes == MAX_PAYLOAD_BYTES
    assert caps.parse_client_surfaces(_a2ui(limit=-5)).max_payload_bytes == MAX_PAYLOAD_BYTES
    assert caps.parse_client_surfaces(_a2ui(limit=True)).max_payload_bytes == MAX_PAYLOAD_BYTES


def test_an_advertisement_lives_on_its_connection_and_can_be_withdrawn():
    viewer = _viewer(_a2ui())
    assert caps.advertised(viewer) is not None and caps.any_advertised([_viewer(), viewer])

    caps.advertise(viewer, None)

    assert caps.advertised(viewer) is None and not caps.any_advertised([viewer])
    assert caps.advertise(object(), _a2ui()) is None  # a transport that cannot carry one supports none


def test_capable_incapable_and_mixed_viewers():
    capable, plain = _viewer(_a2ui()), _viewer()

    assert caps.viewer_support([capable], "a2ui", "1.0") == caps.ViewerSupport(
        True, (HERMES,), MAX_PAYLOAD_BYTES, viewers=1, capable=1)
    assert caps.viewer_support([plain], "a2ui", "1.0") == caps.ViewerSupport(False, viewers=1)
    assert caps.viewer_support([], "a2ui", "1.0") == caps.ViewerSupport(False)
    mixed = caps.viewer_support([plain, capable], "a2ui", "1.0")
    assert (mixed.can_draw, mixed.viewers, mixed.capable, mixed.catalogs) == (True, 2, 1, (HERMES,))


def test_renderer_and_version_must_both_match():
    viewer = _viewer({"schema": 1, "renderers": {"canvas": {"versions": ["1"]},
                                                 "a2ui": {"versions": ["0.9"], "catalogs": [HERMES]}}})
    assert not caps.viewer_support([viewer], "a2ui", "1.0").can_draw
    assert caps.viewer_support([viewer], "canvas", "1").can_draw
    assert caps.any_advertised([viewer])


def test_several_capable_viewers_share_catalogs_and_the_smallest_limit():
    phone = _viewer(_a2ui(catalogs=(HERMES, BASIC), limit=100_000))
    tablet = _viewer(_a2ui(catalogs=(BASIC,), limit=50_000))

    support = caps.viewer_support([phone, tablet, _viewer()], "a2ui", "1.0")

    assert (support.can_draw, support.catalogs, support.max_payload_bytes) == (True, (BASIC,), 50_000)
    assert (support.viewers, support.capable) == (3, 2)
    disjoint = caps.viewer_support([_viewer(_a2ui(catalogs=(HERMES,))), tablet], "a2ui", "1.0")
    assert disjoint.can_draw and disjoint.catalogs == ()


def test_only_a_viewer_that_draws_cards_gets_the_card_tools():
    """A viewer that hosts only MCP App views (Hermes.app's desktop host) advertises surfaces but cannot draw
    what ui_render writes, so the card tools are not offered to it (hermes-agent-dc5.18)."""
    mcp_only = _viewer({"schema": 1, "renderers": {"mcp_app": {"versions": ["1"]}}})
    assert caps.any_advertised([mcp_only])
    assert not caps.draws_cards([mcp_only])
    assert caps.draws_cards([mcp_only, _viewer(_a2ui())])
    vega = _viewer({"schema": 1, "renderers": {"vega_lite": {"versions": ["5"]}}})
    assert caps.draws_cards([vega])
    assert not caps.draws_cards([_viewer(), mcp_only])
