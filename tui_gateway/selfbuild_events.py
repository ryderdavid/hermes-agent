"""The ``selfbuild.run`` notification frame (contract in ``contracts/selfbuild.py``).

Built here, next to the other wire frames, and written by ``gateway/selfbuild/chat.py`` to every
connected client of the run's profile. No server import: the gateway process builds frames too.
"""

from __future__ import annotations


def run_frame(event: dict) -> dict:
    """The JSON-RPC notification of one run change (protocol §5). ``session_id`` on the envelope
    is the run's origin session and is absent for a run that has none."""
    frame = {"jsonrpc": "2.0", "method": "event", "params": {"type": "selfbuild.run", "payload": {
        "run": event["run"], "channels": event["channels"]}}}
    if event.get("session_id"):
        frame["params"]["session_id"] = event["session_id"]
    return frame
