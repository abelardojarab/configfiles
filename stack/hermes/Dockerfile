# Thin wrapper around the upstream Hermes Agent image, adding the coding-agent
# CLIs that Hermes' bundled skills (autonomous-ai-agents/opencode, /codex)
# drive through its terminal tool, plus Claude Code, GitHub's Copilot CLI,
# aider, kubectl, helm and the Docker CLI, as code-server has them. All but
# the Docker CLI, which tracks Docker's repository as in code-server, are
# pinned so a rebuild never changes them silently; bump the versions here
# on purpose.
#
# The base is built from the upstream checkout, untouched:
#   docker build -t hermes-agent-upstream ~/containers/hermes-agent-src
# then `docker compose build hermes && docker compose up -d hermes`.
#
# Their configs live in the HOME Hermes gives terminal commands
# (/opt/data/home = ~/.hermes/home on the host), so they survive rebuilds:
# home/.config/opencode/opencode.json and home/.codex/config.toml, both
# on litellm at 127.0.0.1:4001 (this container uses host networking).
FROM hermes-agent-upstream:latest
# Root is already the base image's user: its s6 entrypoint drops to the
# hermes user itself, so there is no USER to switch back to.
USER root
# The npm package runs Copilot's standalone binary, which downloads and
# runs newer versions unless COPILOT_AUTO_UPDATE is false, as in
# code-server.
ENV COPILOT_AUTO_UPDATE=false
RUN npm install -g --no-fund --no-audit \
      opencode-ai@1.19.6 @openai/codex@0.174.0 @github/copilot@1.0.128 \
 && npm cache clean --force \
 && opencode --version && codex --version && copilot --version

# kubectl and helm for the host's cluster, at code-server's pins (see
# stack/code-server/Dockerfile for why these versions). The kubeconfig
# is the host's, mounted read-only by docker-compose.yml.
ARG KUBECTL_VERSION=v1.28.15
ARG KUBECTL_SUM=1f7651ad0b50ef4561aa82e77f3ad06599b5e6b0b2a5fb6c4f474d95a77e41c5
ARG HELM_TGZ=https://get.helm.sh/helm-v3.22.1-linux-amd64.tar.gz
ARG HELM_SUM=896cf63684a42a723d61c980369d6e588330927deb13676ca0d85006dd6da0ea
RUN cd /tmp \
 && curl -fsSL -o kubectl \
      "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
 && curl -fsSL -o helm.tgz "${HELM_TGZ}" \
 && printf '%s  %s\n' "${KUBECTL_SUM}" kubectl \
      "${HELM_SUM}" helm.tgz | sha256sum -c - \
 && install -m 0755 kubectl /usr/local/bin/kubectl \
 && tar -C /usr/local/bin -xzf helm.tgz --strip-components=1 \
      linux-amd64/helm \
 && rm -f kubectl helm.tgz

# Claude Code, the native binary, at code-server's pin and checksum.
# The self-updater cannot write to /usr/local/bin, so it is off. It
# keeps its login and settings under HOME (~/.hermes/home on the host).
ARG CLAUDE_GCS=https://storage.googleapis.com
ARG CLAUDE_BUCKET=claude-code-dist-86c565f3-f756-42ad-8dfa-d59b1c096819
ARG CLAUDE_URL=${CLAUDE_GCS}/${CLAUDE_BUCKET}/claude-code-releases
ARG CLAUDE_VERSION=2.1.325
ARG CLAUDE_SUM=0dc4f4a9a165fc60746d7ae8489712e5fc352f1e7ad4eb22e7141bd0812eb0cf
ENV DISABLE_AUTOUPDATER=1
RUN curl -fsSL -o /tmp/claude \
      "${CLAUDE_URL}/${CLAUDE_VERSION}/linux-x64/claude" \
 && echo "${CLAUDE_SUM}  /tmp/claude" | sha256sum -c - \
 && install -m 0755 /tmp/claude /usr/local/bin/claude \
 && rm -f /tmp/claude

# Docker CLI, Compose and Buildx from Docker's Debian repository, as in
# code-server, for the host's socket that docker-compose.yml mounts. The
# key must match Docker's published fingerprint before it is trusted.
# hermes joins a group with the host's docker GID; s6-setuidgid, which
# starts Hermes' services as hermes, applies its supplementary groups.
ARG DOCKER_GID=135
ARG DOCKER_KEY_FPR=9DC858229FC7DD38854AE2D88D81803C0EBFCD88
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y gnupg \
 && install -m 0755 -d /etc/apt/keyrings \
 && curl -fsSL https://download.docker.com/linux/debian/gpg \
      -o /tmp/docker.asc \
 && gpg --show-keys --with-colons /tmp/docker.asc \
      | grep -q "^fpr:::::::::${DOCKER_KEY_FPR}:" \
 && mv /tmp/docker.asc /etc/apt/keyrings/docker.asc \
 && . /etc/os-release \
 && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc]" \
      "https://download.docker.com/linux/debian ${VERSION_CODENAME} stable" \
      > /etc/apt/sources.list.d/docker.list \
 && apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y \
      docker-ce-cli docker-compose-plugin docker-buildx-plugin \
 && rm -rf /var/lib/apt/lists/* \
 && group=$(getent group "${DOCKER_GID}" | cut -d: -f1) \
 && if [ -z "$group" ]; then \
      group=dockerhost; groupadd -g "${DOCKER_GID}" "$group"; \
    fi \
 && usermod -aG "$group" hermes

# The host's CUDA toolkit, mounted at /usr/local/cuda by
# docker-compose.yml as in code-server; last on PATH, as there. Hermes'
# terminal runs a login shell, whose /etc/profile resets PATH, so
# profile.d adds it there too.
ENV PATH=$PATH:/usr/local/cuda/bin
RUN echo 'PATH="$PATH:/usr/local/cuda/bin"' > /etc/profile.d/cuda.sh

# aider, at code-server's version, in a venv of its own: it pins most of
# its dependencies, which would clash with Hermes' own. It needs Python
# below 3.13, older than the image's, so uv installs a 3.12 under /opt.
# Only aider itself is linked onto PATH. aider-gemini, which points it
# at cli-proxy-api's Gemini, aider-opus, at litellm's Opus 5.5 route,
# and aider-copilot, at GitHub Copilot's API, are what the aider-gemini,
# aider-opus and aider-copilot MCP servers (stack/aider-mcp/server.py)
# run.
RUN UV_PYTHON_INSTALL_DIR=/opt/python uv venv --python 3.12 /opt/aider \
 && uv pip install --no-cache --python /opt/aider/bin/python \
      aider-chat==0.86.2 \
 && ln -s /opt/aider/bin/aider /usr/local/bin/aider
COPY --chmod=0755 aider-gemini aider-opus aider-copilot /usr/local/bin/
