"""`hermes profile create --standalone`: a test profile is never served by the live multiplexer.

The multiplexer's served set is ``profiles_to_serve(multiplex=True)``; it rescans on every create
signal and every 30 s. A profile created first and marked ``gateway.standalone: true`` afterwards is
served (cron ticks, MCP discovery) for every rescan in between. ``--standalone`` writes the key into
the staging tree before the publish rename, so no rescan can ever see the profile unmarked.
Regression for hermes-agent-dkt.57.
"""
import argparse
import os
from argparse import Namespace
from pathlib import Path

import pytest

from hermes_cli import profiles


@pytest.fixture()
def profile_env(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    default_home = tmp_path / ".hermes"
    default_home.mkdir(exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.setattr(profiles, "_maybe_register_gateway_service", lambda canon: None)
    return tmp_path


def _served() -> set[str]:
    return {name for name, _home in profiles.profiles_to_serve(multiplex=True)}


def _rescan_at_every_step(monkeypatch, seen: list[set[str]]) -> None:
    """Run a multiplexer rescan at each point of the create where one could land: while the staging
    tree is built, while its layout is finished, and the instant after the publish rename."""
    from hermes_cli import profiles_initialization

    real_bootstrap = profiles._bootstrap_profile_dir
    real_finish = profiles_initialization.finish_profile_layout
    real_rename = os.rename

    def bootstrap(*a, **kw):
        seen.append(_served())
        real_bootstrap(*a, **kw)
        seen.append(_served())

    def finish(*a, **kw):
        seen.append(_served())
        real_finish(*a, **kw)
        seen.append(_served())

    def rename(src, dst, *a, **kw):
        real_rename(src, dst, *a, **kw)
        seen.append(_served())

    monkeypatch.setattr(profiles, "_bootstrap_profile_dir", bootstrap)
    monkeypatch.setattr(profiles_initialization, "finish_profile_layout", finish)
    monkeypatch.setattr(profiles.os, "rename", rename)


@pytest.mark.parametrize("clone", [None, "config", "all"])
def test_standalone_profile_never_appears_in_served_profiles_even_mid_create(profile_env, monkeypatch, clone):
    (profile_env / ".hermes" / "config.yaml").write_text("model:\n  default: m\n", encoding="utf-8")
    seen: list[set[str]] = []
    _rescan_at_every_step(monkeypatch, seen)
    notified: list[str] = []
    monkeypatch.setattr(profiles, "_notify_multiplexer", notified.append)

    home = profiles.create_profile("epic-test", no_alias=True, standalone=True,
                                   clone_config=clone == "config", clone_all=clone == "all")

    assert len(seen) >= 3, "the simulated rescans ran during the create"
    assert all("epic-test" not in served for served in seen), seen
    assert "epic-test" not in _served()
    assert profiles.profile_is_standalone(home)
    # Installed-profile enumerations still list it; the multiplexer is not asked to serve it.
    assert "epic-test" in dict(profiles.profiles_to_serve(True, include_standalone=True))
    assert notified == []


def test_standalone_keeps_the_seeded_config(profile_env):
    from hermes_cli.config import read_user_config_raw

    (profile_env / ".hermes" / "config.yaml").write_text(
        "model:\n  default: m\ngateway:\n  multiplex_profiles: true\n", encoding="utf-8")
    home = profiles.create_profile("epic-test", no_alias=True, clone_config=True, standalone=True)
    cfg = read_user_config_raw(home / "config.yaml")
    assert cfg["gateway"] == {"standalone": True}  # clone's multiplex flag still stripped
    assert cfg["model"]["default"] == "m"


def test_without_standalone_the_profile_is_served(profile_env, monkeypatch):
    """Control: the same create without the flag is picked up by the very next rescan."""
    monkeypatch.setattr(profiles, "_notify_multiplexer", lambda canon: None)
    profiles.create_profile("member", no_alias=True)
    assert "member" in _served()


def test_failed_standalone_write_publishes_nothing(profile_env, monkeypatch):
    monkeypatch.setattr(profiles, "profile_is_standalone", lambda home: False)
    with pytest.raises(RuntimeError, match="standalone"):
        profiles.create_profile("epic-test", no_alias=True, standalone=True)
    assert not profiles.get_profile_dir("epic-test").exists()
    assert not any((profile_env / ".hermes" / "profiles").iterdir())


def test_cli_flag_reaches_create(profile_env, monkeypatch, capsys):
    from hermes_cli import profile_cmd
    from hermes_cli.subcommands.profile import build_profile_parser

    top = argparse.ArgumentParser()
    build_profile_parser(top.add_subparsers(dest="command"), cmd_profile=lambda args: None)
    args = top.parse_args(["profile", "create", "epic-test", "--standalone", "--no-alias", "--no-skills"])
    assert args.standalone is True
    monkeypatch.setattr(profiles, "seed_profile_skills", lambda *a, **kw: None)

    profile_cmd._profile_create(args)

    assert profiles.profile_is_standalone(profiles.get_profile_dir("epic-test"))
    assert "epic-test" not in _served()
    assert "never served by the multiplexed gateway" in capsys.readouterr().out
