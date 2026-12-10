"""Self-build: the owner types ``@Hermes fix this`` and Hermes changes its own code.

A tagged message becomes a *run*: context is captured from the chat, a Beads issue is filed in
the right repository, a coding agent works it in its own worktree, the repository's checks run,
and a tagged build is published to the DEV channel only. Promotion to the main channel and
rollback happen only when the owner calls an RPC. Wire contract: ``docs/self-build-protocol.md``.

Modules: ``tag`` (the mention), ``settings`` (the ``selfbuild`` config section), ``store`` (runs,
channels, builds, events), ``router`` (app or gateway, bug or feature), ``intake`` (context and
the bead), ``pipeline`` (worktree, agent, checks, commit), ``publish`` (dev builds),
``devgateway`` (the side-by-side dev instance), ``release`` (promote and rollback), ``service``
(the facade every surface calls) and ``chat`` (the gateway side: interception and notices).
"""
