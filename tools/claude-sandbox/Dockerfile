# Claude Code sandbox toolchain image: Claude Code CLI + everything the repo's
# test commands need (JDK 25 to match backend_java, Node 22, Python/uv, git,
# docker client + compose plugin that talk to the DinD daemon via DOCKER_HOST).
# Built with no network isolation - it pulls from apt/NodeSource/npm/PyPI at
# build time, and the container gets full egress at run time (dependency
# resolution, image pulls inside DinD, and the model endpoint). The isolation
# that matters here is the filesystem: /workspace is a throwaway clone of the
# repo (see run.sh), not the real checkout, and no secrets are mounted. See
# README.md for why that holds against accidents but not a deliberate escape.

FROM eclipse-temurin:25-jdk-noble

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
      git rsync ripgrep curl ca-certificates unzip less procps \
      docker.io docker-compose-v2 \
      python3 python3-pip python3-venv \
    && rm -rf /var/lib/apt/lists/*

# Node 22 for the Claude Code CLI (it requires Node 18+; 22 to stay current).
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get update && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# run.sh passes the host's version, so the sandbox behaves like claude-local.
ARG CLAUDE_CODE_VERSION=latest
RUN npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"

# uv for the Django backend's test commands (backend/CLAUDE.md runs uv run pytest).
RUN python3 -m pip install --no-cache-dir --break-system-packages uv

# /workspace is a bind mount owned by the host user, not root; without this
# git refuses to work in it ("detected dubious ownership").
RUN git config --system --add safe.directory '*'

WORKDIR /workspace
