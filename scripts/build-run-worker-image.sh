#!/usr/bin/env bash
# Build the epic-run worker image from docker/run-worker.Dockerfile (hermes-agent-dkt.40).
#
#   scripts/build-run-worker-image.sh [tag]     # default tag: hermes-run-worker:local
#
# The daemon is whatever DOCKER_HOST / DOCKER_CONTEXT select (`hermes kanban run-worker setup`
# sets them from kanban.run_worker); DOCKER names the docker CLI (default: docker on PATH).
# The image needs no build context, so the Dockerfile is sent on stdin.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tag="${1:-hermes-run-worker:local}"
exec "${DOCKER:-docker}" build --label hermes-epic-runner=1 -t "$tag" - < "$here/docker/run-worker.Dockerfile"
