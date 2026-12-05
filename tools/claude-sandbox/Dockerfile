# Claude Code sandbox toolchain image: Claude Code CLI + gh + everything the
# repo's test commands need (JDK 25 to match backend_java, Node 22, Python/uv,
# git, docker client + compose plugin that talk to the DinD daemon via
# DOCKER_HOST). Built with no network isolation - it pulls from apt/NodeSource/
# npm/PyPI at build time, and the container gets full egress at run time
# (dependency resolution, image pulls inside DinD, and the model endpoint).
# Filesystem isolation model: /workspace is a VM-local volume seeded per run
# (see run.sh), never a live bind of the checkout, and no secrets are mounted.

FROM eclipse-temurin:25-jdk-noble

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
      git rsync ripgrep curl ca-certificates unzip less procps \
      docker.io docker-compose-v2 \
      python3 python3-pip python3-venv \
    && rm -rf /var/lib/apt/lists/*

# Node 22 for the Claude Code CLI (requires Node 18+; 22 to stay current).
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get update && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g @anthropic-ai/claude-code

# gh CLI from GitHub's own apt repo (works for the review workflow; token is
# opt-in via GH_TOKEN, see README).
RUN mkdir -p -m 755 /etc/apt/keyrings \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
         -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
         > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# uv for the Django backend's test commands (backend/CLAUDE.md runs uv run pytest).
RUN python3 -m pip install --no-cache-dir --break-system-packages uv

WORKDIR /workspace
