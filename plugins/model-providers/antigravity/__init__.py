"""Antigravity (route A of openspec gemini-chat-routes): a chat's whole turn runs in the owner's signed-in
``agy acp`` over ACP, paid by the Antigravity subscription (GR1, GR2, GR12).

A declaration only. The runtime is resolved by name (``hermes_cli.runtime_provider``), the picker row and the
model list come from :mod:`agent.antigravity_route`, and the turn runs in :mod:`agent.antigravity_runtime`.
``auth_type`` is its own value so no generic path (external-process clients, API-key listing, auxiliary
routing) treats it as an HTTP or text-emulated ACP provider: agy owns its sign-in, and Hermes never passes it a
credential.
"""

from providers import register_provider
from providers.base import ProviderProfile


def _account_status():
    from agent.antigravity_route import account_status
    return account_status()


antigravity = ProviderProfile(
    name="antigravity", aliases=("antigravity-acp", "agy"), api_mode="antigravity_acp",
    display_name="Antigravity", description="Antigravity CLI on your subscription (experimental)",
    env_vars=(), base_url="acp://agy", auth_type="antigravity_acp",
    supports_health_check=False, supports_model_listing=False, local=False,
    # The desktop Accounts tab: agy signs itself in (run it once on the Mac); Hermes never holds its credential.
    account_card={"name": "Antigravity (Subscription, Experimental)", "flow": "external", "cli_command": "agy",
                  "docs_url": "https://antigravity.google/docs/cli/"},
    account_status=_account_status,
)

register_provider(antigravity)
