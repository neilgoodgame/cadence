#!/usr/bin/env bash
# One-shot Claude Code sandbox: throwaway repo copy + Docker-in-Docker.
# README.md in this directory explains the model and its honest limits.
#
#   bash tools/claude-sandbox/run.sh             # Claude Code, bypassPermissions
#   bash tools/claude-sandbox/run.sh --shell     # plain bash in the sandbox
#   bash tools/claude-sandbox/run.sh <cmd...>    # one command, e.g. bash -c 'cd backend_java && ./gradlew integrationTest'
#   bash tools/claude-sandbox/run.sh --write [--shell | <cmd...>]
#                                                # as above, plus an origin remote and gh/git auth as
#                                                # neil-goodgame-claude (token from $GITLAB_CLAUDE_PAT)
#   bash tools/claude-sandbox/run.sh --list      # runs on disk, with commits/dirty files per run
#   bash tools/claude-sandbox/run.sh --clean [run-id...]   # delete runs (all if none named)
#   bash tools/claude-sandbox/run.sh --reset     # remove the sandbox containers and volumes
set -euo pipefail

SANDBOX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(git -C "$SANDBOX_DIR" rev-parse --show-toplevel)"
# Under $HOME rather than $TMPDIR: macOS purges $TMPDIR, which would silently
# delete unreviewed sandbox work, and /Users is shared with Docker Desktop.
SANDBOX_HOME="${CLAUDE_SANDBOX_HOME:-$HOME/.cache/cadence-claude-sandbox}"

# The sandbox's GitHub identity: every commit made in it is authored as this
# account, and in --write mode git and gh authenticate as it. The token must
# belong to SANDBOX_GH_USER; run.sh checks that before starting.
SANDBOX_GH_USER="${SANDBOX_GH_USER:-neil-goodgame-claude}"
SANDBOX_GIT_EMAIL="${SANDBOX_GIT_EMAIL:-neil.goodgame+claude@gmail.com}"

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

WRITE=0
if [[ "${1:-}" == "--write" ]]; then
  WRITE=1
  shift
  case "${1:-}" in
    -h|--help|--list|--clean|--reset) die "--write does not combine with $1" ;;
  esac
fi

case "${1:-}" in
  -h|--help)
    sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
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
    SANDBOX_WORKDIR=/dev/null SANDBOX_ENV_FILE=/dev/null SANDBOX_SETTINGS=/dev/null \
      compose down -v --remove-orphans
    exit 0
    ;;
  --shell)
    shift
    if [[ "${1:-}" == "--write" ]]; then
      WRITE=1
      shift
    fi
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

# --- Model endpoint: the same configuration as the claude-local shell function
# (~/.claude-mtplx.zsh), with the same MTPLX_* overrides. The one difference is
# the address: inside the container 127.0.0.1 is the container itself, so the
# endpoint is reached as host.docker.internal instead.
MTPLX_HOST="${MTPLX_HOST:-127.0.0.1}"
MTPLX_PORT="${MTPLX_PORT:-8000}"
MTPLX_SETTINGS="${MTPLX_SETTINGS:-$HOME/.mtplx/clients/claude-code/settings.json}"
HOST_BASE="http://$MTPLX_HOST:$MTPLX_PORT"
[[ -f "$MTPLX_SETTINGS" ]] || die "no MTPLX client settings at $MTPLX_SETTINGS"
curl -sf -m 2 "$HOST_BASE/v1/models" >/dev/null 2>&1 \
  || die "MTPLX is not answering on $HOST_BASE - start it first (running claude-local once does that)"
MODEL="${MTPLX_MODEL:-$(curl -s -m 5 "$HOST_BASE/v1/models" \
  | python3 -c 'import sys,json; print(json.load(sys.stdin)["data"][0]["id"])' 2>/dev/null)}"
[[ -n "$MODEL" ]] || die "could not determine the model id from $HOST_BASE/v1/models"
# Same Claude Code version as on the host, so behaviour matches claude-local.
CLAUDE_VERSION="$(claude --version 2>/dev/null | awk '{print $1}')"
CLAUDE_VERSION="${CLAUDE_VERSION:-latest}"

# --- --write: GitHub access as SANDBOX_GH_USER. The token comes from the
# host environment (GITLAB_CLAUDE_PAT by default, despite the name a GitHub
# token; SANDBOX_GH_TOKEN overrides it). It is checked here, on the host,
# before anything starts: it must authenticate as SANDBOX_GH_USER and have
# push access to the repo, so a token for the wrong account fails loudly
# instead of pushing under your own name.
GH_WRITE_TOKEN=""
ORIGIN_URL=""
if [[ "$WRITE" == 1 ]]; then
  GH_WRITE_TOKEN="${SANDBOX_GH_TOKEN:-${GITLAB_CLAUDE_PAT:-}}"
  [[ -n "$GH_WRITE_TOKEN" ]] \
    || die "--write needs a GitHub token for $SANDBOX_GH_USER in GITLAB_CLAUDE_PAT (or SANDBOX_GH_TOKEN)"
  command -v gh >/dev/null || die "--write needs the gh CLI on the host to check the token"
  token_user="$(GH_TOKEN="$GH_WRITE_TOKEN" gh api user --jq .login 2>/dev/null)" \
    || die "the --write token was rejected by GitHub (expired or revoked?)"
  [[ "$token_user" == "$SANDBOX_GH_USER" ]] \
    || die "the --write token belongs to '$token_user', not $SANDBOX_GH_USER"
  SLUG="$(git -C "$REPO_ROOT" remote get-url origin \
    | sed -E 's#^(ssh://)?git@github\.com[:/]##; s#^https://github\.com/##; s#\.git$##')"
  [[ "$SLUG" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] \
    || die "cannot work out the GitHub repo from the origin remote ($(git -C "$REPO_ROOT" remote get-url origin | sed -E 's#//[^@/]*@#//#'))"
  ORIGIN_URL="https://github.com/$SLUG.git"
  # Push rights of the TOKEN, not just the account: GitHub only offers
  # git-receive-pack to credentials that may push, so a read-only fine-grained
  # token or a classic one without repo scope gets 401/403 here. curl reads
  # the credentials from stdin (printf is a builtin), so the token never
  # appears in `ps`.
  push_status="$(printf 'user = "x-access-token:%s"\n' "$GH_WRITE_TOKEN" \
    | curl -s -K - -o /dev/null -w '%{http_code}' -m 15 \
        "$ORIGIN_URL/info/refs?service=git-receive-pack" || true)"
  [[ "$push_status" == 200 ]] \
    || die "the --write token cannot push to $SLUG (HTTP $push_status): it needs Contents read-write (fine-grained) or the repo scope (classic)"
fi

mkdir -p "$SANDBOX_HOME"
RUN_DIR="$(mktemp -d "$SANDBOX_HOME/run-$(date +%Y%m%d-%H%M%S)-XXXX")"
RUN_ID="$(basename "$RUN_DIR")"
COPY="$RUN_DIR/repo"
BRANCH="sandbox/$RUN_ID"
BASE_SHA="$(git -C "$REPO_ROOT" rev-parse HEAD)"
echo "$BASE_SHA" > "$RUN_DIR/base"

# The env file and settings copy hold the MTPLX auth token: owner-only, and
# deleted when this script exits. Neither is inside the repo copy.
ENV_FILE="$RUN_DIR/claude.env"
SETTINGS_FILE="$RUN_DIR/mtplx-settings.json"
COPY_WIRED=0
cleanup() {
  rm -f "$ENV_FILE" "$SETTINGS_FILE"
  # --write wired the copy to GitHub through `gh auth git-credential`. On the
  # Mac that helper would use YOUR gh login (or keychain), so a later push from
  # the copy would go out as you, not as $SANDBOX_GH_USER: unwire it once the
  # run ends. Every remote and every credential.* setting goes, not just the
  # ones run.sh added, since the agent may have added its own. A copy starts
  # with no remotes, so nothing it needs is lost.
  if [[ "$COPY_WIRED" == 1 ]]; then
    local name
    while IFS= read -r name; do
      git -C "$COPY" remote remove "$name" 2>/dev/null || true
    done < <(git -C "$COPY" remote 2>/dev/null)
    while IFS= read -r name; do
      git -C "$COPY" config --local --unset-all "$name" 2>/dev/null || true
    done < <(git -C "$COPY" config --local --name-only --get-regexp '^credential\.' 2>/dev/null | sort -u)
  fi
}
trap cleanup EXIT
(
  umask 077
  python3 - "$MTPLX_SETTINGS" "$ENV_FILE" "$SETTINGS_FILE" "$MODEL" \
    "http://host.docker.internal:$MTPLX_PORT" <<'PY'
import json, os, sys
settings_in, env_out, settings_out, model, base = sys.argv[1:6]
settings = json.load(open(settings_in))
token = settings.get("env", {}).get("ANTHROPIC_AUTH_TOKEN")
if not token:
    sys.exit("run.sh: no ANTHROPIC_AUTH_TOKEN in " + settings_in)
# The process environment claude-local sets (it also unsets ANTHROPIC_API_KEY,
# CLAUDE_CODE_OAUTH_TOKEN and the Bedrock/Vertex switches, none of which the
# container has).
env = {
    "ANTHROPIC_AUTH_TOKEN": token,
    "ANTHROPIC_BASE_URL": base,
    "ANTHROPIC_MODEL": model,
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
    "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
    "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
    "CLAUDE_CODE_SUBAGENT_MODEL": model,
    "API_TIMEOUT_MS": "3000000",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "CLAUDE_CODE_MAX_CONTEXT_TOKENS": os.environ.get("MTPLX_CONTEXT", "131072"),
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS": os.environ.get("MTPLX_MAX_OUTPUT", "65536"),
    "ENABLE_TOOL_SEARCH": "true",
    "CLAUDE_CODE_EFFORT_LEVEL": os.environ.get("MTPLX_EFFORT", "medium"),
}
with open(env_out, "w") as f:
    for k, v in env.items():
        f.write(f"{k}={v}\n")
# The same --settings file claude-local passes, with only the base URL changed.
if "ANTHROPIC_BASE_URL" in settings.get("env", {}):
    settings["env"]["ANTHROPIC_BASE_URL"] = base
with open(settings_out, "w") as f:
    json.dump(settings, f, indent=2)
PY
)
export SANDBOX_ENV_FILE="$ENV_FILE" SANDBOX_SETTINGS="$SETTINGS_FILE"

# 1. A fresh clone at the current commit, on its own branch. A clone (not a
#    copy of .git) works from linked worktrees, leaves behind the real repo's
#    remotes, hooks and config, and gives you a branch to fetch back.
#    --no-hardlinks so nothing in the copy shares an inode with the real repo.
echo "Cloning $REPO_ROOT -> $COPY"
git clone --quiet --no-hardlinks --no-checkout "$REPO_ROOT" "$COPY"
git -C "$COPY" remote remove origin
git -C "$COPY" checkout --quiet -b "$BRANCH" "$BASE_SHA"
# Commits made in the sandbox are authored as the Claude account, whichever
# clone run.sh was launched from (no global config is mounted, so without this
# `git commit` fails inside the container).
git -C "$COPY" config user.name "$SANDBOX_GH_USER"
git -C "$COPY" config user.email "$SANDBOX_GIT_EMAIL"
# --write: an https origin (no token in the URL or .git/config) with git's
# credentials coming from gh, which authenticates with GH_TOKEN. The empty
# helper entry first clears any inherited helper, as `gh auth setup-git` does.
if [[ "$WRITE" == 1 ]]; then
  git -C "$COPY" remote add origin "$ORIGIN_URL"
  git -C "$COPY" config --add credential.https://github.com.helper ''
  git -C "$COPY" config --add credential.https://github.com.helper '!gh auth git-credential'
  COPY_WIRED=1
fi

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
compose build --build-arg "CLAUDE_CODE_VERSION=$CLAUDE_VERSION" claude
compose up -d --wait dind

if [[ "$WRITE" == 1 ]]; then
  GITHUB_LINE="WRITE MODE - git and gh act as $SANDBOX_GH_USER on $ORIGIN_URL (push + PRs)"
else
  GITHUB_LINE="no credentials, no remote (add --write to push and open PRs as $SANDBOX_GH_USER)"
fi

cat <<EOF

Model:    $MODEL via host.docker.internal:$MTPLX_PORT (Claude Code $CLAUDE_VERSION)
Run id:   $RUN_ID
Copy:     $COPY
Branch:   $BRANCH (from ${BASE_SHA:0:12})
Git:      commits authored as $SANDBOX_GH_USER <$SANDBOX_GIT_EMAIL>
GitHub:   $GITHUB_LINE

Afterwards, from the real checkout:
  # what changed
  git -C '$COPY' status
  # bring the sandbox's commits back as a branch
  git fetch '$COPY' '$BRANCH:$BRANCH'
  # delete the copy once you're done with it
  bash tools/claude-sandbox/run.sh --clean $RUN_ID

EOF

WRITE_PROMPT=""
if [[ "$WRITE" == 1 ]]; then
  WRITE_PROMPT=" GitHub: origin is $ORIGIN_URL and git and gh are authenticated as $SANDBOX_GH_USER, so you can push branches and open pull requests when the user asks you to. Never push to main (it is protected and needs a reviewed pull request) and never force-push a branch you did not create."
fi

# --write: GH_TOKEN goes to the container with `-e GH_TOKEN`, which copies
# the value from compose's own environment (set only for that one call), so it
# is never written to a file that a killed run could leave behind.
RUN_ARGS=(--rm)
if [[ "$WRITE" == 1 ]]; then
  RUN_ARGS+=(-e GH_TOKEN)
fi
run_claude() {
  GH_TOKEN="$GH_WRITE_TOKEN" compose run "${RUN_ARGS[@]}" claude "$@"
}

# Not `exec`: compose is a shell function, and the EXIT trap has to run. The
# script's exit status is the container's, since this is the last command.
if [[ "$MODE" == shell ]]; then
  run_claude bash
elif [[ "$MODE" == command ]]; then
  run_claude "$@"
else
  # claude-local's flags (its --settings file and system-prompt addition),
  # plus bypass mode and a note about committing work in the sandbox.
  run_claude claude --settings /sandbox/mtplx-settings.json \
    --permission-mode bypassPermissions \
    --append-system-prompt "Your replies are shown in a terminal that draws Markdown but not LaTeX: write math as plain text with Unicode symbols (x², √2, ∑, ≤, →, ∂f/∂x), never with \$...\$, \\(...\\) or other LaTeX commands. When the user asks you not to search or not to use a tool, keep to that for the rest of the topic unless they say otherwise. You are running in a disposable sandbox copy of the repo on branch $BRANCH. Commit your finished work to this branch (git add + git commit) before you stop: the user fetches the branch to review it, and uncommitted changes are not brought back.$WRITE_PROMPT"
fi
