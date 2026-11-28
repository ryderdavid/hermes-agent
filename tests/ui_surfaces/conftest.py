"""Shared fixtures for tests/ui_surfaces."""

import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "ui_surfaces"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def db(tmp_path):
    """A SessionDB with two unrelated stored conversations, ``chat`` and ``other``."""
    from hermes_state import SessionDB
    store = SessionDB(db_path=tmp_path / "state.db")
    for session_id in ("chat", "other"):
        store.create_session(session_id, source="desktop")
    yield store
    store.close()
