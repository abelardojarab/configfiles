# Thin wrapper around the upstream Hermes Agent image, adding the coding-agent
# CLIs that Hermes' bundled skills (autonomous-ai-agents/opencode, /codex)
# drive through its terminal tool, plus Claude Code, kubectl and helm, as
# code-server has them. Pinned so a rebuild never changes them silently;
# bump the versions here on purpose.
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
RUN npm install -g --no-fund --no-audit \
      opencode-ai@1.19.6 @openai/codex@0.174.0 \
 && npm cache clean --force \
 && opencode --version && codex --version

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
