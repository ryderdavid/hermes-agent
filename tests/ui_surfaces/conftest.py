"""Shared fixtures for tests/ui_surfaces."""

import json
import re
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "ui_surfaces"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def honest(args: dict) -> dict:
    """``ui_render`` *args* with provenance, unit and as_of on every one-line Metric, as catalog 1.1
    requires. A version 1 viewer gets them dropped, so its envelope is still the version 1 golden."""
    return {**args, "a2ui": re.sub(r"^(\w+ = Metric\(.*)\)$", r'\1, provenance="measured", unit="USD", '
                                   r'as_of="2026-11-28T08:00:00Z")', args["a2ui"], flags=re.MULTILINE)}


@pytest.fixture
def db(tmp_path):
    """A SessionDB with two unrelated stored conversations, ``chat`` and ``other``."""
    from hermes_state import SessionDB
    store = SessionDB(db_path=tmp_path / "state.db")
    for session_id in ("chat", "other"):
        store.create_session(session_id, source="desktop")
    yield store
    store.close()
