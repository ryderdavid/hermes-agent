"""Tool-call arguments stream to Hermes as Claude writes them (Hermes openspec surface-streaming, task 2.0).

A recorded Claude Code stream (``--include-partial-messages``: ``content_block_start`` for a ``tool_use``,
then ``input_json_delta`` fragments) is replayed by a fake native. The chunks are fed to Hermes' own
``_ToolCallAccumulator``: it must see the call's arguments once, equal to the finished call, and hear them
before the final chunk. Nothing here opens a network connection.
"""
import json
import os
import socket
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

INPUT = {"name": "plans", "title": "Plans", "fallback_text": "Three plans.",
         "a2ui": 'root = Card(Column([a, b]))\na = Text("Managed")\nb = Text("Self-hosted")'}

FAKE = r"""
import json, os, sys
if '--version' in sys.argv:
 print('2.1.263 (Claude Code)'); sys.exit()
for line in sys.stdin:
 r = json.loads(line)
 if r.get('shouldQuery') is False:
  print(json.dumps({'type': 'result', 'num_turns': 0, 'is_error': False}), flush=True)
spec = json.loads(os.environ['SPEC'])
def ev(e):
 print(json.dumps({'type': 'stream_event', 'event': e}), flush=True)
ev({'type': 'message_start', 'message': {'id': 'msg_1', 'role': 'assistant', 'content': []}})
ev({'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}})
ev({'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'Here it is.'}})
ev({'type': 'content_block_stop', 'index': 0})
blocks = [{'type': 'text', 'text': 'Here it is.'}]
for n, call in enumerate(spec['calls']):
 index = n + 1
 if call.get('stream', True):
  ev({'type': 'content_block_start', 'index': index, 'content_block': {'type': 'tool_use', 'id': call['id'], 'name': call['native_name'], 'input': {}}})
  raw = call.get('streamed', json.dumps(call['input']))
  for i in range(0, len(raw), 9):
   ev({'type': 'content_block_delta', 'index': index, 'delta': {'type': 'input_json_delta', 'partial_json': raw[i:i + 9]}})
  ev({'type': 'content_block_stop', 'index': index})
 if call.get('final', True):
  blocks.append({'type': 'tool_use', 'id': call['id'], 'name': call['native_name'], 'input': call['input']})
stop = spec.get('stop_reason', 'tool_use')
msg = {'role': 'assistant', 'content': blocks, 'id': 'msg_1', 'model': 'sonnet', 'stop_reason': stop}
if stop == 'refusal':
 msg['stop_details'] = {'explanation': 'Declined.'}
print(json.dumps({'type': 'assistant', 'message': msg}), flush=True)
ev({'type': 'message_stop'})
u = {'input_tokens': 3, 'output_tokens': 5}
tools = any(b['type'] == 'tool_use' for b in blocks)
print(json.dumps({'type': 'result', 'num_turns': 2 if tools else 1, 'subtype': 'error_max_turns' if tools else 'success', 'is_error': tools, 'usage': u}), flush=True)
sys.exit(1 if tools else 0)
"""


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """The fake native talks over pipes only: any outgoing connection fails the test."""
    def refuse(*_args, **_kwargs):
        raise AssertionError("a tool-argument streaming test opened a connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def _client(tmp, spec):
    import directsdk
    script = Path(tmp) / "native.py"
    script.write_text(FAKE)
    return directsdk.Client(command=[sys.executable, str(script)],
                            env={"PATH": os.environ["PATH"], "HOME": tmp, "SPEC": json.dumps(spec)})


def _request(**over):
    return dict(model="sonnet", messages=[{"role": "user", "content": "draw"}], timeout=SimpleNamespace(read=20),
                tools=[{"type": "function", "function": {"name": "ui_render", "description": "d",
                                                         "parameters": {"type": "object"}}},
                       {"type": "function", "function": {"name": "terminal", "description": "d",
                                                         "parameters": {"type": "object"}}}], **over)


class _Listener:
    def __init__(self):
        self.fragments = []

    def begin(self):
        pass

    def fragment(self, call_id, name, text):
        self.fragments.append((call_id, name, text))


def _stream(spec):
    """Feed every chunk to Hermes' accumulator; returns (accumulated calls, listener, chunks)."""
    from agent.chat_completion_helpers_tool_calls import _ToolCallAccumulator
    with tempfile.TemporaryDirectory() as tmp:
        client = _client(tmp, spec)
        try:
            chunks = list(client.chat.completions.create(**_request(), stream=True))
        finally:
            client.close()
    listener = _Listener()
    acc = _ToolCallAccumulator(listener=listener)
    heard_before_final = 0
    for chunk in chunks:
        for tc in chunk.choices[0].delta.tool_calls or ():
            acc.feed(tc)
        if chunk is not chunks[-1]:
            heard_before_final = len(listener.fragments)
    calls = [acc.materialize()[i] for i in sorted(acc.acc)]
    return calls, listener, chunks, heard_before_final


def test_the_accumulator_sees_each_streamed_call_once_with_the_finished_arguments():
    spec = {"calls": [{"id": "toolu_1", "native_name": "mcp__hermes__ui_render", "input": INPUT},
                      {"id": "toolu_2", "native_name": "mcp__hermes__terminal", "input": {"command": "ls"}}]}

    calls, listener, chunks, heard_before_final = _stream(spec)

    assert [(c["id"], c["function"]["name"]) for c in calls] == [("toolu_1", "ui_render"), ("toolu_2", "terminal")]
    assert json.loads(calls[0]["function"]["arguments"]) == INPUT  # once: not doubled by the final chunk
    assert json.loads(calls[1]["function"]["arguments"]) == {"command": "ls"}
    assert chunks[-1].choices[0].finish_reason == "tool_calls"
    assert chunks[-1].choices[0].delta.tool_calls is None  # nothing re-sent
    # The host heard the arguments while they streamed, before the final chunk.
    assert heard_before_final == len(listener.fragments) > 2
    assert "".join(t for cid, _n, t in listener.fragments if cid == "toolu_1") == json.dumps(INPUT)


def test_a_call_that_never_streamed_is_sent_whole_in_the_final_chunk():
    spec = {"calls": [{"id": "toolu_1", "native_name": "mcp__hermes__ui_render", "input": INPUT},
                      {"id": "toolu_2", "native_name": "mcp__hermes__terminal", "input": {"command": "ls"},
                       "stream": False}]}
    calls, _listener, chunks, _ = _stream(spec)
    assert [c["id"] for c in calls] == ["toolu_1", "toolu_2"]
    assert json.loads(calls[1]["function"]["arguments"]) == {"command": "ls"}
    (sent,) = chunks[-1].choices[0].delta.tool_calls
    assert (sent.index, sent.id) == (1, "toolu_2")


def test_a_call_with_empty_input_gets_its_arguments_in_the_final_chunk():
    spec = {"calls": [{"id": "toolu_1", "native_name": "mcp__hermes__terminal", "input": {}, "streamed": ""}]}
    calls, _listener, _chunks, _ = _stream(spec)
    assert json.loads(calls[0]["function"]["arguments"]) == {}


def test_final_arguments_that_differ_from_the_stream_fail_the_request():
    spec = {"calls": [{"id": "toolu_1", "native_name": "mcp__hermes__ui_render", "input": INPUT,
                       "streamed": json.dumps({**INPUT, "name": "other"})}]}
    with pytest.raises(RuntimeError, match="differs from incremental stream"):
        _stream(spec)


@pytest.mark.parametrize("stop_reason, finish", [("max_tokens", "length"), ("refusal", "content_filter")])
def test_a_call_the_message_drops_on_purpose_is_not_an_error(stop_reason, finish):
    spec = {"stop_reason": stop_reason,
            "calls": [{"id": "toolu_1", "native_name": "mcp__hermes__ui_render", "input": INPUT,
                       "streamed": json.dumps(INPUT)[:30], "final": False}]}
    _calls, _listener, chunks, _ = _stream(spec)
    # Hermes runs no tool on either finish reason: a cut-off call is retried, a refusal is returned.
    assert chunks[-1].choices[0].finish_reason == finish


def test_the_non_streaming_response_is_unchanged():
    spec = {"calls": [{"id": "toolu_1", "native_name": "mcp__hermes__ui_render", "input": INPUT}]}
    with tempfile.TemporaryDirectory() as tmp:
        client = _client(tmp, spec)
        try:
            message = client.chat.completions.create(**_request()).choices[0].message
        finally:
            client.close()
    (call,) = message.tool_calls
    assert (call.id, call.function.name, json.loads(call.function.arguments)) == ("toolu_1", "ui_render", INPUT)


def test_the_client_says_it_streams_tool_arguments():
    import directsdk
    assert directsdk.Client.streams_tool_arguments is True
