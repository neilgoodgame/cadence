#!/usr/bin/env bash
# One-shot Claude Code sandbox: throwaway repo copy + Docker-in-Docker.
# README.md in this directory explains the model and its honest limits.
#
#   bash tools/claude-sandbox/run.sh             # Claude Code, bypassPermissions
#   bash tools/claude-sandbox/run.sh --shell     # plain bash in the sandbox
#   bash tools/claude-sandbox/run.sh <cmd...>    # arbitrary command, e.g. ./gradlew integrationTest
set -euo pipefail

SANDBOX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SANDBOX_DIR/../.." && pwd)"

MODE=claude
if [[ "${1:-}" == "--shell" ]]; then
  MODE=shell
  shift
fi

RUN_DIR="${TMPDIR:-/tmp}/cadence-claude-sandbox/run-$(date +%Y%m%d-%H%M%S)"
COPY="$RUN_DIR/repo"
mkdir -p "$COPY"

# Full working tree (including .git, so git tooling works inside), minus build
# cruft and anything that smells like a secret. The copy is what Claude Code
# will be able to touch in bypass mode - the real checkout is never mounted.
echo "Copying repo -> $COPY (uncommitted work included; caches/secrets excluded)"
rsync -a \
  --exclude .DS_Store --exclude node_modules --exclude .venv --exclude venv \
  --exclude __pycache__ --exclude '*.egg-info' --exclude .pytest_cache \
  --exclude .coverage --exclude htmlcov --exclude staticfiles --exclude media \
  --exclude db.sqlite3 --exclude .gradle --exclude 'build/' --exclude out \
  --exclude dist --exclude .idea --exclude '*.iml' \
  --exclude .env --exclude '.env.*' --exclude keys \
  "$REPO_ROOT/" "$COPY/"

export SANDBOX_WORKDIR="$COPY"

compose() {
  docker compose \
    -f "$SANDBOX_DIR/docker-compose.yml" \
    --project-directory "$SANDBOX_DIR" \
    "$@"
}

echo "Starting DinD daemon (first run pulls the dind image; build of the claude
image happens on first run too and needs the network for apt/NodeSource/npm)..."
compose build claude
compose up -d --wait dind

echo
echo "Sandbox copy: $COPY"
echo "Review the diff later with:  git -C '$COPY' diff"
echo "Delete the copy with:        rm -rf '$RUN_DIR'"
echo

if [[ "$MODE" == shell ]]; then
  exec compose run --rm claude bash
elif [[ $# -gt 0 ]]; then
  exec compose run --rm claude "$@"
else
  exec compose run --rm claude claude --permission-mode bypassPermissions
fi
