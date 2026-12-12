# One gateway for four read-only ops MCP servers, run over stdio so they
# share one container, one port and one Host check. mcp-proxy starts
# all four with the container and serves each over streamable HTTP at
# /servers/<name>/mcp. If one exits while serving, the gateway exits
# and Docker restarts it; one that fails during startup is skipped, and
# healthcheck.py marks the container unhealthy. Each server gets its own uv tool
# environment, so their dependencies (several fastmcp majors) cannot
# clash.
FROM ghcr.io/astral-sh/uv:0.13.15 AS uv
FROM python:3.12-slim
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_TOOL_DIR=/opt/tools UV_TOOL_BIN_DIR=/usr/local/bin UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never
# zabbix-mcp-server is installed from git, pinned to a commit.
ARG ZABBIX_MCP_REF=0722f48ef6c3a98395cdb2b86d4eaabcecf9914f
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      git \
 && rm -rf /var/lib/apt/lists/*
RUN uv tool install mcp-proxy==0.15.2 \
 && uv tool install elasticsearch-mcp-server-es7==2.1.9 \
 && uv tool install mcp-portainer==2.45.3 \
 && uv tool install "mlflow[mcp]==3.16.0" \
 && uv tool install \
      "git+https://github.com/mpeirone/zabbix-mcp-server@$ZABBIX_MCP_REF"
COPY launch mlflow_readonly.py servers.json healthcheck.py /app/
USER 501:501
ENV HOME=/tmp
# Clients in stack containers call it as host.docker.internal; the MCP
# SDK refuses Host headers it was not told about (DNS rebinding guard).
CMD exec mcp-proxy --transport streamablehttp --pass-environment \
      --named-server-config /app/servers.json --host "$BIND" --port "$PORT" \
      --allowed-host "$BIND:$PORT" --allowed-host "host.docker.internal:$PORT"
