"""A ``ui_render`` / ``ui_ask`` card while the model is still writing it (openspec surface-streaming, SS1-SS6).

The provider streams the call's argument JSON in fragments (``agent.tool_arg_stream``). :class:`ArgumentReader`
reads that object as it grows and hands on the characters of the ``a2ui`` string, decoded; ``name``,
``title``, ``fallback_text`` and ``data`` are recorded once they complete. :class:`SurfaceStream` feeds the
``a2ui`` text to the A2UI SDK's response stream (``open_stream``, Express or Direct JSON, with the SDK's
default progressive keys) and collects the messages the SDK emits: each is whole and has been checked
against the catalog. Half-written JSON is never handed on.

The messages become ``ui.surface.stream`` parts of the pending revision (the committed revision plus one),
batched at most every :data:`BATCH_SECONDS`. Nothing here is stored and nothing decides: the compile at tool
completion (``a2ui.compile_surface``) is still the authority, and it commits the revision with the normal
snapshot. Once the argument object is complete the stream stops sending, so a provider that delivers a call
in one piece produces no part at all, only the snapshot.

The SDK is imported inside the functions, as in ``a2ui``.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

from . import a2ui
from .envelope import payload_bytes
from .limits import MAX_PAYLOAD_BYTES
from .size_hint import size_hint

STREAM_TOOLS = ("ui_render", "ui_ask")
SOURCE_KEY = "a2ui"
# SS5: parts go out at most this often; the app applies at most once per frame anyway.
BATCH_SECONDS = 0.05
# Recorded argument values (all but the source) are short; a longer one is not kept.
_MAX_RECORDED_CHARS = 64 * 1024
_WS = " \t\r\n"


class ArgumentReader:
    """An incremental reader for one tool call's argument object (SS2).

    ``feed`` returns the characters of the ``a2ui`` string that the fragment completed, decoded. Every other
    top-level value is recorded in ``values`` once it completes (strings decoded, anything else parsed as
    JSON). ``complete`` turns true when the object closes; ``failed`` when the text is not an object this
    reader can follow, after which it reads nothing more."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.complete = self.failed = False
        self._state = "start"
        self._key = ""
        self._chars: list[str] = []   # the key or recorded string being decoded
        self._escape: str | None = None  # an escape sequence being read, from its backslash
        self._high: str | None = None    # a high surrogate waiting for its low half
        self._raw: list[str] = []     # a non-string value, as written
        self._depth = 0
        self._raw_string = self._raw_escaped = False

    def feed(self, text: str) -> str:
        out: list[str] = []
        for ch in text:
            if self.failed or self.complete:
                break
            self._step(ch, out)
        return "".join(out)

    def _fail(self) -> None:
        self.failed = True

    def _step(self, ch: str, out: list[str]) -> None:
        state = self._state
        if state in ("key", "string"):
            self._string_char(ch, out)
        elif state == "raw":
            self._raw_char(ch)
        elif ch in _WS:
            return
        elif state == "start":
            if ch == "{":
                self._state = "key_or_end"
            else:
                self._fail()
        elif state in ("key_or_end", "key_only"):
            if ch == '"':
                self._state, self._chars = "key", []
            elif ch == "}" and state == "key_or_end":
                self.complete = True
            else:
                self._fail()
        elif state == "colon":
            if ch == ":":
                self._state = "value"
            else:
                self._fail()
        elif state == "value":
            if ch == '"':
                self._state, self._chars = "string", []
            else:
                self._state, self._raw, self._depth = "raw", [], 0
                self._raw_string = self._raw_escaped = False
                self._raw_char(ch)
        elif state == "after_value":
            if ch == ",":
                self._state = "key_only"
            elif ch == "}":
                self.complete = True
            else:
                self._fail()

    def _string_char(self, ch: str, out: list[str]) -> None:
        if self._escape is not None:
            self._escape += ch
            if self._escape[1] != "u" or len(self._escape) == 6:
                self._decoded(self._escape, out)
                self._escape = None
            return
        if ch == "\\":
            self._escape = ch
        elif ch == '"':
            self._end_string()
        else:
            self._emit(ch, out)

    def _decoded(self, escape: str, out: list[str]) -> None:
        try:
            if self._high is not None:
                text, self._high = json.loads(f'"{self._high}{escape}"'), None
            elif escape[1] == "u" and "D800" <= escape[2:].upper() <= "DBFF":  # a high surrogate
                self._high = escape
                return
            else:
                text = json.loads(f'"{escape}"')
        except (ValueError, json.JSONDecodeError):
            self._fail()
            return
        for ch in text:
            self._emit(ch, out)

    def _emit(self, ch: str, out: list[str]) -> None:
        if self._state == "string" and self._key == SOURCE_KEY:
            out.append(ch)
        elif len(self._chars) < _MAX_RECORDED_CHARS:
            self._chars.append(ch)

    def _end_string(self) -> None:
        if self._state == "key":
            self._key, self._state = "".join(self._chars), "colon"
            return
        if self._key != SOURCE_KEY and len(self._chars) < _MAX_RECORDED_CHARS:
            self.values[self._key] = "".join(self._chars)
        self._state = "after_value"

    def _raw_char(self, ch: str) -> None:
        if self._raw_string:
            self._raw.append(ch)
            if self._raw_escaped:
                self._raw_escaped = False
            elif ch == "\\":
                self._raw_escaped = True
            elif ch == '"':
                self._raw_string = False
            return
        if self._depth == 0 and (ch in _WS or ch in ",}"):
            self._end_raw()
            if not self.failed and ch not in _WS:
                self._step(ch, [])  # the comma or the closing brace, read as after a value
            return
        self._raw.append(ch)
        if ch == '"':
            self._raw_string = True
        elif ch in "{[":
            self._depth += 1
        elif ch in "}]":
            self._depth -= 1
            if self._depth < 0:
                self._fail()
            elif self._depth == 0:
                self._end_raw()

    def _end_raw(self) -> None:
        text = "".join(self._raw)
        try:
            self.values[self._key] = json.loads(text)
        except json.JSONDecodeError:
            self._fail()
            return
        self._state = "after_value"


def _json_stream_class():
    """The SDK's Direct JSON response stream, with the gateway's surface and catalog ids put on each message
    before the SDK checks it, as ``a2ui.compile_surface`` does: the model leaves them out, or names its own.
    For a version 1 viewer, what catalog 1.1 added is dropped before the check, as the snapshot drops it."""
    from a2ui.inference_formats.direct_json.response_stream import DirectJsonResponseStream

    class GatewayIdsJsonStream(DirectJsonResponseStream):
        def __init__(self, parser, *, state, surface_id: str, catalog_id: str) -> None:
            self._surface_id, self._catalog_id = surface_id, catalog_id
            super().__init__(parser, wrapped=False, state=state)

        def _check(self, envelope, *, closed):
            if isinstance(envelope, dict):
                for kind in ("createSurface", "updateComponents", "updateDataModel"):
                    if isinstance(body := envelope.get(kind), dict):
                        body["surfaceId"] = self._surface_id
                        if kind == "createSurface":
                            body["catalogId"] = self._catalog_id
                envelope.setdefault("version", a2ui.VERSION)
                if self._catalog_id == a2ui.HERMES_V1_CATALOG_ID:
                    a2ui._downgrade_to_v1([envelope])
            return super()._check(envelope, closed=closed)

    return GatewayIdsJsonStream


def open_sdk_stream(source_start: str, surface_id: str, catalog_id: str):
    """The SDK response stream for a payload that starts with *source_start* (its first non-blank
    character), or ``None`` for a form that is not streamed (a tagged ``<a2ui>`` wrapper). Each form reads
    against the catalog its snapshot compile uses (``a2ui.compile_surface``)."""
    catalog = a2ui._catalog(catalog_id)
    if source_start in "[{":
        from a2ui.constants import DEFAULT_PROGRESSIVE_KEYS
        from a2ui.inference_formats.direct_json.parser import DirectJsonParser
        from a2ui.utils import RendererState
        parser = DirectJsonParser([catalog], progressive_keys=DEFAULT_PROGRESSIVE_KEYS)
        return _json_stream_class()(parser, state=RendererState([catalog]), surface_id=surface_id,
                                    catalog_id=catalog_id)
    if source_start == "<":
        return None
    from a2ui.inference_formats.express import ExpressParser
    return ExpressParser([a2ui._express_catalog(catalog_id)], surface_id=surface_id).open_stream(wrapped=False)


class SurfaceStream:
    """One ``ui_render`` / ``ui_ask`` call's card while it streams.

    ``resolve(name)`` is asked once, when the call's ``name`` is known, for ``(surface_id, pending revision,
    catalog id)``, or ``None`` when this call is not streamed (the snapshot at tool completion still comes).
    ``feed`` returns the ``ui.surface.stream`` payloads ready to send: at most one, batched. ``sent`` says
    whether any part went out, which is when a failure must be withdrawn (``ui.surface.stream_abort``)."""

    def __init__(self, tool: str, call_id: str, resolve: Callable[[str], tuple | None], *,
                 max_bytes: int = MAX_PAYLOAD_BYTES, clock: Callable[[], float] = time.monotonic) -> None:
        self.tool, self.call_id = tool, call_id
        self.lock = threading.Lock()  # one feed at a time, and a commit waits for the feed in progress
        self.reader = ArgumentReader()
        self.surface_id: str | None = None
        self.revision: int | None = None
        self.catalog_id: str | None = None
        self.seq = 0
        self.sent = False
        self.settled = False  # committed or withdrawn: nothing more is sent
        self._resolve, self._clock, self._max_bytes = resolve, clock, max_bytes
        self._dead = False    # not streamed (any more); the snapshot still comes
        self._resolved = False
        self._source: list[str] = []  # source text not yet given to the SDK
        self._started = False         # the source's form is known and the SDK stream is open
        self._sdk = None
        self._pending: list[dict] = []
        self._applied: list[dict] = []
        self._bytes = 0
        self._last_sent = float("-inf")
        self._last_hint: dict | None = None

    @property
    def name(self) -> str | None:
        name = self.reader.values.get("name")
        return name.strip() if isinstance(name, str) else None

    def feed(self, fragment: str) -> list[dict]:
        if self._dead or self.settled:
            return []
        text = self.reader.feed(fragment)
        if self.reader.failed:
            self._dead = True
            return []
        self._source.append(text)
        if not self._resolved and self.name is not None:
            self._resolved = True
            target = self._resolve(self.name)
            if target is None:
                self._dead = True
                return []
            self.surface_id, self.revision, self.catalog_id = target
        if self.surface_id is not None:
            self._read_source()
        if self._dead or self.reader.complete:
            # The call is whole: the snapshot that follows replaces anything not sent yet.
            self._dead = self._dead or self.reader.complete
            self._pending.clear()
            return []
        return self._flush()

    def _read_source(self) -> None:
        text = "".join(self._source)
        if not self._started:
            stripped = text.lstrip(_WS)
            if stripped.startswith("```"):
                if "\n" not in stripped:
                    return  # the fence's first line is not finished yet
                stripped = stripped.split("\n", 1)[1].lstrip(_WS)
            if not stripped or stripped.startswith("`"):
                return
            if len(text) > self._max_bytes:
                self._dead = True
                return
            try:
                self._sdk = open_sdk_stream(stripped[0], self.surface_id, self.catalog_id)
            except Exception:  # health: allow BLE001 -- streaming is optional; the snapshot still comes
                self._sdk = None
            if self._sdk is None:
                self._dead = True
                return
            self._started, text = True, stripped
        self._source.clear()
        if text:
            self._sdk_feed(text)

    def _sdk_feed(self, text: str) -> None:
        from a2ui.parser.messages import to_message_dicts
        try:
            parts = self._sdk.feed(text)
        except Exception as exc:  # health: allow BLE001 -- the SDK refused the payload; the compile decides
            parts, self._dead = list(getattr(exc, "partial_results", None) or ()), True
        for part in parts:
            messages = getattr(part, "a2ui", None)
            if messages:
                messages = to_message_dicts(messages)
                if self.catalog_id == a2ui.HERMES_V1_CATALOG_ID:
                    a2ui._downgrade_to_v1(messages)  # Express names 1.1 additions; a version 1 viewer drops them
                    if a2ui.unknown_components(messages, self.catalog_id) or a2ui.beyond_v1_limits(messages):
                        # A component 1.1 added (Sequence), or a list past what version 1 takes (a Diagram of
                        # more than 40 nodes): the compile refuses the call.
                        self._dead = True
                        return
                for message in messages:
                    self._add(message)

    def _add(self, message: dict) -> None:
        data = self.reader.values.get("data")
        if isinstance(data, str):
            try:
                data = json.loads(data) if data.strip() else None
            except json.JSONDecodeError:
                data = None
        body = message.get("createSurface")
        if isinstance(body, dict) and isinstance(data, dict):
            model = body.get("dataModel")
            body["dataModel"] = {**(model if isinstance(model, dict) else {}), **data}
        size = payload_bytes({"messages": [message]})
        if self._bytes + size > self._max_bytes:
            self._dead = True  # a payload past the limit is refused at completion anyway
            return
        self._bytes += size
        self._pending.append(message)
        self._applied.append(message)

    def _flush(self) -> list[dict]:
        now = self._clock()
        if not self._pending or now - self._last_sent < BATCH_SECONDS:
            return []
        part = {"surface_id": self.surface_id, "revision": self.revision, "seq": self.seq,
                "messages": list(self._pending)}
        hint = size_hint({"messages": self._applied})
        if hint is not None and hint != self._last_hint:
            part["size_hint"] = self._last_hint = hint
        self._pending.clear()
        self.seq += 1
        self._last_sent, self.sent = now, True
        return [part]
