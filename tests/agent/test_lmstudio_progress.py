"""LM Studio preparation progress reaches the gateway turn (hermes-agent-0ee.7).

A cold LM Studio turn shows the model loading, then the prompt being read; a warm turn shows only
the read. The turn itself stays on ``/v1/chat/completions`` (the only route that carries client
tools), so tool calls work as before; the load runs first through LM Studio's native stream, which
is the one place LM Studio reports load progress. A fake LM Studio server answers the native API.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import lmstudio_progress as lp


class _FakeLMStudio:
    """``GET /api/v1/models`` and the native ``POST /api/v1/chat`` stream, recording requests."""

    def __init__(self, *, loaded: bool, load_steps=(0.0, 0.1, 0.2, 0.3, 0.5, 0.8, 1.0), load_seconds=4.25):
        self.loaded, self.load_steps, self.load_seconds = loaded, load_steps, load_seconds
        self.requests: list[tuple[str, str, dict | None]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                fake.requests.append(("GET", self.path, None))
                instances = [{"id": "tiny-3b", "config": {"context_length": 65536}}] if fake.loaded else []
                body = json.dumps({"models": [{"type": "llm", "key": "tiny-3b", "display_name": "Tiny 3B",
                                               "max_context_length": 131072, "loaded_instances": instances}]})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body.encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                fake.requests.append(("POST", self.path, body))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                events = [{"type": "chat.start", "model_instance_id": "tiny-3b"}]
                if not fake.loaded:
                    events.append({"type": "model_load.start", "model_instance_id": "tiny-3b"})
                    events += [{"type": "model_load.progress", "model_instance_id": "tiny-3b", "progress": p}
                               for p in fake.load_steps]
                    events.append({"type": "model_load.end", "model_instance_id": "tiny-3b",
                                   "load_time_seconds": fake.load_seconds})
                    fake.loaded = True
                events += [{"type": "prompt_processing.start"}, {"type": "prompt_processing.end"},
                           {"type": "message.start"}, {"type": "message.delta", "content": "Hi"},
                           {"type": "chat.end", "result": {}}]
                for event in events:
                    self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
                    self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def native_posts(self):
        return [r for r in self.requests if r[0] == "POST" and r[1] == "/api/v1/chat"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def cold_server():
    server = _FakeLMStudio(loaded=False)
    yield server
    server.close()


@pytest.fixture
def warm_server():
    server = _FakeLMStudio(loaded=True)
    yield server
    server.close()


def _route_agent(base_url, provider="lmstudio"):
    return SimpleNamespace(api_mode="chat_completions", provider=provider, base_url=base_url, api_key="lmstudio",
                           model="tiny-3b", _interrupt_requested=False, _config_context_length=None)


class _Recorder:
    def __init__(self):
        self.events = []

    def __call__(self, phase, progress, model):
        self.events.append((phase, progress, model))


# ── throttling ─────────────────────────────────────────────────────────────────────────────


class TestThrottle:
    def _throttle(self, clock):
        seen = []
        return lp._Throttle(lambda phase, value, model: seen.append((phase, value)), clock=lambda: clock[0]), seen

    def test_at_most_five_a_second_with_start_and_end_always_sent(self):
        clock = [100.0]
        throttle, seen = self._throttle(clock)
        throttle.start("load", "m")
        for step in range(1, 100):  # 100 updates over one second
            clock[0] = 100.0 + step * 0.01
            throttle.update("load", step / 100, "m")
        throttle.end("load", "m")
        values = [v for _, v in seen]
        assert values[0] == 0.0 and values[-1] == 1.0
        assert len(values) <= 2 + 5  # the opening 0, ~5 in-between updates, the closing 1
        assert values == sorted(values) and len(set(values)) == len(values)

    def test_phases_are_throttled_separately(self):
        clock = [0.0]
        throttle, seen = self._throttle(clock)
        throttle.start("load", "m")
        throttle.end("load", "m")
        throttle.start("read", "m")
        throttle.end("read", "m")
        assert seen == [("load", 0.0), ("load", 1.0), ("read", 0.0), ("read", 1.0)]

    def test_never_backwards_and_one_end(self):
        clock = [0.0]
        throttle, seen = self._throttle(clock)
        throttle.start("load", "m")
        clock[0] = 1.0
        throttle.update("load", 0.6, "m")
        clock[0] = 2.0
        throttle.update("load", 0.4, "m")  # a regressing report is dropped
        throttle.update("load", 1.0, "m")  # LM Studio's own 1 ...
        throttle.end("load", "m")  # ... is the phase's only 1
        assert seen == [("load", 0.0), ("load", 0.6), ("load", 1.0)]


# ── the native load and the call hooks ──────────────────────────────────────────────────────


def test_native_load_relays_progress_and_reports_load_time(cold_server):
    values = []
    loaded, seconds = lp.stream_native_load(cold_server.base_url, "tiny-3b", "lmstudio", on_progress=values.append)
    assert loaded is True and seconds == 4.25
    assert values == [0.0, 0.1, 0.2, 0.3, 0.5, 0.8, 1.0]
    (_, _, body), = cold_server.native_posts()
    assert body == {"model": "tiny-3b", "input": ".", "stream": True, "max_output_tokens": 1, "store": False}


def test_cold_call_streams_load_then_read(cold_server):
    rec = _Recorder()
    agent = _route_agent(cold_server.base_url)
    with lp.turn_scope(rec) as turn:
        call = lp.begin_call(agent)
        assert [e[0] for e in rec.events][-1] == "read" and rec.events[-1][1] == 0.0
        lp.first_chunk(call)
        lp.end_call(call, SimpleNamespace(usage=SimpleNamespace(completion_tokens=12)))
    phases = [phase for phase, _, _ in rec.events]
    assert phases.index("read") > max(i for i, p in enumerate(phases) if p == "load")
    load = [v for p, v, _ in rec.events if p == "load"]
    assert load[0] == 0.0 and load[-1] == 1.0
    assert [v for p, v, _ in rec.events if p == "read"] == [0.0, 1.0]
    assert {m for _, _, m in rec.events} == {"Tiny 3B"}
    timings = turn.timings()
    assert timings["cold_start"] is True and timings["load_seconds"] == 4.25
    assert timings["read_seconds"] is not None and timings["read_seconds"] >= 0


def test_warm_call_streams_read_only(warm_server):
    rec = _Recorder()
    agent = _route_agent(warm_server.base_url)
    with lp.turn_scope(rec) as turn:
        call = lp.begin_call(agent)
        lp.first_chunk(call)
    assert rec.events == [("read", 0.0, "Tiny 3B"), ("read", 1.0, "Tiny 3B")]
    assert warm_server.native_posts() == []
    timings = turn.timings()
    assert timings["cold_start"] is False and timings["load_seconds"] is None
    assert timings["read_seconds"] is not None


@pytest.mark.parametrize("provider", ["custom", "local-lmstudio"])
def test_a_local_provider_pointing_at_lmstudio_is_an_lmstudio_route(warm_server, provider):
    """A custom provider, or a named local entry such as Ryder's ``local-lmstudio`` (which the live
    agent keeps under that name rather than ``custom``), counts when its local endpoint is LM Studio."""
    rec = _Recorder()
    with lp.turn_scope(rec):
        call = lp.begin_call(_route_agent(warm_server.base_url, provider=provider))
    assert call is not None and rec.events == [("read", 0.0, "Tiny 3B")]


def test_no_turn_scope_means_no_traffic(cold_server):
    assert lp.begin_call(_route_agent(cold_server.base_url)) is None
    assert cold_server.requests == []


def test_other_providers_are_untouched(cold_server):
    """A hosted provider's endpoint is not local, so it is never probed and never reports."""
    rec = _Recorder()
    agent = _route_agent("https://openrouter.ai/api/v1", provider="openrouter")
    with lp.turn_scope(rec) as turn:
        assert lp.begin_call(agent) is None
    assert rec.events == [] and cold_server.requests == [] and turn.timings() is None


def test_a_delegated_child_does_not_report_into_the_parent_turn(warm_server):
    rec = _Recorder()
    parent, child = _route_agent(warm_server.base_url), _route_agent(warm_server.base_url)
    with lp.turn_scope(rec):
        lp.begin_call(parent)
        assert lp.begin_call(child) is None
    assert len(rec.events) == 1


def test_timings_rate_spans_the_turns_calls(warm_server):
    rec = _Recorder()
    agent = _route_agent(warm_server.base_url)
    with lp.turn_scope(rec) as turn:
        for tokens in (10, 30):
            call = lp.begin_call(agent)
            lp.first_chunk(call)
            call.first_chunk_at -= 2.0  # two seconds of generation each
            lp.end_call(call, SimpleNamespace(usage=SimpleNamespace(completion_tokens=tokens)))
    assert turn.timings()["tokens_per_second"] == pytest.approx(10.0, rel=0.05)


# ── the real streaming call: progress before the first token, tool calls intact ────────────


def _tool_chunks(order):
    def _chunk(delta, finish=None, usage=None):
        return SimpleNamespace(id="c1", model="tiny-3b", usage=usage, model_extra={},
                               choices=[SimpleNamespace(index=0, delta=delta, finish_reason=finish)])

    def _delta(**fields):
        base = dict(role="assistant", content=None, tool_calls=None, reasoning_content=None, reasoning=None,
                    refusal=None)
        base.update(fields)
        return SimpleNamespace(**base)

    def _call_delta(**fn):
        return [SimpleNamespace(index=0, id="call_1", type="function", function=SimpleNamespace(**fn))]

    chunks = [
        _chunk(_delta(tool_calls=_call_delta(name="get_weather", arguments=""))),
        _chunk(_delta(tool_calls=_call_delta(name=None, arguments='{"city": "Berlin"}'))),
        _chunk(_delta(), finish="tool_calls"),
        SimpleNamespace(id="c1", model="tiny-3b", choices=[], model_extra={},
                        usage=SimpleNamespace(prompt_tokens=900, completion_tokens=9, total_tokens=909)),
    ]
    for index, chunk in enumerate(chunks):
        if index == 0:
            order.append(("first-chunk",))
        yield chunk


def _agent(base_url):
    from run_agent import AIAgent

    agent = AIAgent(api_key="lmstudio", base_url=base_url, provider="lmstudio", model="tiny-3b",
                    quiet_mode=True, skip_context_files=True, skip_memory=True)
    agent.api_mode = "chat_completions"
    agent._interrupt_requested = False
    return agent


@patch("run_agent.AIAgent._create_request_openai_client")
@patch("run_agent.AIAgent._close_request_openai_client")
def test_cold_turn_progress_precedes_the_first_token_and_tool_calls_still_work(_close, mock_create, cold_server):
    order = []
    client = MagicMock()
    client.chat.completions.create.side_effect = lambda **_kw: _tool_chunks(order)
    mock_create.return_value = client
    with patch("hermes_cli.models_local.ensure_lmstudio_model_loaded", return_value=None):
        agent = _agent(cold_server.base_url)
    cold_server.loaded = False  # whatever construction did, the model is cold when the turn starts

    with lp.turn_scope(lambda phase, progress, model: order.append((phase, progress))) as turn:
        response = agent._interruptible_streaming_api_call(
            {"model": "tiny-3b", "messages": [{"role": "user", "content": "Weather in Berlin?"}],
             "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}]})

    tool_calls = response.choices[0].message.tool_calls
    assert [tc.function.name for tc in tool_calls] == ["get_weather"]
    assert json.loads(tool_calls[0].function.arguments) == {"city": "Berlin"}
    # The chat request itself went to /v1/chat/completions (the mocked OpenAI client), unchanged.
    assert client.chat.completions.create.call_args.kwargs["tools"][0]["function"]["name"] == "get_weather"
    first_token = order.index(("first-chunk",))
    before = order[:first_token]
    assert before[0] == ("load", 0.0) and ("load", 1.0) in before and before[-1] == ("read", 0.0)
    assert order[first_token + 1] == ("read", 1.0)
    assert ("read", 1.0) not in before
    timings = turn.timings()
    assert timings["cold_start"] is True and timings["load_seconds"] == 4.25
    assert timings["read_seconds"] is not None


@patch("run_agent.AIAgent._create_request_openai_client")
@patch("run_agent.AIAgent._close_request_openai_client")
def test_warm_turn_streams_read_only(_close, mock_create, warm_server):
    order = []
    client = MagicMock()
    client.chat.completions.create.side_effect = lambda **_kw: _tool_chunks(order)
    mock_create.return_value = client
    agent = _agent(warm_server.base_url)

    with lp.turn_scope(lambda phase, progress, model: order.append((phase, progress))) as turn:
        agent._interruptible_streaming_api_call({"model": "tiny-3b", "messages": [{"role": "user", "content": "hi"}]})

    assert order == [("read", 0.0), ("first-chunk",), ("read", 1.0)]
    assert warm_server.native_posts() == []
    assert turn.timings()["cold_start"] is False


@patch("run_agent.AIAgent._create_request_openai_client")
@patch("run_agent.AIAgent._close_request_openai_client")
def test_construction_preload_in_a_turn_relays_the_load(_close, _create, cold_server):
    """A gateway building the agent inside the turn (session authority) loads through the native stream."""
    rec = _Recorder()
    with lp.turn_scope(rec) as turn:
        _agent(cold_server.base_url)
    assert len(cold_server.native_posts()) == 1
    assert not [r for r in cold_server.requests if r[1] == "/api/v1/models/load"]
    load = [v for p, v, _ in rec.events if p == "load"]
    assert load[0] == 0.0 and load[-1] == 1.0
    assert turn.timings()["cold_start"] is True
