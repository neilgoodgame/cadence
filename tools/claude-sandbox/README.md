# Claude Code sandbox: bypassPermissions inside Docker, DinD for tests

Runs Claude Code with `--permission-mode bypassPermissions` against a
throwaway clone of this repo, with its own Docker daemon (DinD), instead of
on the Mac with your real checkout. Nothing from the real checkout, `~/.claude`,
or any secrets is mounted into the containers. The one exception is opt-in:
`--write` passes a GitHub token for the `neil-goodgame-claude` account (see
"GitHub access" below).

Motivation: with a local model backend the harness's automatic safety check
(auto mode) can't run. Default mode with an allowlist still works when you are
there to answer prompts, but for unattended runs bypass mode is the only
option, and bypass on the real checkout means an unrefused `git reset --hard`
or `rm -rf` can eat uncommitted work. This sandbox is the compensating barrier.

## Use

    cd tools/claude-sandbox
    bash run.sh             # Claude Code in bypass mode, in a fresh repo clone
    bash run.sh --shell     # poke around / build images instead
    bash run.sh bash -c 'cd backend_java && ./gradlew integrationTest'   # one command, then exit
    bash run.sh --write     # as the first line, plus push / PRs as neil-goodgame-claude
    bash run.sh --shell --write             # a shell with the same GitHub access

First run builds the image and pulls the dind image - give it several minutes.

## Same setup as claude-local

Claude starts with the same configuration as the `claude-local` shell function
(`~/.claude-mtplx.zsh`), built fresh each run from the same sources:

- the MTPLX client settings file (`~/.mtplx/clients/claude-code/settings.json`),
  passed with `--settings` as `claude-local` does;
- the same environment: model id from MTPLX's `/v1/models`, all model aliases
  and the subagent model set to it, timeout, token limits, effort, tool search,
  and nonessential traffic off;
- the same `--append-system-prompt` text, plus a note to commit work to the
  sandbox branch;
- the same Claude Code version as on the host (`claude --version`).

The `MTPLX_HOST`, `MTPLX_PORT`, `MTPLX_MODEL`, `MTPLX_CONTEXT`,
`MTPLX_MAX_OUTPUT` and `MTPLX_EFFORT` overrides work as they do for
`claude-local`; `MTPLX_SETTINGS` points at a different settings file.

The differences: the endpoint is reached as `host.docker.internal` instead of
`127.0.0.1`, permission mode is bypass, and the host's `~/.claude` is not used
(Claude's own state lives in a sandbox-only volume). `run.sh` does not start
MTPLX: run `claude-local` once, or start it yourself, first. The settings copy
and env file that hold the MTPLX token are owner-only and deleted when `run.sh`
exits.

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

To push a fetched branch for a PR, push it from the
`~/PycharmProjects/claude/cadence` clone, which is set up to authenticate as
`neil-goodgame-claude`, not from your own checkout. `main` needs the last push
approved by someone other than the pusher, so a push made as you blocks your
own approval. That only counts pushes that change the diff, so an empty
commit from the bot afterwards does not clear it.

## Cleaning up

    bash run.sh --clean run-<id>   # delete one run (no argument: all runs, after a prompt)
    bash run.sh --reset            # remove the containers and volumes (image/dependency caches)

Runs are kept until you delete them, so check `--list` for unfetched work
before cleaning.

## GitHub identity and access

Commits made in the sandbox are always authored as `neil-goodgame-claude
<neil.goodgame+claude@gmail.com>`, whichever clone you launch `run.sh` from
(override with `SANDBOX_GH_USER` / `SANDBOX_GIT_EMAIL`). That keeps Claude's
work separate from yours and lets you approve its PRs (`main` needs one
approving review, and you can't approve your own).

Without `--write` the container has no remote and no credentials: fetch the
branch back as described above.

With `--write` (opt-in, per run):

- the token comes from `GITHUB_CLAUDE_PAT` in your shell environment (set by
  `~/.secrets`; `SANDBOX_GH_TOKEN` overrides it). Before anything
  starts, `run.sh` checks on the host that the token authenticates as
  `neil-goodgame-claude` and that the token itself can push to the repo (not
  just the account), and stops if not, so nothing can be pushed under your own
  account by mistake. It does not check pull request rights: a fine-grained
  token also needs Pull requests read-write for `gh pr create`;
- the clone gets an https `origin` for the GitHub repo, and git's credential
  helper for github.com is `gh auth git-credential`, so `git fetch`/`push` and
  every `gh` command (PRs, issues, comments, API) act as `neil-goodgame-claude`.
  The token is never written into a URL or `.git/config`;
- Claude is told it can push branches and open PRs when asked, and never to
  push to `main`;
- when the run ends, `run.sh` removes every remote and every `credential.*`
  setting from the copy, including any Claude added during the run. On the Mac that helper would use your own `gh` login, so a
  push from the copy would go out as you. Push from inside a `--write` run, or
  fetch the branch into the `PycharmProjects/claude/cadence` clone and push it
  from there.

Know what you are opting into: for the length of the run a bypass-mode agent
holds that token. What limits the damage:

- `main` is protected (admin-enforced: PR with one approving review, required
  CI, no force-push or deletion), so a sandbox PR stops at "opened" until you
  review it.
- `neil-goodgame-claude` is only a collaborator on this repo, so its token
  cannot reach your other repos. It can still push any non-protected branch
  here, and a classic token can do whatever its scopes allow on the bot
  account itself. A fine-grained token limited to this repo (Contents and Pull
  requests read-write, short expiry) shrinks that to just this repo.
- The token is passed with `compose run -e GH_TOKEN`, never written to a file,
  so a killed run leaves nothing behind. But it is in the container's
  environment: it shows in host `docker inspect` output while the container
  exists, and every process in the container can read it, including npm,
  Gradle and pip install scripts, with full egress. A compromised dependency
  could send it off. Revoke and replace the token if a run looks wrong.

## What this does and does not isolate

This guards against **accidents**: a confused model running destructive
commands. It does not stop a model that is **deliberately** trying to get out.

- Does: keep the real working tree and its uncommitted work out of reach of
  ordinary commands (Claude sees only the clone), and keep `~/.claude`, your
  git/`gh` credentials and `.env`/`keys/` secrets out of the containers.
  Without `--write` the sandbox has no credentials and cannot push or open
  PRs; with it, it has exactly the `neil-goodgame-claude` token.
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
