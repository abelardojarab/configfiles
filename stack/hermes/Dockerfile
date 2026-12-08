# Thin wrapper around the upstream Hermes Agent image, adding the coding-agent
# CLIs that Hermes' bundled skills (autonomous-ai-agents/opencode, /codex)
# drive through its terminal tool. Pinned so a rebuild never changes them
# silently; bump the versions here on purpose.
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
