# Claude Code sandbox: bypassPermissions inside Docker, DinD for tests

Runs Claude Code with `--permission-mode bypassPermissions` against a
throwaway clone of this repo, with its own Docker daemon (DinD), instead of
on the Mac with your real checkout. Nothing from the real checkout, `~/.claude`,
or any secrets is mounted into the containers.

Motivation: with a local model backend the harness's automatic safety check
(auto mode) can't run. Default mode with an allowlist still works when you are
there to answer prompts, but for unattended runs bypass mode is the only
option, and bypass on the real checkout means an unrefused `git reset --hard`
or `rm -rf` can eat uncommitted work. This sandbox is the compensating barrier.

## Use

    cd tools/claude-sandbox
    cp .env.example .env    # point ANTHROPIC_BASE_URL/TOKEN at your model endpoint
    bash run.sh             # Claude Code in bypass mode, in a fresh repo clone
    bash run.sh --shell     # poke around / build images instead
    bash run.sh bash -c 'cd backend_java && ./gradlew integrationTest'   # one command, then exit

First run builds the image and pulls the dind image - give it several minutes.

Each run gets a fresh clone under `~/.cache/cadence-claude-sandbox/run-<id>/repo`
(override with `CLAUDE_SANDBOX_HOME`), on a branch `sandbox/run-<id>` started
from your current commit, with your uncommitted work laid on top as unstaged
changes. Ignored files (`.env`, `keys/`, build output,
`.claude/settings.local.json`, ...) are never copied, and untracked files that
look like secrets (`*.pem`, `*.tfstate`, `*.tfvars`, `settings.local.json`, ...)
are skipped and listed.

So that the tests work anyway, each run also:

- generates throwaway JWT keypairs in `backend_java/keys/` and `backend/keys/`
  (without them every integration test fails at startup), and
- creates `.env` files from the committed dev-only `.env.example` templates
  (repo root, `backend_java/`, `frontend/`), since both compose files need
  `env_file: .env`.

## Getting work back

In bypass mode Claude is told to commit to its `sandbox/run-<id>` branch before
it stops. From the real checkout:

    bash tools/claude-sandbox/run.sh --list      # runs, with commit and uncommitted-file counts
    git fetch ~/.cache/cadence-claude-sandbox/run-<id>/repo sandbox/run-<id>:sandbox/run-<id>
    git log -p main..sandbox/run-<id>            # review, then merge or cherry-pick

Only commits come back this way. For uncommitted changes, look at
`git -C <copy> diff`. If you had uncommitted work when the run started and
Claude commits everything, that work is in the branch too.

## Cleaning up

    bash run.sh --clean run-<id>   # delete one run (no argument: all runs, after a prompt)
    bash run.sh --reset            # remove the containers and volumes (image/dependency caches)

Runs are kept until you delete them, so check `--list` for unfetched work
before cleaning.

## What this does and does not isolate

This guards against **accidents**: a confused model running destructive
commands. It does not stop a model that is **deliberately** trying to get out.

- Does: keep the real working tree and its uncommitted work out of reach of
  ordinary commands (Claude sees only the clone), and keep `~/.claude`, your
  git/`gh` credentials and `.env`/`keys/` secrets out of the containers.
  Without credentials the sandbox cannot push or open PRs.
- Does NOT: stop a deliberate escape. The `claude` container has root on a
  privileged Docker daemon, so it can start privileged containers of its own,
  and from a privileged container it is possible to reach the Docker Desktop
  VM and through it the folders the VM shares from the Mac, `/Users` included.
  A careless model won't do this by accident. Rootless dind or sysbox would
  close the gap, at the cost of a more involved setup.
- Does NOT: block network exfiltration (full egress by design - dependencies,
  image pulls, model endpoint). An egress allowlist would be the next step if
  this matters.
- The model endpoint you wire in sees repo contents by design - same trust
  assumption as running Claude Code on the host.
