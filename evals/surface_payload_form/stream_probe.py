"""The gateway's streaming path, in-process, for one model turn (openspec surface-streaming SS9, bead dc5.21).

:class:`StreamProbe` is an ``agent.tool_arg_stream`` listener (``begin`` / ``fragment``), as
``tui_gateway.methods_surfaces`` attaches to a session agent. The routes hand it to the gateway's own stream
consumers (the chat-completions ``_ToolCallAccumulator`` for the DirectSDK plugin, ``_consume_codex_event_stream``
for Codex), and each ``ui_render`` call's fragments go to ``ui_surfaces.streaming.SurfaceStream``, exactly as
``_surface_stream_fragment`` feeds them. Each list ``SurfaceStream.feed`` returns is one ``ui.surface.stream``
event the gateway would send. Nothing is sent anywhere; only the times are kept.

Per turn it records, in seconds from when the request was sent: the first argument fragment of a ``ui_render``
call, the first message the A2UI SDK emitted (whole and checked against the catalog), and the first
``ui.surface.stream`` part. It also counts parts and messages, and whether the stream stopped early (a
payload the SDK refused, or an argument object the reader could not follow). To explain a late first part, it
notes how many argument characters had arrived when the call's ``name`` became known (the gateway resolves the
card only then, holding the ``a2ui`` text until it does) and when the SDK emitted its first message.
"""

from __future__ import annotations

import time
from typing import Callable

STREAM_TOOL = "ui_render"


class StreamProbe:
    def __init__(self, surface_id: str, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.surface_id, self.clock = surface_id, clock
        self.sent_at: float | None = None
        self.streams: dict = {}
        self.first_fragment_at = self.first_message_at = self.first_part_at = None
        self.parts = 0
        self.fragments = 0
        self.chars = 0
        self.name_at_chars = self.first_message_at_chars = None

    # agent.tool_arg_stream listener ------------------------------------------------------------------------
    def begin(self) -> None:
        """A new model response: the gateway drops the streams of calls that never ran."""
        self.streams.clear()

    def fragment(self, call_id: str, tool_name: str, text: str) -> None:
        if tool_name != STREAM_TOOL:
            return
        from ui_surfaces import a2ui, streaming
        now = self.clock()
        self.fragments += 1
        self.chars += len(text)
        if self.first_fragment_at is None:
            self.first_fragment_at = now
        stream = self.streams.get(call_id)
        if stream is None:
            # A new card at revision 1, against the catalog a v1.1 viewer gets (a2ui.choose_catalog).
            stream = self.streams[call_id] = streaming.SurfaceStream(
                tool_name, call_id, lambda _name: (self.surface_id, 1, a2ui.HERMES_CATALOG_ID), clock=self.clock)
        parts = stream.feed(text)
        if stream.surface_id is not None and self.name_at_chars is None:
            self.name_at_chars = self.chars
        if stream._applied and self.first_message_at is None:  # the SDK's first emitted message
            self.first_message_at, self.first_message_at_chars = now, self.chars
        if parts:
            self.parts += len(parts)
            if self.first_part_at is None:
                self.first_part_at = now

    # the turn's measures -------------------------------------------------------------------------------------
    def start(self) -> None:
        self.sent_at = self.clock()

    def measures(self) -> dict:
        since = lambda at: None if at is None or self.sent_at is None else round(at - self.sent_at, 3)
        messages = sum(len(s._applied) for s in self.streams.values())
        stopped = any(s._dead and not s.reader.complete for s in self.streams.values())
        return {"first_fragment_s": since(self.first_fragment_at), "first_message_s": since(self.first_message_at),
                "first_part_s": since(self.first_part_at), "stream_parts": self.parts,
                "stream_messages": messages, "stream_fragments": self.fragments, "stream_stopped": stopped,
                "arg_chars": self.chars, "name_at_chars": self.name_at_chars,
                "first_message_at_chars": self.first_message_at_chars}
