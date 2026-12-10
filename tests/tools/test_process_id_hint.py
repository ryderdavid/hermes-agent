"""An unknown process ID that is not shaped like one gets a hint on where real IDs come from
(hermes-agent-1ag.19: a worker called process_manage with session_id "PLACEHOLDER")."""

import pytest

from tools.process_registry import ProcessRegistry
from tools.process_registry_not_found import not_found as _not_found


@pytest.mark.parametrize("bad", ["PLACEHOLDER", "<session_id>", "proc_PLACEHOLDER", "the-id", ""])
def test_placeholder_ids_get_a_hint(bad):
    out = _not_found(bad)
    assert out["status"] == "not_found"
    assert "hint" in out and "terminal call" in out["hint"]


@pytest.mark.parametrize("real", ["proc_7a6bdb95e388", "7a6bdb95e388", "proc_7a6b"])
def test_real_shaped_ids_get_no_hint(real):
    out = _not_found(real)
    assert out == {"status": "not_found", "error": f"No process with ID {real}"}


def test_poll_with_placeholder_carries_the_hint():
    out = ProcessRegistry().poll("PLACEHOLDER")
    assert out["status"] == "not_found" and "hint" in out
