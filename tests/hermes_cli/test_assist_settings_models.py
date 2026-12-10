"""Assist settings and model choice (OpenSpec ``assist-service``): config ``assist:`` in and out, and
which models the service uses by default (subscription first, never a metered model unasked)."""

from __future__ import annotations

import pytest

from hermes_cli.assist import models, settings

SUB = models.SUBSCRIPTION_PROVIDERS[0]
ROWS = [
    {"slug": "openrouter", "name": "OpenRouter", "models": ["vendor/big-opus", "vendor/tiny-flash"]},
    {"slug": SUB, "name": "Sub", "models": ["claude-sonnet-9[1m]", "claude-haiku-9[1m]", "claude-opus-9[1m]"]},
    {"slug": "antigravity", "name": "Antigravity", "models": ["gemini-x"]},
]


def test_defaults_when_nothing_is_configured(tmp_path):
    payload = settings.settings_payload({}, [])
    assert payload == {
        "route": {"quick_model": None, "judge_model": None, "candidates": []},
        "enrich": {"eagerness": 2},
        "capture": {"mode": "off", "wiki_path": "", "available": False},
        "drift": {"available": False},
        "mindmap": {"folder": "Mind Maps", "available": False},
    }


def test_changes_round_trip_through_config(tmp_path):
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    updates = settings.validate_changes({
        "route": {"quick_model": {"provider": "p", "id": "m"}, "judge_model": None, "candidates": [{"x": 1}]},
        "enrich": {"eagerness": 4},
        "capture": {"mode": "suggest", "wiki_path": str(wiki), "available": False},
        "drift": {"available": True},
        "mindmap": {"folder": "Maps"},
    })
    assert updates == {
        "assist.route.quick_model": {"provider": "p", "id": "m", "label": "m"},
        "assist.route.judge_model": None,
        "assist.enrich.eagerness": 4,
        "assist.capture.mode": "suggest",
        "assist.capture.wiki_path": str(wiki.resolve()),
        "assist.mindmap.folder": "Maps",
    }
    cfg: dict = {}
    for dotted, value in updates.items():
        node = cfg
        *parents, leaf = dotted.split(".")
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = value
    payload = settings.settings_payload(cfg, [])
    assert payload["route"]["quick_model"] == {"provider": "p", "id": "m", "label": "m"}
    assert payload["route"]["judge_model"] is None
    assert payload["enrich"] == {"eagerness": 4}
    assert payload["capture"] == {"mode": "suggest", "wiki_path": str(wiki.resolve()), "available": True}
    assert payload["mindmap"] == {"folder": "Maps", "available": True}
    assert payload["drift"] == {"available": False}
    assert settings.settings_payload(cfg, [], can_judge=True)["drift"] == {"available": True}


@pytest.mark.parametrize("body", [
    {},
    {"drift": {"available": True}},                       # read-only fields alone change nothing
    {"enrich": {"eagerness": 5}},
    {"enrich": {"eagerness": True}},
    {"capture": {"mode": "always"}},
    {"capture": {"wiki_path": "relative/path"}},
    {"mindmap": {"folder": "a/b"}},
    {"mindmap": {"folder": ".hidden"}},
    {"route": {"quick_model": {"provider": "p"}}},
])
def test_bad_changes_are_refused(body):
    with pytest.raises(settings.SettingsError):
        settings.validate_changes(body)


def test_a_wiki_path_that_is_not_a_folder_is_refused_and_reads_as_unavailable(tmp_path):
    with pytest.raises(settings.SettingsError):
        settings.validate_changes({"capture": {"wiki_path": str(tmp_path / "missing")}})
    cfg = {"assist": {"capture": {"wiki_path": str(tmp_path / "missing")}}}
    assert settings.wiki_root(cfg) is None
    assert settings.settings_payload(cfg, [])["capture"]["available"] is False


def test_out_of_range_stored_values_read_as_defaults():
    cfg = {"assist": {"enrich": {"eagerness": 9}, "capture": {"mode": "x", "inbox": "../up"},
                      "mindmap": {"folder": "a/b"}}}
    assert settings.eagerness(cfg) == 2
    assert settings.capture_mode(cfg) == "off"
    assert settings.inbox_folder(cfg) == "_raw"
    assert settings.mindmap_folder(cfg) == "Mind Maps"


def test_candidates_put_subscription_first_and_never_list_antigravity():
    found = models.build_candidates(ROWS)
    assert [c["provider"] for c in found[:3]] == [SUB] * 3
    assert all(c["subscription"] for c in found[:3]) and not any(c["subscription"] for c in found[3:])
    assert "antigravity" not in {c["provider"] for c in found}
    speeds = {c["id"]: c["speed"] for c in found}
    assert speeds["claude-haiku-9[1m]"] == "fast" and speeds["claude-opus-9[1m]"] == "deep"
    assert speeds["claude-sonnet-9[1m]"] == "balanced"
    # Metered providers list their fastest models first.
    assert next(c["id"] for c in found if c["provider"] == "openrouter") == "vendor/tiny-flash"
    assert all(set(c) == {"provider", "id", "label", "subscription", "speed", "available"} for c in found)


def test_default_picks_are_subscription_models():
    found = models.build_candidates(ROWS)
    routes = models.resolve_routes({}, found, lambda provider: "claude-sonnet-9[1m]")
    assert (routes.quick["provider"], routes.quick["id"]) == (SUB, "claude-haiku-9[1m]")
    assert routes.judge == routes.quick
    assert (routes.write["provider"], routes.write["id"]) == (SUB, "claude-sonnet-9[1m]")
    assert routes.can(models.JUDGE_TASK) and routes.can(models.WRITE_TASK)


def test_no_subscription_means_no_default_model_even_with_metered_ones():
    found = models.build_candidates([ROWS[0]])
    routes = models.resolve_routes({}, found)
    assert routes.quick is None and routes.judge is None and routes.write is None
    assert not routes.can(models.JUDGE_TASK) and not routes.can(models.WRITE_TASK)


def test_the_owner_can_name_a_metered_model_and_pin_the_tasks():
    found = models.build_candidates([ROWS[0]])
    cfg = {"assist": {"route": {"quick_model": {"provider": "openrouter", "id": "vendor/tiny-flash"}}},
           "auxiliary": {"assist_write": {"provider": "openrouter", "model": "vendor/big-opus"},
                         "assist_judge": {"provider": "auto", "model": ""}}}
    routes = models.resolve_routes(cfg, found)
    assert routes.quick["id"] == "vendor/tiny-flash" and routes.judge["id"] == "vendor/tiny-flash"
    # A pinned task is left to call_llm's own resolution of auxiliary.<task>.
    assert routes.write is None and routes.write_pinned and routes.can(models.WRITE_TASK)
    assert not routes.judge_pinned


def test_a_configured_model_nobody_offers_is_listed_as_unavailable():
    gone = {"provider": SUB, "id": "claude-retired-1", "label": "Retired"}
    found = models.build_candidates(ROWS, [gone, None])
    row = [c for c in found if c["id"] == "claude-retired-1"]
    assert row == [{"provider": SUB, "id": "claude-retired-1", "label": "Retired", "subscription": True,
                    "speed": "balanced", "available": False}]


def test_labels_read_like_names():
    assert models.model_label(SUB, "claude-haiku-5-5[1m]") == "Haiku 5.5 · Claude subscription"
    assert models.model_label("openrouter", "openai/gpt-6-mini", "OpenRouter") == "GPT 6 Mini · OpenRouter"
