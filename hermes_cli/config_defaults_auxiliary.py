"""Pure-data factory for auxiliary model configuration defaults."""


def _aux(timeout, *, reasoning_effort=True, **extra):
    """Standard auxiliary-task model block (see DEFAULT_CONFIG["auxiliary"]).

    reasoning_effort=False omits that key (MoA blocks configure depth per slot);
    ``extra`` keys are appended after the standard ones.
    """
    d = {"provider": "auto", "model": "", "base_url": "", "api_key": "", "timeout": timeout, "extra_body": {}}
    if reasoning_effort:
        d["reasoning_effort"] = ""
    d.update(extra)
    return d


# ``auxiliary.activity_summary``: purpose labels for ambiguous tool rows and the self-improvement card's
# lesson (agent/tool_activity.py, agent/review_lesson.py). Runs off the main path and only on a fast
# route: a route pinned here, or the main provider's fast model when it differs from the main model,
# never the main model itself. enabled=false keeps the deterministic labels and receipt-only cards.
_ACTIVITY_SUMMARY = {"enabled": True, "prefer_fast_model": True, **_aux(10)}
