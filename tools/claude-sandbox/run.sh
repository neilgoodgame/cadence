#!/usr/bin/env bash
# One-shot Claude Code sandbox: throwaway repo copy + Docker-in-Docker.
# v2, after the first real run (PR #637 review, notes in #642): the workspace
# is a VM-local volume seeded in one loud step (a dropped macOS file-share
# bind reads as a silently empty repo - seeding fails loudly instead).
#
#   bash tools/claude-sandbox/run.sh                       # Claude Code, read-only git
#   bash tools/claude-sandbox/run.sh --write               # + origin remote + GH_TOKEN
#                                                          #   (push branches / create PRs; see README)
#   bash tools/claude-sandbox/run.sh --pr 637              # fetch PR #637 head as refs/sandbox/pr
#   bash tools/claude-sandbox/run.sh --pr 637 --write      # (flags combine, in this order)
#   bash tools/claude-sandbox/run.sh --shell               # plain bash in the sandbox
#   bash tools/claude-sandbox/run.sh --diff [volume]       # diff a leftover cw-* volume vs checkout
#   bash tools/claude-sandbox/run.sh <cmd...>              # one-off, e.g. ./gradlew integrationTest
set -euo pipefail

SANDBOX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SANDBOX_DIR/../.." && pwd)"

# GH_TOKEN etc. from tools/claude-sandbox/.env (gitignored) become shell vars
# here AND stay exported for compose interpolation.
if [[ -f "$SANDBOX_DIR/.env" ]]; then set -a; . "$SANDBOX_DIR/.env"; set +a; fi

PR_REF=""
MODE=claude
WRITE=0
if [[ "${1:-}" == "--pr" ]]; then PR_REF="${2:?--pr needs a PR number}"; shift 2; fi
if [[ "${1:-}" == "--write" ]]; then WRITE=1; shift; fi
if [[ "${1:-}" == "--shell" ]]; then MODE=shell; shift; fi
if [[ "${1:-}" == "--diff" ]]; then MODE=diff; shift; fi

# --- diff mode: inspect the newest (or given) run's volume, no Claude run ---
if [[ "$MODE" == diff ]]; then
  VOL="${1:-$(docker volume ls --format '{{.Name}}' | grep -E '^cw-' | tail -n 1 || true)}"
  [[ -n "$VOL" ]] || { echo "no cw-* volume found"; exit 1; }
  echo "Diffing volume $VOL against the live checkout (filtered; expect CLAUDE.md to differ:"
  echo "run.sh stamps sandbox notes into the copy)."
  docker run --rm -v "$REPO_ROOT:/c:ro" -v "$VOL:/w:ro" alpine:3 sh -c \
    "diff -rq /c /w 2>/dev/null | grep -Ev '/\.git|node_modules|/build/|/\.venv|__pycache__|/dist|/out' | head -80"
  exit 0
fi

# --write gives the bypass-mode session commit rights to the repo: needs a
# cadence-only, short-expiry GH_TOKEN (Contents read-write + Pull requests
# read-write), and see README before your first use.
ORIGIN_URL=""
if [[ "$WRITE" == 1 ]]; then
  [[ -n "${GH_TOKEN:-}" ]] || { echo "--write needs GH_TOKEN in tools/claude-sandbox/.env (cadence-only, read-write, short expiry)."; exit 1; }
  SLUG="$(git -C "$REPO_ROOT" remote get-url origin | sed -E 's#^git@github\.com:##; s#^https://github\.com/##; s#\.git$##')"
  ORIGIN_URL="https://github.com/${SLUG}.git"
  echo "WRITE MODE: the session can push branches and open PRs to $ORIGIN_URL"
  echo "with the token from .env until you revoke it."
fi

RUN_DIR="${TMPDIR:-/tmp}/cadence-claude-sandbox/run-$(date +%Y%m%d-%H%M%S)-$$"
COPY="$RUN_DIR/repo"
mkdir -p "$COPY"

# Full working tree (incl. .git), minus build cruft and anything secret-shaped.
echo "Copying repo -> $COPY (uncommitted work included; caches/secrets excluded)"
rsync -a \
  --exclude .DS_Store --exclude node_modules --exclude .venv --exclude venv \
  --exclude __pycache__ --exclude '*.egg-info' --exclude .pytest_cache \
  --exclude .coverage --exclude htmlcov --exclude staticfiles --exclude media \
  --exclude db.sqlite3 --exclude .gradle --exclude 'build/' --exclude out \
  --exclude dist --exclude .idea --exclude '*.iml' \
  --exclude .env --exclude '.env.*' --exclude keys \
  "$REPO_ROOT/" "$COPY/"

# Tell the sandboxed model what tools it has (gap #4 in #642: it treated
# missing whole-file context as a hard limit). This file is the copy's.
cat >> "$COPY/CLAUDE.md" <<'EOF'

## Sandbox notes (added by tools/claude-sandbox/run.sh; disposable copy)
- This checkout is a throwaway copy in a VM-local volume; edits cannot escape it.
- Whole-file context is available even when a diff looks out of context:
  `git show <sha>:<path>` works, and the repo is fetchable publicly via
  `curl https://api.github.com/repos/neilgoodgame/cadence/...`. Missing
  surrounding context is NOT a hard limit - go read the whole file first.
- If a PR was fetched, its head is at `refs/sandbox/pr`.
- `/workspace/.sandbox_seeded` is written at launch. If it or your workspace
  files suddenly read as missing/empty mid-session, STOP and report it as a
  sandbox failure - do not continue reviewing against a phantom tree.
EOF

# Gap #2 in #642: PR refs are fetched on the HOST (ssh works there), then the
# remote is stripped from the copy - in read-only mode the container is fully
# remote-less; --write re-adds an https origin at launch instead.
if [[ -n "$PR_REF" ]]; then
  echo "Fetching PR #${PR_REF} head (host credentials)..."
  git -C "$COPY" fetch --quiet origin "refs/pull/${PR_REF}/head:sandbox/pr"
fi
git -C "$COPY" remote remove origin 2>/dev/null || true

# Gap #1 in #642: workspace = VM-local volume, seeded in ONE loud step.
VOL="cw-$(date +%Y%m%d-%H%M%S)-$$"
echo "Seeding workspace volume $VOL..."
docker volume create "$VOL" >/dev/null
export SANDBOX_VOL="$VOL"
if ! docker run --rm \
  -v "$COPY:/src:ro" -v "$VOL:/work" alpine:3 sh -c '
    set -e
    cp -a /src/. /work/
    test -f /work/CLAUDE.md
    test -f /work/openapi.yaml
    test -d /work/.git
    # Throwaway JWT keypairs, generated fresh per run (real keys/ are excluded
    # from the copy and must never enter the sandbox). Both test suites fail
    # wholesale without these, with errors that look like code regressions.
    mkdir -p /work/backend_java/keys /work/backend/keys
    cd /work/backend_java/keys
    openssl genrsa -out jwt_pkcs1.pem 2048
    openssl pkcs8 -topk8 -nocrypt -in jwt_pkcs1.pem -out jwt_private.pem
    openssl rsa -pubout -in jwt_pkcs1.pem -out jwt_public.pem
    rm jwt_pkcs1.pem
    cd /work/backend/keys
    openssl genrsa -out jwt_private.pem 2048
    openssl rsa -pubout -in jwt_private.pem -out jwt_public.pem
    cd /work
    echo seeded > /work/.sandbox_seeded
    echo "workspace volume seeded: $(ls /work | wc -w) top-level entries; throwaway JWT keys generated"
  '; then
  echo "SEEDING FAILED. A half-working mount looks like an empty repo from inside -"
  echo "treat this as a broken sandbox and investigate, never as 'the repo is gone'."
  echo "Leftovers: docker volume rm $VOL; rm -rf '$RUN_DIR'"
  exit 1
fi

compose() {
  docker compose \
    -f "$SANDBOX_DIR/docker-compose.yml" \
    --project-directory "$SANDBOX_DIR" \
    "$@"
}

echo "Building image / starting DinD (first run pulls images; build needs network)..."
compose build claude
compose up -d --wait dind

echo
echo "Sandbox copy:     $COPY"
echo "Workspace volume: $VOL  (after the run: bash tools/claude-sandbox/run.sh --diff $VOL"
echo "                  then:  docker volume rm $VOL; rm -rf '$RUN_DIR')"
echo

if [[ "$MODE" == shell ]]; then
  if [[ "$WRITE" == 1 ]]; then
    compose run --rm claude sh -c \
      "git remote add origin $ORIGIN_URL && gh auth setup-git && bash"
  else
    compose run --rm claude bash
  fi
elif [[ $# -gt 0 ]]; then
  compose run --rm claude "$@"
elif [[ "$WRITE" == 1 ]]; then
  # gh auth setup-git points git's credential helper at gh, which auths with
  # GH_TOKEN from the environment - no token in URLs or .git/config.
  compose run --rm claude sh -c \
    "git remote add origin $ORIGIN_URL && gh auth setup-git && claude --permission-mode bypassPermissions"
else
  compose run --rm claude claude --permission-mode bypassPermissions
fi
