# Claude Code sandbox: bypassPermissions inside Docker, DinD for tests

Runs Claude Code with `--permission-mode bypassPermissions` against a
throwaway copy of this repo, with its own Docker daemon (DinD), instead of
on the Mac with your real checkout. Nothing from the real checkout, `~/.claude`,
or any secrets is mounted into the containers.

Motivation: with a local model backend the harness's automatic safety check
doesn't run, so bypass mode is the only way to get tool calls through - and
bypass on the real checkout means an unrefused `git reset --hard`/`rm` can eat
uncommitted work. This container is the compensating barrier.

## Use

    cd tools/claude-sandbox
    cp .env.example .env    # point ANTHROPIC_BASE_URL/TOKEN at your model endpoint
    bash run.sh             # Claude Code in bypass mode, in a fresh repo copy
    bash run.sh --shell     # poke around / build images instead
    bash run.sh ./gradlew integrationTest   # one command, then exit

First run builds the image and pulls the dind image - give it several minutes.
Stacks persist between runs (warm caches); reset with
`docker compose -f tools/claude-sandbox/docker-compose.yml down -v` plus
`rm -rf "$TMPDIR/cadence-claude-sandbox"`.

Before `docker compose up` of backend_java inside the sandbox, create a
`backend_java/.env` in the copy - real `.env` files are deliberately excluded
from the copy, and `compose.yml` requires one via `env_file: .env`.

## What this does and does not isolate

- Does: your real working tree (Claude sees only the copy), `~/.claude` and
  global settings, `.env`/`keys/` secrets (never copied), the host filesystem
  and host processes (no socket, no mounts).
- Does NOT: network exfiltration (full egress by design - deps, image pulls,
  model endpoint), the Docker VM (privileged dind plus a read-write bind of
  `$TMPDIR` means a container escape could wreck other containers and the
  copies), or anything reachable from the open network with leaked credentials.
- The model endpoint you wire in sees repo contents by design - same trust
  assumption as running Claude Code on the host.

## Unverified

Written on a session with no shell access. Smoke-test before trusting:
`bash run.sh --shell`, then inside: `docker info` (Client shows
DOCKER_HOST=tcp://dind:2375, Server = the DinD daemon), `docker run --rm
hello-world`, `claude --version`. Then a full run on a scratch branch.
