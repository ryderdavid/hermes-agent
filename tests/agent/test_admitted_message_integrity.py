"""Prompt and steer admission identity & outbound adapter integrity tests (j8b)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import Request, urlopen

import pytest

from agent.agent_runtime_helpers import _merge_consecutive_users
from agent.message_integrity import (
    ADMISSION_ID_KEY,
    AdmittedMessageIntegrityError,
    stamp_admission,
    verify_outbound_admitted_messages,
)
from agent.prompt_builder import STEER_DISPLAY_KIND, steer_user_row
from agent.session_persistence import durable_user_row_content
from agent.turn_context import reanchor_current_turn_user_idx
from agent.turn_iteration_prep import _anchors_current_turn


class _FakeAgent:
    def __init__(self, override: str, admission_id: str) -> None:
        self._persist_user_message_override = override
        self._persist_user_message_admission_id = admission_id
        self._persist_user_message_idx = 0


def test_model_switch_merge_and_steer_keep_separate_identities_and_display():
    """Reproduces the incident 70441/70449 merge+steer sequence and verifies steer is never overwritten."""
    original_prompt = "Audit the settings screen and Material components across the existing code base. " * 14
    assert len(original_prompt) >= 1000
    steer_text = "Yes, fan out three workers to investigate"

    model_switch_marker = {
        "role": "user",
        "content": "[Model switched to claude-opus]",
        "display_kind": "model_switch",
    }
    prompt_row = {"role": "user", "content": original_prompt}
    prompt_aid = stamp_admission(prompt_row, original_prompt, kind="prompt")

    # Pass 3 merges model_switch marker + prompt into index 0.
    merged, repairs = _merge_consecutive_users([model_switch_marker, prompt_row])
    assert repairs == 1
    assert len(merged) == 1
    assert merged[0][ADMISSION_ID_KEY] == prompt_aid

    # Tool batch executes, then mid-turn steer is appended as index 3 (role=user, display_kind=steer).
    steer_row = steer_user_row(steer_text)
    assert steer_row["display_kind"] == STEER_DISPLAY_KIND
    assert steer_row[ADMISSION_ID_KEY] != prompt_aid

    messages = [
        merged[0],
        {"role": "assistant", "content": "Checking settings", "tool_calls": [{"id": "tc1"}]},
        {"role": "tool", "tool_call_id": "tc1", "content": "ok"},
        steer_row,
    ]

    # Anchor check stays pinned on index 0 (the original prompt), NEVER re-anchoring to steer index 3!
    assert _anchors_current_turn(messages, 0, original_prompt, admission_id=prompt_aid) is True
    assert reanchor_current_turn_user_idx(messages, original_prompt, admission_id=prompt_aid) == 0
    # Even without admission_id, steer row is never selected as fallback!
    assert reanchor_current_turn_user_idx(messages, "non-matching-text") == 0

    # Persistence override applies ONLY to original prompt row, NEVER to steer row!
    agent = _FakeAgent(override=original_prompt, admission_id=prompt_aid)
    steer_disp, steer_api = durable_user_row_content(agent, steer_row, steer_row["content"], None)
    assert steer_text in steer_disp
    assert original_prompt not in steer_disp
    assert steer_api is None


def test_duplicate_text_admissions_keep_independent_identities():
    text = "Run the exact same check again"
    row1 = {"role": "user", "content": text}
    row2 = {"role": "user", "content": text}
    aid1 = stamp_admission(row1, text, kind="prompt")
    aid2 = stamp_admission(row2, text, kind="prompt")
    assert aid1 != aid2

    messages = [
        row1,
        {"role": "assistant", "content": "Done once"},
        row2,
    ]
    # Historical row1 cannot satisfy newly admitted row2 if row2 was dropped in outbound payload!
    bad_outbound = {
        "messages": [
            {"role": "user", "content": text},
            {"role": "assistant", "content": "Done once"},
        ]
    }
    with pytest.raises(AdmittedMessageIntegrityError) as exc_info:
        verify_outbound_admitted_messages(messages, bad_outbound)
    assert exc_info.value.admission_id == aid2
    assert text not in str(exc_info.value)


def test_synthetic_http_receiver_replay_prompt_steer_attachments_and_dropped_input_guard():
    """Verify prompt (plain + structured), steer, attachment, tool continuation, and dropped-input block."""
    captured_bodies: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            captured_bodies.append(body)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        prompt_text = ("A" * 560) + " settings audit " + ("B" * 554)
        assert len(prompt_text) == 1130
        steer_text = "Yes, spawn three workers for the findings"
        assert len(steer_text) == 41

        # 1. Plain-text first request after model switch wrapper.
        p_row = {"role": "user", "content": f"[Model switched]\n\n{prompt_text}"}
        stamp_admission(p_row, prompt_text, kind="prompt")
        req1 = {"messages": [{"role": "user", "content": p_row["content"]}]}
        receipt1 = verify_outbound_admitted_messages([p_row], req1)
        assert receipt1["checked"] == 1
        urlopen(Request(f"http://127.0.0.1:{port}/v1/messages", data=json.dumps(req1).encode(), method="POST")).read()

        # 2. Tool-only continuation (no new human input) passes without manufacturing a user row.
        tool_msgs = [
            p_row,
            {"role": "assistant", "content": "calling tool", "tool_calls": [{"id": "t1"}]},
            {"role": "tool", "tool_call_id": "t1", "content": "tool result"},
        ]
        req_tool = {"messages": [
            {"role": "user", "content": p_row["content"]},
            {"role": "assistant", "content": "calling tool"},
            {"role": "tool", "tool_call_id": "t1", "content": "tool result"},
        ]}
        receipt_tool = verify_outbound_admitted_messages(tool_msgs, req_tool)
        assert receipt_tool["checked"] == 0

        # 3. Steer delivered after first tool batch arrives verbatim exactly once.
        s_row = steer_user_row(steer_text)
        msgs_with_steer = [*tool_msgs, s_row]
        req_steer = {"messages": [
            *req_tool["messages"],
            {"role": "user", "content": s_row["content"]},
        ]}
        receipt_steer = verify_outbound_admitted_messages(msgs_with_steer, req_steer)
        assert receipt_steer["checked"] == 1 and receipt_steer["admissions"][0]["kind"] == "steer"
        urlopen(Request(f"http://127.0.0.1:{port}/v1/messages", data=json.dumps(req_steer).encode(), method="POST")).read()

        # 4. Structured parts + image attachment preserved.
        structured_parts = [
            {"type": "text", "text": prompt_text},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBOR"}},
        ]
        img_row = {"role": "user", "content": structured_parts}
        stamp_admission(img_row, structured_parts, kind="prompt")
        assert verify_outbound_admitted_messages([img_row], {"messages": [{"role": "user", "content": structured_parts}]})["checked"] == 1

        # Deliberately strip image attachment -> fails before HTTP call!
        with pytest.raises(AdmittedMessageIntegrityError) as img_exc:
            verify_outbound_admitted_messages(
                [img_row],
                {"messages": [{"role": "user", "content": [{"type": "text", "text": prompt_text}]}]},
            )
        assert img_exc.value.reason == "missing_image_part"

        # 5. Deliberately drop/empty steer -> fails before HTTP call (captured_bodies count stays 2!).
        before_count = len(captured_bodies)
        with pytest.raises(AdmittedMessageIntegrityError) as drop_exc:
            verify_outbound_admitted_messages(
                msgs_with_steer,
                {"messages": [*req_tool["messages"], {"role": "user", "content": ""}]},
            )
        assert drop_exc.value.kind == "steer"
        assert steer_text not in str(drop_exc.value)
        assert len(captured_bodies) == before_count

        # Verify HTTP receiver captured exact prompt and exact steer once each.
        assert captured_bodies[0]["messages"][0]["content"].count(prompt_text) == 1
        assert captured_bodies[1]["messages"][0]["content"].count(prompt_text) == 1
        assert captured_bodies[1]["messages"][-1]["content"].count(steer_text) == 1
    finally:
        server.shutdown()
        server.server_close()
