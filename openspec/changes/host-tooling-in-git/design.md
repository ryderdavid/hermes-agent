# Design

## Decisions

1. **The overlay repo, not hermes-agent.** The scripts name this Mac's paths, launchd labels and
   Colima profiles. They are host setup, which is what the overlay repo is for. hermes-agent stays
   portable.
2. **Symlinks keep the old paths.** Claude Code's settings, Hermes's hook config, docs and Beads
   memories name `~/.local/bin/...` and `~/Code/handoffs/...`. A symlink means nothing else changes.
   The deploy script logs into `~/Code/handoffs/` by absolute path, so moving it changes nothing.
3. **Commit only what this work touched.** The overlay has 198 unrelated pending entries. Each
   commit here names its files explicitly.
4. **Secrets never enter git.** Before each commit: `git diff --cached` is checked for key-like
   strings, and `config.yaml`, `.env` and `auth*.json` stay ignored.

## Risks

- **A symlinked hook breaks if the overlay is moved.** The check script reports it.
- **Another session editing a script at its old path edits the overlay copy through the symlink.**
  That is intended: there is one copy.
