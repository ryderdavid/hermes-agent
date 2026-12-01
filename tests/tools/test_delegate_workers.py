"""delegate_task per-task worker fields: ``worker_runtime`` / ``worker_model`` gated on Antigravity being
available, the shared ``reasoning_effort`` checked (never clamped) for native children, and routing that
moves only the explicitly Antigravity task. Real ``delegate_task`` and route resolution; the batch run is
stubbed where a test only reads what each child was built with."""

from __future__ import annotations

import json
import threading
from unittest.mock import MagicMock, patch

import pytest

from agent.delegation_provider import DelegationProvider
from tests.agent._antigravity_fixtures import make_agy

GEMINI_API = {"provider": "gemini", "model": "gemini-3-pro", "api_key": "g", "base_url":
              "https://generativelanguage.googleapis.com/v1beta/openai"}


class _Backend(DelegationProvider):
    def __init__(self, routes, params=None, name="workers-test"):
        self.routes, self.params = routes, params or {}
        self._name = name

    @property
    def name(self):
        return self._name

    def task_parameters(self, config):
        return self.params

    def route_task(self, task, config):
        route = self.routes[task["index"]] if task["index"] < len(self.routes) else None
        return dict(config) if route is None else dict(route)


def _parent(provider="anthropic", model="claude-opus-5-5", api_mode="anthropic_messages"):
    parent = MagicMock()
    parent.base_url, parent.api_key, parent.provider = "https://api.anthropic.com", "parent-key", provider
    parent.api_mode, parent.model, parent.platform = api_mode, model, "cli"
    parent.request_overrides = {}
    parent.reasoning_config = {"enabled": True, "effort": "high"}
    parent.providers_allowed = parent.providers_ignored = parent.providers_order = parent.provider_sort = None
    parent._session_db, parent._delegate_depth, parent._active_children = None, 0, []
    parent._active_children_lock = threading.Lock()
    parent._print_fn = parent.tool_progress_callback = parent.thinking_callback = None
    return parent


def _construct(**kwargs):
    child = MagicMock()
    child.provider, child.model = kwargs.get("provider"), kwargs.get("model")
    child.reasoning_config, child.api_mode = kwargs.get("reasoning_config"), kwargs.get("api_mode")
    child._subagent_id = "sa-test"
    return child


def _cfg(tmp_path, *, enabled: object = "auto", mode="ok"):
    shim, _ = make_agy(tmp_path, mode)
    return {"external_workers": {"antigravity": {"enabled": enabled, "command": str(shim)}}}


def _spawn(tasks, *, cfg, routes=None, parent=None, backend="default"):
    batches = []
    with (
        patch("tools.delegate_tool._load_config", return_value=cfg),
        patch("tools.delegate_tool_routes._active_provider", return_value=_Backend(routes or [], name=backend)),
        patch("run_agent.AIAgent", side_effect=_construct) as agent,
        patch("tools.delegate_tool._run_batch", side_effect=lambda batch, background: batches.append(batch) or
              json.dumps({"status": "built", **({"refused": batch.refused} if batch.refused else {})})),
    ):
        from tools.delegate_tool import delegate_task
        result = json.loads(delegate_task(tasks=tasks, parent_agent=parent or _parent()))
    children = [c for _, _, c in batches[0].children] if batches else []
    return result, [c.kwargs for c in agent.call_args_list], children


def _schema(cfg):
    with patch("tools.delegate_tool._load_config", return_value=cfg):
        from tools.delegate_tool import _build_dynamic_schema_overrides
        return _build_dynamic_schema_overrides()


# -- schema ------------------------------------------------------------------------------------------

def test_schema_offers_runtime_fields_only_when_available(tmp_path):
    on = _schema(_cfg(tmp_path))
    props = on["parameters"]["properties"]["tasks"]["items"]["properties"]
    assert props["worker_runtime"]["enum"] == ["antigravity"] and "worker_model" in props
    assert "reasoning_effort" in props
    assert "explicitly asks for an Antigravity" in on["description"]
    assert json.dumps(on, sort_keys=True) == json.dumps(_schema(_cfg(tmp_path)), sort_keys=True)
    for cfg in (_cfg(tmp_path, enabled=False), {"external_workers": {"antigravity": {"command": str(tmp_path / "x")}}}):
        off = _schema(cfg)
        props = off["parameters"]["properties"]["tasks"]["items"]["properties"]
        assert "worker_runtime" not in props and {"worker_model", "reasoning_effort"} <= props.keys()
        assert "Antigravity" not in off["description"]


def test_plugin_cannot_declare_reserved_names(tmp_path):
    backend = _Backend([], params={"worker_runtime": {"type": "string"}, "reasoning_effort": {"type": "string"},
                                   "lane": {"type": "string", "enum": ["a"]}})
    with patch("tools.delegate_tool_routes._active_provider", return_value=backend):
        from tools.delegate_tool_routes import schema_extension
        params, _ = schema_extension({})
    assert set(params) == {"lane"}


def test_runtime_task_refused_alone_when_unavailable(tmp_path):
    cfg = _cfg(tmp_path, enabled=False)
    result, built, _ = _spawn([{"goal": "use antigravity please", "worker_runtime": "antigravity"},
                               {"goal": "a normal native task"}], cfg=cfg)
    assert len(built) == 1
    refusal = result["refused"][0]
    assert refusal["task_index"] == 0 and "unavailable" in refusal["error"] and "enabled: false" in refusal["error"]


def test_worker_model_without_runtime_refused(tmp_path):
    result, built, _ = _spawn([{"goal": "a task with a stray model", "worker_model": "gemini-4-neon"}],
                              cfg=_cfg(tmp_path))
    assert built == [] and "not found" in result["error"]


# -- routing -----------------------------------------------------------------------------------------

def test_mixed_batch_moves_only_the_antigravity_task(tmp_path):
    cfg = {**_cfg(tmp_path), "fallback_providers": [{"provider": "openrouter", "model": "x"}]}
    tasks = [{"goal": "antigravity worker task", "worker_runtime": "antigravity", "worker_model": "gemini-4-neon"},
             {"goal": "gemini api provider task"}, {"goal": "default route task"}]
    _, built, children = _spawn(tasks, cfg=cfg, routes=[None, GEMINI_API, None])
    _, baseline, _ = _spawn(tasks[1:], cfg=cfg, routes=[GEMINI_API, None])
    agy, gemini, default = built
    assert agy["api_mode"] == "antigravity_acp" and agy["provider"] == "antigravity-acp"
    assert agy["fallback_model"] in (None, [])
    worker = children[0]._antigravity_worker
    assert worker.model.value == "gemini-4-neon" and worker.model.source == "explicit"
    assert worker.first_prompt == "antigravity worker task"
    def comparable(kwargs):
        return {k: v for k, v in kwargs.items()
                if k not in ("session_id", "log_prefix") and not isinstance(v, MagicMock) and not callable(v)}
    for got, want in zip((gemini, default), baseline):
        assert comparable(got) == comparable(want)
    assert not hasattr(children[1], "_antigravity_worker") or not isinstance(children[1]._antigravity_worker,
                                                                              type(worker))


def test_route_defaults_feed_the_worker(tmp_path):
    cfg = _cfg(tmp_path)
    cfg["external_workers"]["antigravity"].update(default_model="Gemini 4 Neon", default_effort="medium")
    _, _, children = _spawn([{"goal": "antigravity default route", "worker_runtime": "antigravity"}], cfg=cfg)
    worker = children[0]._antigravity_worker
    assert (worker.model.value, worker.model.source) == ("Gemini 4 Neon", "route_default")
    assert (worker.effort.value, worker.effort.source) == ("medium", "route_default")


# -- native per-task effort --------------------------------------------------------------------------

def test_native_named_worker_resolves_model_then_effort():
    models = ["claude-opus-5-5", "claude-sonnet-5-5"]
    with patch("hermes_cli.models.cached_provider_model_ids", return_value=models):
        result, built, _ = _spawn(
            [{"goal": "sonnet, not opus", "model": "Sonnet 5.5", "reasoning_effort": "High"},
             {"goal": "keep the default"}], cfg={"model": "claude-opus-5-5"})
    assert result == {"status": "built"}
    requested, sibling = built
    assert requested["model"] == "claude-sonnet-5-5"
    assert requested["reasoning_config"] == {"enabled": True, "effort": "high"}
    assert requested["fallback_model"] in (None, [])
    assert sibling["model"] == "claude-opus-5-5"


def test_native_ambiguous_worker_name_builds_no_child():
    models = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-sonnet-4-6"]
    with patch("hermes_cli.models.cached_provider_model_ids", return_value=models):
        result, built, _ = _spawn([{"goal": "ambiguous", "worker_model": "Sonnet"}], cfg={})
    assert built == [] and "ambiguous" in result["error"].lower()


def test_native_model_request_cannot_override_named_route():
    models = ["claude-opus-5-5", "claude-sonnet-5-5"]
    with patch("hermes_cli.models.cached_provider_model_ids", return_value=models):
        result, built, _ = _spawn([{"goal": "wrong route", "worker_model": "Sonnet 5.5"}],
                                  cfg={}, backend="model_map")
    assert built == [] and "route pins 'claude-opus-5-5'" in result["error"]


def test_native_provider_profile_alias_and_1m_catalog_model():
    from providers.base import ProviderProfile
    profile = ProviderProfile(
        name="claude-directsdk",
        display_name="Claude Direct SDK",
        auth_type="external_process",
        api_mode="anthropic_messages",
        supports_model_listing=False,
        fallback_models=("claude-opus-5-5[1m]", "claude-sonnet-5-5[1m]", "claude-sonnet-4-6[1m]"),
        model_aliases={"opus": "claude-opus-5-5[1m]", "sonnet": "claude-sonnet-5-5[1m]"},
    )
    parent = _parent(provider="claude-directsdk", model="claude-opus-5-5[1m]", api_mode="anthropic_messages")
    cfg = {"fallback_providers": [{"provider": "openrouter", "model": "x"}]}
    with (
        patch("hermes_cli.models.cached_provider_model_ids", return_value=[]),
        patch("providers.get_provider_profile", return_value=profile),
    ):
        result, built, _ = _spawn(
            [
                {"goal": "sonnet alias high", "worker_model": "Sonnet", "reasoning_effort": "High"},
                {"goal": "sonnet 4.6 high", "worker_model": "Sonnet 4.6", "reasoning_effort": "High"},
                {"goal": "keep default opus"},
            ],
            cfg=cfg,
            parent=parent,
        )
    assert result == {"status": "built"}
    alias_child, versioned_child, sibling = built
    assert alias_child["provider"] == "claude-directsdk"
    assert alias_child["model"] == "claude-sonnet-5-5[1m]"
    assert alias_child["reasoning_config"] == {"enabled": True, "effort": "high"}
    assert alias_child["fallback_model"] in (None, [])
    assert versioned_child["provider"] == "claude-directsdk"
    assert versioned_child["model"] == "claude-sonnet-4-6[1m]"
    assert versioned_child["reasoning_config"] == {"enabled": True, "effort": "high"}
    assert versioned_child["fallback_model"] in (None, [])
    assert sibling["model"] == "claude-opus-5-5[1m]"


@pytest.mark.parametrize("override", [
    {"provider": "anthropic"},
    {"base_url": "https://other.example/v1"},
    {"api_key": "sk-other"},
    {"api_mode": "chat_completions"},
])
def test_native_unapproved_route_override_builds_no_child(override):
    parent = _parent(provider="claude-directsdk", model="claude-opus-5-5[1m]", api_mode="anthropic_messages")
    models = ["claude-opus-5-5[1m]", "claude-sonnet-5-5[1m]"]
    with patch("hermes_cli.models.cached_provider_model_ids", return_value=models):
        result, built, _ = _spawn(
            [{"goal": "unauthorized route change", "worker_model": "claude-sonnet-5-5[1m]", **override}],
            cfg={},
            parent=parent,
        )
    assert built == [] and "error" in result


def test_native_opus_medium_binds_only_that_child(tmp_path):
    parent = _parent()
    config_file = tmp_path / "config.yaml"
    config_file.write_text("delegation: {}\n", encoding="utf-8")
    before = config_file.read_text()
    tasks = [{"goal": "opus medium worker task", "reasoning_effort": "Medium"}, {"goal": "sibling without override"}]
    result, (medium, sibling), children = _spawn(tasks, cfg={"reasoning_effort": "low"}, parent=parent)
    assert result == {"status": "built"}
    assert medium["reasoning_config"] == {"enabled": True, "effort": "medium"}
    assert medium["model"] in (None, "claude-opus-5-5") and medium.get("api_mode") in (None, "anthropic_messages")
    assert sibling["reasoning_config"] == {"enabled": True, "effort": "low"}  # delegation default, unchanged
    assert parent.reasoning_config == {"enabled": True, "effort": "high"}
    assert children[0]._delegate_effort == {"requested": "Medium", "value": "medium", "source": "explicit",
                                            "state": "sent"}
    assert config_file.read_text() == before


@pytest.mark.parametrize("effort,needle", [("ultra", "not supported"), ("hgih", "unknown reasoning_effort"),
                                           ("minimal", "not supported")])
def test_native_unsupported_or_unknown_effort_refused(tmp_path, effort, needle):
    result, built, _ = _spawn([{"goal": "opus worker with bad effort", "reasoning_effort": effort},
                               {"goal": "sibling still runs fine"}], cfg={})
    assert len(built) == 1  # the refused task built no child (so no prompt); the sibling did
    assert result["refused"][0]["task_index"] == 0 and needle in result["refused"][0]["error"]
    assert "not clamped" in result["refused"][0]["error"] or needle == "unknown reasoning_effort"


def test_codex_route_effort_set_is_used(tmp_path):
    parent = _parent(provider="openai-codex", model="gpt-5.5-codex", api_mode="codex_responses")
    result, built, _ = _spawn([{"goal": "codex worker max effort", "reasoning_effort": "max"}], cfg={}, parent=parent)
    assert built == [] and "not supported" in result["error"]


def test_native_medium_reaches_the_anthropic_adapter_wire():
    from agent.anthropic_adapter import _thinking_kwargs
    from agent.task_effort import resolve_task_effort
    config, _ = resolve_task_effort("medium", provider="anthropic", model="claude-opus-5-5", api_mode="anthropic_messages")
    assert _thinking_kwargs(config, "claude-opus-5-5", 32000)["output_config"] == {"effort": "medium"}
