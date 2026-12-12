# Jupyter MCP server (datalayer's) for the host's JupyterLab: agents
# open notebooks and run code in its kernels, as the host user. 1.3.0
# is the newest release whose Jupyter side (jupyter-collaboration 4.x)
# installs on that JupyterLab's Python 3.9; --exclude-newer keeps its
# unpinned dependencies as they were at its release, since later ones
# renamed what it asks for ("Unknown sandbox variant: jupyter").
FROM ghcr.io/astral-sh/uv:0.13.15 AS uv
FROM python:3.12-slim
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_TOOL_DIR=/opt/tools UV_TOOL_BIN_DIR=/usr/local/bin UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never
RUN uv tool install --exclude-newer 2026-08-10 jupyter-mcp-server==1.3.0
COPY launch.py export.py /app/
USER 501:501
ENV HOME=/tmp
CMD ["/opt/tools/jupyter-mcp-server/bin/python", "-u", "/app/launch.py", \
     "start", "--transport", "streamable-http"]
