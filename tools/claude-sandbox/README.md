# Claude Code sandbox: bypassPermissions inside Docker, DinD for tests

Runs Claude Code with `--permission-mode bypassPermissions` against a
throwaway workspace, with its own Docker daemon (DinD), instead of on the Mac
with your real checkout. v2 shape (after the first real run - PR #637 review,
notes in #642): the workspace is a **VM-local volume seeded in one loud step**,
not a live bind of the macOS filesystem, because Docker Desktop file shares
can drop mid-session and a dropped bind reads as an empty repo with no error.

## Use

    cd tools/claude-sandbox
    cp .env.example .env     # model endpoint + token (see file)
    bash run.sh              # Claude Code, bypass mode, read-only git
    bash run.sh --pr 637     # + fetch PR #637 head as refs/sandbox/pr (host fetch,
                             #   container stays remote-less: review starts with
                             #   `git diff main...refs/sandbox/pr`)
    bash run.sh --write      # + push/PR rights (read WRITE MODE below first)
    bash run.sh --shell      # poke around / build images
    bash run.sh ./gradlew integrationTest   # one command, then exit
    bash run.sh --diff       # diff the newest leftover cw-* volume vs the checkout

First run builds the image and pulls the dind image - several minutes. The
stack persists between runs (warm caches); reset everything with
`docker compose -f tools/claude-sandbox/docker-compose.yml down -v`,
`docker volume ls` + rm the leftover `cw-*` volumes, and
`rm -rf "$TMPDIR/cadence-claude-sandbox"`.

Before `docker compose up` of backend_java inside the sandbox, create a
`backend_java/.env` in the workspace - real `.env` files are excluded from the
copy and `compose.yml` requires one via `env_file: .env`.

## GitHub in the sandbox

`gh` and `curl` are in the image, and cadence is public - reviewing needs no
token at all.

**WRITE MODE (`--write`)** is opt-in and lets the session create branches,
push, and open PRs: it requires `GH_TOKEN` in `.env`, re-adds an https
`origin` inside the workspace, and wires git credentials through
`gh auth setup-git` (token from `GH_TOKEN`, never in URLs or `.git/config`).
Know what you are opting into: for the run's duration a bypass-mode agent
holds write access to your repo. Mitigations that matter, in order:

- **Scope the token**: fine-grained PAT, "Only select repositories: cadence",
  Contents read-write + Pull requests read-write only, short expiry. It then
  cannot touch any other repo - everything it can do, it can do to *this one*.
- **Protect `main`**: APPLIED 2026-12-05 via branch protection (admin-enforced,
  no force-push/deletion, PR required with 1 approving review + re-approval
  after new pushes, 7 required CI checks). This closes the self-open/self-merge
  path a bypass agent would otherwise have; a sandbox PR therefore stops at
  "opened" until you deliberately relax or get a second reviewer. Verify with:
  `gh api repos/neilgoodgame/cadence/branches/main/protection --jq { .required_pull_request_reviews.required_approving_review_count }`
- **Revoke afterwards**: fine-grained tokens show last-used; delete after big
  runs instead of letting a month expire.
- Remember the token rides as a container env var (visible in host
  `docker inspect`) and the container has full egress - scoping shrinks what
  a leaked token buys, not the chance of leaking.

## What this does and does not isolate

- Does: your real working tree (Claude sees a copy), `~/.claude` and global
  settings, `.env`/`keys/` secrets (never copied), host filesystem and host
  processes (no docker socket, no binds at run time).
- Does NOT: network exfiltration (full egress by design - deps, image pulls,
  model endpoint), the Docker VM (privileged dind + a writeable workspace
  volume: an escape wrecks containers and that volume). Read-only runs also
  do not include repo write access; `--write` deliberately adds exactly that.
- The model endpoint you wire in sees repo contents by design - same trust
  assumption as running Claude Code on the host.

## Status

Verified end to end on 2026-12-05 (first real runs): volume seeding, DinD
(`docker info` server = the dind container, not the host daemon), Testcontainers
Java integration tests (`integrationTest --tests '*StreamFlag*'` -> BUILD
SUCCESSFUL), and the `--write` path (branch push + delete using a cadence-only
fine-grained token, git credentials via gh + GH_TOKEN). Seeding now auto-creates
throwaway JWT keypairs in both backends' `keys/` so sandboxed test runs work
without manual setup - real keys are never copied into the sandbox.

Still untested: Django `uv run pytest -m integration` in-sandbox (it needs the
`db` container up first via compose inside the sandbox - no Testcontainers
there), and Claude itself against a sandboxed model endpoint.
