# Repository Guidelines

## Working alongside other agents

Multiple agents may work on this repository at the same time. Whenever possible, use a separate Git worktree and branch for each task so your changes stay isolated. Check `git worktree list` before starting and leave other agents’ worktrees and uncommitted changes untouched.

## GitHub identity

Use `neil-goodgame-claude` for all GitHub operations on `neilgoodgame/cadence`. If authentication fails, stop and report the issue instead of falling back to the personal account.

- For Git over SSH, use the repository-local `core.sshCommand` setting. In a fresh checkout, run `git config --local core.sshCommand 'ssh -F /dev/null -o IdentitiesOnly=yes -i ~/.ssh/id_ed25519_claude'`.
- Prefix every GitHub CLI command with `GH_CONFIG_DIR="$HOME/.config/gh-claude"`. Verify the account with `GH_CONFIG_DIR="$HOME/.config/gh-claude" gh api user --jq .login`.
- Leave global GitHub settings and commit author details unchanged.

## Project Structure and API Parity

Cadence is a training log and analytics app. Two backends implement the REST API defined in `openapi.yaml`. Treat this file as authoritative when generated docs differ.

- `backend_java/src/main/` contains the deployed Spring Boot service. Tests live in `src/test/`.
- `backend/` groups Django REST Framework code and tests by domain, including `activities/` and `workouts/`.
- `frontend/src/` contains the React and TypeScript app. Static assets live in `frontend/public/` and browser tests in `frontend/e2e/`.
- `infra/` contains Terraform and AWS deployment scripts.

For API changes, update the contract and check both implementations. Keep Django and Flyway migrations aligned so both produce the same PostgreSQL schema.

## Local Development and Builds

Run these commands from the repository root in separate terminals.

- `cd backend_java && docker compose up -d` starts the Java stack on port 8080.
- `cd frontend && npm ci && npm run dev` installs locked dependencies and starts Vite. Check its output for the local URL.

To use Django on port 8000, set `VITE_API_BASE_URL=http://localhost:8000` in `frontend/.env`. From `frontend/`, run `npm run build` to type-check and bundle the app.

## Coding Style and Naming

Use four spaces for Python and Java and two for TypeScript. Use snake_case for Python functions, camelCase for Java and TypeScript methods, and PascalCase for classes and React components.

In `backend/`, run `uv run ruff check .` and `uv run ruff format --check .`. In `frontend/`, run `npm run lint` for ESLint.

## Testing Guidelines

Add regression tests for changed behavior in each affected implementation. Run commands from the corresponding directory.

- **Java** — Run both `./gradlew unitTest` and `./gradlew integrationTest` before pushing. Integration tests require Docker and share PostgreSQL. Give each test class unique fixture values.
- **Django** — Name files `test_*.py`. Run `uv run pytest -m unit` and, with the `db` container running, `uv run pytest -m integration`.
- **Frontend** — Run `npm test` for Vitest. For affected browser flows, run `npm run test:e2e` against a real backend using Playwright.

## Commits and Pull Requests

Follow recent history with short imperative subjects and issue references, such as `Reject non-positive thresholds (#626)`. Link the issue in the PR, summarize behavior changes, note migration or parity implications, and list checks run. Include screenshots for visible UI changes.
