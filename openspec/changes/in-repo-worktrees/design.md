# Design

## Context

- `<repo>/.worktrees/<name>` is already Hermes's own layout. `hermes -w`, Kanban, subagents and
  the dashboard all create trees there, and the pruner, sweep and gc scan it. Each site built the
  path itself.
- The sites did not agree on what `<repo>` was:
  - `hermes -w` and subagents used the checkout they ran in (`--show-toplevel`). Run from inside a
    Hermes tree, that nested the new tree inside it.
  - The dashboard used git's main checkout, the first entry of `git worktree list`. For
    hermes-agent that is the live install `~/.hermes/hermes-agent`.
- Epic-run checkouts are the one kind of git worktree made outside any repo, under
  `run_artifacts_root`.

## Decisions

1. **`<repo>` is the checkout being worked in, or its owner when it is a Hermes tree** (Ryder,
   2026-12-06).
   - It matches how Ryder works: `~/Code/<project>` is canonical, even where git's main checkout
     lives elsewhere (hermes-agent).
   - It keeps trees where the epic-run Docker VM can see them.
   - Detecting the owner by shape (the parent folder is named `.worktrees`) needs no git call.
     The same shape is what the pruner and resume already trust.
2. **No setting.** The folder name is a constant (`WORKTREES_DIR`). Nothing to validate, store or
   show in a UI. The earlier `worktrees:` config section is not used.
3. **Enforced by a test, not by convention.** `test_no_code_outside_the_helper_builds_a_worktrees_path`
   scans the code for the literal. The only allowed files are the helper and folder skip-lists.
4. **Folder scans go through the helper too.**
   - The pruner, sweep, gc and cron maintenance read `worktrees_dir(repo)`.
   - That changes nothing for a normal checkout.
   - For a registered repo that is itself a Hermes tree, the scan now finds the owner's folder,
     which is where its trees are made now.
5. **Registry and resume records name the owning checkout**, so the pruner scans where the tree
   is and resume's "direct child of the repo's worktree folder" check still holds.
6. **Epic-run checkouts wait for milestone 2.** Moving them into `<repo>/.worktrees` needs:
   - the pruner and sweep to skip `run-*` trees, the way they skip Kanban `t_<hex>` trees, so a
     tree is never reaped mid-run
   - the run-worker container bindings, documented as "everything lives under
     `run_artifacts_root`", to bind the checkout from the repo
   - a check that the repo is inside a writable `vm_mounts` folder

## Risks

- **Dashboard trees for hermes-agent move** from `~/.hermes/hermes-agent/.worktrees` to
  `~/Code/hermes-agent/.worktrees`. No tree exists in the old folder today. Resume and the pruner
  still read old recorded paths.
- **The dashboard now appends `.worktrees/` to the checkout's `.gitignore`**, as `hermes -w`
  already did. The first new tree in a repo that lacks the line edits a tracked file.
