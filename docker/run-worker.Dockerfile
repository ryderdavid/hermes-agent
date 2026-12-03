# Epic-run worker image (hermes-agent-dkt.40): the sealed container a run card's worker uses for
# its terminal and file tools. Python plus git, so `git status` / `git diff` work against the
# read-only Git metadata. No Hermes code and no credentials live in here.
#
#   scripts/build-run-worker-image.sh [tag]        # default tag hermes-run-worker:local
#   hermes kanban run-worker setup                 # builds it on the daemon kanban.run_worker names
#
# Every image and container the runner creates carries hermes-epic-runner=1, so cleanup can remove
# exactly those.
FROM python:3.13-slim-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
LABEL hermes-epic-runner=1
