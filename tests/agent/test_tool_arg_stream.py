"""Argument listeners on the three stream consumers (openspec surface-streaming, task 2.1): the
chat-completions accumulator, the Anthropic Messages loop and the Codex assembler hand each call's argument
fragments to ``agent.tool_args_listener`` as ``(call id, tool name, fragment)``, and what the tool finally
receives is unchanged. No model and no socket."""

import json
import socket
from types import SimpleNamespace

import pytest

from agent.chat_completion_helpers_tool_calls import _ToolCallAccumulator
from agent.codex_runtime import _consume_codex_event_stream


@pytest.fixture(autouse=True)
def _no_sockets(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("an argument-listener test opened a socket")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


class _Listener:
    def __init__(self, fail: bool = False) -> None:
        self.begins, self.fragments, self.fail = 0, [], fail

    def begin(self):
        self.begins += 1
        if self.fail:
            raise RuntimeError("listener broke")

    def fragment(self, call_id, name, text):
        self.fragments.append((call_id, name, text))
        if self.fail:
            raise RuntimeError("listener broke")

    def joined(self, call_id):
        return "".join(text for cid, _name, text in self.fragments if cid == call_id)


def _delta(index, tc_id, name, args):
    return SimpleNamespace(index=index, id=tc_id, function=SimpleNamespace(name=name, arguments=args))


ARGS = json.dumps({"name": "plans", "title": "Plans", "fallback_text": "x", "a2ui": 'root = Text("hi")'})


def test_the_accumulator_hands_each_fragment_on_in_order_and_assembles_as_before():
    listener = _Listener()
    acc = _ToolCallAccumulator(listener=listener)
    pieces = [ARGS[i:i + 5] for i in range(0, len(ARGS), 5)]
    acc.feed(_delta(0, "call_a", "ui_render", pieces[0]))
    acc.feed(_delta(1, "call_b", "terminal", '{"command": "ls"}'))
    for piece in pieces[1:]:
        acc.feed(_delta(0, None, None, piece))

    assert listener.begins == 1
    assert listener.joined("call_a") == ARGS and listener.joined("call_b") == '{"command": "ls"}'
    assert {name for _cid, name, _text in listener.fragments} == {"ui_render", "terminal"}
    calls = acc.materialize()
    assert calls[0]["function"]["arguments"] == ARGS and calls[1]["function"]["arguments"] == '{"command": "ls"}'


def test_fragments_before_the_name_are_handed_on_once_it_arrives():
    listener = _Listener()
    acc = _ToolCallAccumulator(listener=listener)
    acc.feed(_delta(0, "call_a", None, ARGS[:10]))
    assert listener.fragments == []
    acc.feed(_delta(0, None, "ui_render", ARGS[10:20]))
    acc.feed(_delta(0, None, None, ARGS[20:]))
    assert listener.fragments[0] == ("call_a", "ui_render", ARGS[:20])
    assert listener.joined("call_a") == ARGS


def test_a_fresh_id_on_every_fragment_keeps_the_first_for_the_listener():
    # LM Studio / Kimi: a new id on every fragment, the name only on the first (#5254).
    listener = _Listener()
    acc = _ToolCallAccumulator(listener=listener)
    acc.feed(_delta(0, "first", "ui_render", ARGS[:8]))
    acc.feed(_delta(0, "second", None, ARGS[8:16]))
    acc.feed(_delta(0, "third", None, ARGS[16:]))
    assert {cid for cid, _name, _text in listener.fragments} == {"first"}
    assert listener.joined("first") == ARGS


def test_a_listener_that_raises_never_disturbs_the_stream():
    acc = _ToolCallAccumulator(listener=_Listener(fail=True))
    acc.feed(_delta(0, "call_a", "ui_render", ARGS[:9]))
    acc.feed(_delta(0, None, None, ARGS[9:]))
    assert acc.materialize()[0]["function"]["arguments"] == ARGS


def test_without_a_listener_nothing_changes():
    acc = _ToolCallAccumulator()
    assert acc.feed(_delta(0, "call_a", "ui_render", ARGS)) == "ui_render"
    assert acc.materialize()[0]["function"]["arguments"] == ARGS


def test_the_codex_assembler_hands_on_argument_deltas_by_call_id():
    listener = _Listener()
    pieces = [ARGS[i:i + 6] for i in range(0, len(ARGS), 6)]
    events = [{"type": "response.output_item.added", "output_index": 0,
               "item": {"type": "function_call", "id": "fc_1", "call_id": "call_x", "name": "ui_render",
                        "arguments": ""}}]
    events += [{"type": "response.function_call_arguments.delta", "output_index": 0, "item_id": "fc_1",
                "delta": piece} for piece in pieces]
    events += [{"type": "response.output_item.done", "output_index": 0,
                "item": {"type": "function_call", "id": "fc_1", "call_id": "call_x", "name": "ui_render",
                         "arguments": ARGS}},
               {"type": "response.completed", "response": {"id": "r", "status": "completed", "usage": None}}]

    final = _consume_codex_event_stream(iter(events), model="m", tool_args_listener=listener)

    assert listener.begins == 1
    assert listener.fragments == [("call_x", "ui_render", piece) for piece in pieces]
    (call,) = [item for item in final.output if "function_call" in str(getattr(item, "type", "") or item.get("type"))]
    assert (call["arguments"] if isinstance(call, dict) else call.arguments) == ARGS


def _anthropic_tool_stream(args: str):
    from anthropic import NOT_GIVEN
    from anthropic._models import construct_type_unchecked
    from anthropic.lib.streaming import MessageStream
    from anthropic.types import RawMessageStreamEvent

    pieces = [args[i:i + 7] for i in range(0, len(args), 7)]
    raw = [construct_type_unchecked(type_=RawMessageStreamEvent, value=v) for v in (
        {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "M",
                                              "content": [], "usage": {"input_tokens": 1, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Here."}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "tool_use", "id": "toolu_1", "name": "ui_render", "input": {}}},
        *({"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": p}}
          for p in pieces),
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 9}},
        {"type": "message_stop"},
    )]
    return MessageStream(iter(raw), output_format=NOT_GIVEN), pieces


class _Ctx:
    def __init__(self, inner):
        self._inner = inner

    def __enter__(self):
        return self._inner

    def __exit__(self, *a):
        return False


def test_the_anthropic_messages_loop_hands_on_input_json_deltas():
    from run_agent import AIAgent

    stream, pieces = _anthropic_tool_stream(ARGS)
    agent = AIAgent(api_key="k", base_url="https://anthropic.example.invalid", model="M", quiet_mode=True,
                    skip_context_files=True, skip_memory=True)
    agent.api_mode, agent.provider, agent._interrupt_requested = "anthropic_messages", "custom", False
    client = SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: _Ctx(stream)))
    agent._anthropic_client = client
    agent._create_request_anthropic_client = lambda *a, **k: client
    agent.tool_args_listener = listener = _Listener()

    final = agent._interruptible_streaming_api_call({"model": "M", "messages": [], "max_tokens": 8})

    assert listener.begins >= 1
    assert listener.fragments == [("toolu_1", "ui_render", piece) for piece in pieces]
    (tool_use,) = [block for block in final.content if block.type == "tool_use"]
    assert tool_use.input == json.loads(ARGS)
