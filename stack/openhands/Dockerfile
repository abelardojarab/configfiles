# Thin wrapper around the upstream agent-canvas image, adding uv/uvx so its
# MCP "fetch" server can be `uvx mcp-server-fetch` instead of
# @tokenizin/mcp-npx-fetch (which has no output-size limit and was dumping
# entire fetched pages -- tens of thousands of tokens -- straight into the
# conversation, see 2026-08-20 slow-Telegram-reply investigation).
# `COPY --from=` of astral-sh's official uv image is their documented
# Docker-install method: just the static binaries, no extra layers.

# Alpine's tmux with the libraries it loads, for host-tmux below.
FROM alpine:3.24 AS tmux
RUN apk add --no-cache tmux && mkdir /out \
 && cp /usr/bin/tmux $(ldd /usr/bin/tmux | grep -o '/[^ ]*' | sort -u) /out/

FROM ghcr.io/openhands/agent-canvas:1.13.0
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/
# host-tmux, for the host's tmux 3.8: this image's 3.5a cannot talk to it,
# and stays as it is for OpenHands itself.
COPY --from=tmux /out/ /opt/host-tmux/
COPY --chmod=0755 host-tmux /usr/local/bin/
