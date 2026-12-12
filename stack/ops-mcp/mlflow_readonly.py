"""MLflow's MCP server with only its read tools.

MLflow's server has tool categories but no read-only switch, and its
default genai set mixes reads with writes (delete_traces, create_run,
log_trace_feedback...). This builds the full server and keeps the tools in
READ_TOOLS, so a new MLflow release that adds a tool adds nothing here
until it is listed.
"""

import asyncio

from mlflow.mcp.server import create_mcp

READ_TOOLS = frozenset({
    "search_experiments", "get_experiment", "list_runs", "describe_run",
    "search_traces", "get_trace", "get_trace_assessment", "list_scorers",
})


def build():
    """Return MLflow's MCP server with only the tools in READ_TOOLS."""
    server = create_mcp()
    for tool in asyncio.run(server.list_tools()):
        if tool.name not in READ_TOOLS:
            server.local_provider.remove_tool(tool.name)
    return server


if __name__ == "__main__":
    build().run(show_banner=False)
