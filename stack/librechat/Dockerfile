# Thin wrapper around the upstream LibreChat image, adding a passwd entry for
# uid/gid 501 (the arbitrary-uid pattern this image runs as, set via `user:
# "501:501"` in docker-compose.yml). Without an entry, any MCP server that
# calls Node's os.userInfo() (libuv's uv_os_get_passwd, e.g.
# @mkusaka/mcp-shell-server) crashes with ERR_SYSTEM_ERROR/ENOENT at startup
# -- /etc/passwd is root:root 644 in the base image, not writable by 501 at
# runtime, so this has to be baked in at build time instead. HOME=/tmp
# matches the NPM_CONFIG_CACHE/HOME=/tmp workaround already used elsewhere in
# librechat.yaml for the same uid-with-no-passwd-entry root cause.
FROM registry.librechat.ai/danny-avila/librechat-dev:latest
USER root
RUN echo "abelardojara:x:501:501::/tmp:/bin/sh" >> /etc/passwd
# zx 8, which @mkusaka/mcp-shell-server runs commands through, defines its
# argument quoting only when it finds bash on import. Without bash every
# shell_exec fails with "No quote function is defined". git lets shell_exec
# read the history of the repositories under the workspace mount. The rest
# are tools agents reach for in shell commands. ssh is left out on purpose:
# every agent with shell_exec could use it. tmux keeps a server or a long
# job running in this container after the shell_exec call that started it.
RUN apk add --no-cache bash git curl jq make ripgrep tmux
# tmux on the host's server, which docker-compose.yml mounts.
COPY --chmod=0755 host-tmux /usr/local/bin/
# Patch updateMCPServerTools to return tools instead of null when cache fencing fails for MCP servers
RUN sed -i '/async function updateMCPServerTools/,/async function mergeAppTools/ s/return null;/return serverTools;/g' /app/node_modules/@librechat/api/dist/index.cjs
# Allow 12 subagents per agent instead of 10: the orchestrators need more
# than 10 helpers.
COPY raise_subagent_cap.js /tmp/
RUN node /tmp/raise_subagent_cap.js 12 && rm /tmp/raise_subagent_cap.js
USER 501
