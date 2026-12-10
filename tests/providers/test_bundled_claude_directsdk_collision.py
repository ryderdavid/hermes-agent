"""The Claude subscription plugin ships bundled (``plugins/model-providers/claude-subscription-directsdk-experimental``)
while installs made before that still carry a copy under ``$HERMES_HOME/plugins/`` (hermes-agent-dc5.20).

The rule these tests pin: a copy in the profile home, flat (``plugins/<dir>``, ``kind: model-provider``) or
nested (``plugins/model-providers/<dir>``), wins over the bundled profile of the same name, whatever the
directory is called; the bundled profile serves only once no home copy registers that name. A directory
whose name starts with ``.`` or ``_`` is never scanned. No network: provider discovery imports modules only.
"""

from __future__ import annotations

import socket
import sys
import textwrap
from pathlib import Path

import pytest

NAME = "claude-subscription-directsdk-experimental"
BUNDLED_MODULE = "plugins.model_providers.claude_subscription_directsdk_experimental"
_USER_COPY = textwrap.dedent(
    f"""
    from providers import register_provider
    from providers.base import ProviderProfile

    register_provider(ProviderProfile(name="{NAME}", base_url="process://user-copy", auth_type="external_process"))
    """
)


@pytest.fixture(autouse=True)
def _no_sockets(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("provider discovery opened a socket")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def _clear_provider_caches():
    import providers as _pkg

    _pkg._REGISTRY.clear()
    _pkg._ALIASES.clear()
    _pkg._PROVIDER_LIST_CACHE = None
    _pkg._discovered = False
    for mod in list(sys.modules):
        if mod.startswith(("plugins.model_providers", "_hermes_user_provider")):
            del sys.modules[mod]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    # A machine with Claude Code installed must not leak it into the plugin's import-time lookup.
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", str(tmp_path / "no-such-claude"))
    _clear_provider_caches()
    yield tmp_path
    _clear_provider_caches()


def _user_copy(directory: Path) -> None:
    directory.mkdir(parents=True)
    (directory / "plugin.yaml").write_text(f"name: {NAME}\nkind: model-provider\n", encoding="utf-8")
    (directory / "__init__.py").write_text(_USER_COPY, encoding="utf-8")


def test_the_bundled_copy_serves_when_the_home_has_none(home):
    import providers
    profile = providers.get_provider_profile(NAME)

    assert profile is not None and profile.base_url == "process://claude-subscription-directsdk-experimental"
    assert providers._SOURCES[NAME] == "bundled"
    assert type(profile).__module__.startswith(BUNDLED_MODULE)
    import importlib
    assert importlib.import_module(f"{BUNDLED_MODULE}.directsdk").Client.streams_tool_arguments is True


@pytest.mark.parametrize("where", ["plugins/" + NAME, "plugins/model-providers/" + NAME, "plugins/renamed-dir"])
def test_a_home_copy_of_the_same_name_shadows_the_bundled_one(home, where):
    _user_copy(home / where)
    import providers

    assert providers.get_provider_profile(NAME).base_url == "process://user-copy"
    assert BUNDLED_MODULE in sys.modules  # the bundled copy was imported, but the home copy answers


@pytest.mark.parametrize("aside", ["plugins/." + NAME + ".bak", "plugins/_" + NAME, "plugin-backups/" + NAME])
def test_a_home_copy_moved_aside_lets_the_bundled_one_serve(home, aside):
    _user_copy(home / aside)
    import providers

    assert providers.get_provider_profile(NAME).base_url == "process://claude-subscription-directsdk-experimental"
