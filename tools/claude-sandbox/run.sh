#!/usr/bin/env bash
# One-shot Claude Code sandbox: throwaway repo copy + Docker-in-Docker.
# README.md in this directory explains the model and its honest limits.
#
#   bash tools/claude-sandbox/run.sh             # Claude Code, bypassPermissions
#   bash tools/claude-sandbox/run.sh --shell     # plain bash in the sandbox
#   bash tools/claude-sandbox/run.sh <cmd...>    # one command, e.g. bash -c 'cd backend_java && ./gradlew integrationTest'
#   bash tools/claude-sandbox/run.sh --list      # runs on disk, with commits/dirty files per run
#   bash tools/claude-sandbox/run.sh --clean [run-id...]   # delete runs (all if none named)
#   bash tools/claude-sandbox/run.sh --reset     # remove the sandbox containers and volumes
set -euo pipefail

SANDBOX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(git -C "$SANDBOX_DIR" rev-parse --show-toplevel)"
# Under $HOME rather than $TMPDIR: macOS purges $TMPDIR, which would silently
# delete unreviewed sandbox work, and /Users is shared with Docker Desktop.
SANDBOX_HOME="${CLAUDE_SANDBOX_HOME:-$HOME/.cache/cadence-claude-sandbox}"

die() { echo "run.sh: $*" >&2; exit 1; }

compose() {
  docker compose \
    -f "$SANDBOX_DIR/docker-compose.yml" \
    --project-directory "$SANDBOX_DIR" \
    "$@"
}

list_runs() {
  shopt -s nullglob
  local runs=("$SANDBOX_HOME"/run-*)
  if [[ ${#runs[@]} -eq 0 ]]; then
    echo "No sandbox runs in $SANDBOX_HOME"
    return
  fi
  local d base ahead dirty
  for d in "${runs[@]}"; do
    base="$(cat "$d/base" 2>/dev/null || true)"
    ahead="?"
    dirty="?"
    if [[ -d "$d/repo/.git" && -n "$base" ]]; then
      ahead="$(git -C "$d/repo" rev-list --count "$base..HEAD" 2>/dev/null || echo "?")"
      dirty="$(git -C "$d/repo" status --porcelain 2>/dev/null | wc -l | tr -d ' ')"
    fi
    printf '%s  commits:%s  uncommitted:%s\n' "$(basename "$d")" "$ahead" "$dirty"
  done
}

case "${1:-}" in
  -h|--help)
    sed -n '2,10p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0
    ;;
  --list)
    list_runs
    exit 0
    ;;
  --clean)
    shift
    if [[ $# -eq 0 ]]; then
      list_runs
      read -r -p "Delete ALL of the runs above, including any unfetched work? [y/N] " ok
      [[ "$ok" == [yY] ]] || exit 1
      rm -rf "$SANDBOX_HOME"/run-*
    else
      for id in "$@"; do
        [[ "$id" == run-* && "$id" != */* ]] || die "not a run id: $id"
        [[ -d "$SANDBOX_HOME/$id" ]] || die "no such run: $id"
        rm -rf "${SANDBOX_HOME:?}/$id"
      done
    fi
    exit 0
    ;;
  --reset)
    # The compose file requires SANDBOX_WORKDIR even for `down`; nothing is
    # mounted by `down`, so any value will do.
    SANDBOX_WORKDIR=/dev/null compose down -v --remove-orphans
    exit 0
    ;;
  --shell)
    shift
    [[ $# -eq 0 ]] || die "--shell takes no arguments; to run a command use: run.sh <cmd...>"
    MODE=shell
    ;;
  --*)
    die "unknown option: $1 (see --help)"
    ;;
  *)
    if [[ $# -gt 0 ]]; then MODE=command; else MODE=claude; fi
    ;;
esac

command -v openssl >/dev/null || die "openssl is required to generate the copy's JWT keys"

mkdir -p "$SANDBOX_HOME"
RUN_DIR="$(mktemp -d "$SANDBOX_HOME/run-$(date +%Y%m%d-%H%M%S)-XXXX")"
RUN_ID="$(basename "$RUN_DIR")"
COPY="$RUN_DIR/repo"
BRANCH="sandbox/$RUN_ID"
BASE_SHA="$(git -C "$REPO_ROOT" rev-parse HEAD)"
echo "$BASE_SHA" > "$RUN_DIR/base"

# 1. A fresh clone at the current commit, on its own branch. A clone (not a
#    copy of .git) works from linked worktrees, leaves behind the real repo's
#    remotes, hooks and config, and gives you a branch to fetch back.
#    --no-hardlinks so nothing in the copy shares an inode with the real repo.
echo "Cloning $REPO_ROOT -> $COPY"
git clone --quiet --no-hardlinks --no-checkout "$REPO_ROOT" "$COPY"
git -C "$COPY" remote remove origin
git -C "$COPY" checkout --quiet -b "$BRANCH" "$BASE_SHA"
# Commits made in the sandbox carry your usual identity (no global config is
# mounted, so without this `git commit` fails inside the container).
for key in user.name user.email; do
  if value="$(git -C "$REPO_ROOT" config "$key")"; then
    git -C "$COPY" config "$key" "$value"
  fi
done

# 2. Overlay uncommitted work: modified/deleted tracked files, plus untracked
#    files git does not ignore. Ignored files (.env, keys/, build output,
#    .claude/settings.local.json, ...) are never copied. Untracked files that
#    look like secrets are skipped even when not gitignored. Staged-vs-unstaged
#    is not preserved: everything arrives as unstaged changes.
is_secret() {
  case "$1" in
    .env.example|*/.env.example) return 1 ;;
    .env|*/.env|.env.*|*/.env.*) return 0 ;;
    *.pem|*.key|*.p12|*.pfx|*.jks|*.keystore) return 0 ;;
    *.tfstate|*.tfstate.*|*.tfvars|*.tfvars.json|*.tfplan) return 0 ;;
    settings.local.json|*/settings.local.json) return 0 ;;
    keys/*|*/keys/*|.pgdumps/*|*/.pgdumps/*) return 0 ;;
  esac
  return 1
}

LIST="$RUN_DIR/overlay.list"
: > "$LIST"
copied=0
deleted=0
skipped=()
while IFS= read -r -d '' path; do
  if [[ -e "$REPO_ROOT/$path" || -L "$REPO_ROOT/$path" ]]; then
    printf '%s\0' "$path" >> "$LIST"
    copied=$((copied + 1))
  else
    rm -f "$COPY/$path"
    deleted=$((deleted + 1))
  fi
done < <(git -C "$REPO_ROOT" ls-files -z --modified)
while IFS= read -r -d '' path; do
  if is_secret "$path"; then
    skipped+=("$path")
  else
    printf '%s\0' "$path" >> "$LIST"
    copied=$((copied + 1))
  fi
done < <(git -C "$REPO_ROOT" ls-files -z --others --exclude-standard)
if [[ -s "$LIST" ]]; then
  COPYFILE_DISABLE=1 tar -C "$REPO_ROOT" --null -T "$LIST" -cf - | tar -C "$COPY" -xf -
fi
rm -f "$LIST"
echo "Uncommitted work: $copied file(s) copied, $deleted deletion(s) mirrored"
for path in ${skipped[@]+"${skipped[@]}"}; do
  echo "  skipped (looks like a secret): $path"
done

# 3. Things the test suites need that are gitignored, so never copied:
#    throwaway JWT keypairs (without them every integration test fails at
#    context load) and .env files from the committed dev-only templates.
#    Generated the same way as .github/workflows/java-tests.yml.
if [[ -d "$COPY/backend_java" ]]; then
  k="$COPY/backend_java/keys"
  mkdir -p "$k"
  openssl genrsa -out "$k/jwt_private_pkcs1.pem" 2048 2>/dev/null
  openssl pkcs8 -topk8 -nocrypt -in "$k/jwt_private_pkcs1.pem" -out "$k/jwt_private.pem"
  openssl rsa -in "$k/jwt_private_pkcs1.pem" -pubout -out "$k/jwt_public.pem" 2>/dev/null
  rm -f "$k/jwt_private_pkcs1.pem"
fi
if [[ -d "$COPY/backend" ]]; then
  k="$COPY/backend/keys"
  mkdir -p "$k"
  openssl genrsa -out "$k/jwt_private.pem" 2048 2>/dev/null
  openssl rsa -in "$k/jwt_private.pem" -pubout -out "$k/jwt_public.pem" 2>/dev/null
fi
while IFS= read -r -d '' example; do
  [[ "$example" == tools/claude-sandbox/* ]] && continue
  target="$COPY/${example%.example}"
  [[ -e "$target" ]] || cp "$COPY/$example" "$target"
done < <(git -C "$COPY" ls-files -z -- '.env.example' '*/.env.example')

export SANDBOX_WORKDIR="$COPY"

echo "Building the claude image and starting the DinD daemon (the first run"
echo "pulls images and installs packages, so it needs the network and a few minutes)..."
compose build claude
compose up -d --wait dind

cat <<EOF

Run id:   $RUN_ID
Copy:     $COPY
Branch:   $BRANCH (from ${BASE_SHA:0:12})

Afterwards, from the real checkout:
  # what changed
  git -C '$COPY' status
  # bring the sandbox's commits back as a branch
  git fetch '$COPY' '$BRANCH:$BRANCH'
  # delete the copy once you're done with it
  bash tools/claude-sandbox/run.sh --clean $RUN_ID

EOF

# Not `exec`: compose is a shell function. The script's exit status is the
# container's, since this is the last command.
if [[ "$MODE" == shell ]]; then
  compose run --rm claude bash
elif [[ "$MODE" == command ]]; then
  compose run --rm claude "$@"
else
  compose run --rm claude claude --permission-mode bypassPermissions \
    --append-system-prompt "You are running in a disposable sandbox copy of the repo on branch $BRANCH. Commit your finished work to this branch (git add + git commit) before you stop: the user fetches the branch to review it, and uncommitted changes are not brought back."
fi
