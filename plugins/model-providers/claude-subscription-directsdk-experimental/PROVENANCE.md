# Provenance

This directory is a vendored copy of the `claude-subscription-directsdk`
model-provider plugin, bundled with hermes-agent so it ships with deploys
instead of living only under `~/.hermes/plugins/`.

| | |
|---|---|
| Upstream | https://github.com/NousResearch/hermes-official-plugins |
| Subdirectory | `claude-subscription-directsdk` |
| Commit | `e7a218f26db88426ab3e7376f0e000b6e356f5e7` |
| Version | 0.3.4 (`plugin.yaml`, `pyproject.toml`) |
| License | MIT, see `LICENSE` (kept unchanged) |
| Imported | 2026-12-07, verbatim from the installed copy (`.hermes-catalog.json` records the catalog install) |

The first commit that adds this directory is the upstream code unchanged
(caches excluded); every local change is a later commit, so
`git log -p -- plugins/model-providers/claude-subscription-directsdk-experimental`
lists them. Ruff skips this directory (`ruff.toml`, `ruff.pre-commit.toml`):
it keeps upstream's own style.

Local changes:

- Tool-call arguments stream to Hermes as OpenAI `tool_calls` deltas while
  Claude writes them (bead `hermes-agent-dc5.20`, openspec
  `surface-streaming` task 2.0).

Its own tests run from this directory with the hermes-agent test
interpreter: `HERMES_AGENT_REPO=<hermes-agent checkout> python -m pytest -q tests`.
