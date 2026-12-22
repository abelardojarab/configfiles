# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "fastmcp==4.2.11",
#   "pyyaml==6.0.3",
#   "uvicorn==0.58.0",
# ]
# ///
"""HTTP front for github.com/MadAppGang/tmux-mcp, a terminal for agents.

tmux-mcp speaks stdio and runs on the host, so an agent in a container
could not reach it. This serves it as http://$BIND:$PORT/mcp, as
systemd/tmux-mcp.service, on the Docker bridge address.

Each client session gets a tmux-mcp process of its own, and with it its own
numbered terminals. Subagents use the session of the agent that started
them, so they share its terminals and each needs a slot of its own. The
terminals are on a tmux server apart from the user's sessions. To watch:
  tmux -L mcp-headless attach
A session ends when its client closes it or is idle for _IDLE seconds. Its
terminals close when the next session starts.

tmux-mcp follows commands through PROMPT_COMMAND, which dotfiles/.bashrc
keeps in these terminals. It needs tmux 3.2 or later.

A caller can run any command as the user, on the host. So every request
must carry "Authorization: Bearer $TMUX_MCP_TOKEN"; the server reads that
token from the file TMUX_MCP_ENV_FILE names (stack/.env) and will not start
without it.
"""

import os
import pathlib
import sys

# The host's pylint lacks fastmcp; uv installs it for this script.
import fastmcp  # pylint: disable=import-error
from fastmcp.client import transports  # pylint: disable=import-error
from fastmcp.server import middleware  # pylint: disable=import-error
from fastmcp.server.auth.providers import jwt  # pylint: disable=import-error
from fastmcp.server.providers import proxy  # pylint: disable=import-error
from mcp_types import jsonrpc  # pylint: disable=import-error
from mcp_types import version as versions  # pylint: disable=import-error
from starlette import middleware as asgi  # pylint: disable=import-error
from starlette import responses  # pylint: disable=import-error

sys.path.insert(0, str(
    pathlib.Path(__file__).resolve().parent.parent / "mcp-groups"))
import mcp_sync  # noqa: E402  pylint: disable=C0413,E0401

_TMUX_MCP = pathlib.Path.home() / ".local/bin/tmux-mcp"
# This server's own settings. A program that an agent starts may read PORT.
# With the uv ones, "uv pip install" would change this server's packages.
_OWN = ("BIND", "PORT", "TMUX_MCP_ENV_FILE", "VIRTUAL_ENV", "UV",
        "UV_RUN_RECURSION_DEPTH")
# Long enough for a job that runs overnight. The library's default is 30
# minutes; without a limit, clients that never close would add up.
_IDLE = 12 * 3600
# The tools that open a terminal when its slot has none.
_OPENING = frozenset(("execute-command", "send-keys", "run-in-repl",
                      "start-and-watch"))
# The rest of tmux-mcp's tools show things in the user's own window, which
# there is none of here, or start a browser.
_OFFERED = _OPENING | {"capture-pane", "pane-state", "watch-pane",
                       "list-slots", "close-pane"}

# In place of tmux-mcp's own, which speaks of the user's window.
_SLOT = {"type": "integer", "minimum": 1, "maximum": 64,
         "description": "The number of a terminal, which the user does not "
                        "see. A command opens it when there is none."}


class _Client(proxy.StatefulProxyClient):
    """A client that starts a tmux-mcp for each session, not one for all."""

    def __init__(self, command):
        self._command = command
        super().__init__(self._launch())

    def _launch(self):
        """Return what starts tmux-mcp, in the user's workspace."""
        env = {name: value for name, value in os.environ.items()
               if name not in _OWN}
        env["HISTFILE"] = "/dev/null"  # Not the user's shell history.
        python = os.environ.get("VIRTUAL_ENV")
        if python:
            own = os.path.join(python, "bin")
            env["PATH"] = os.pathsep.join(
                folder for folder in env["PATH"].split(os.pathsep)
                if folder != own)
        return transports.StdioTransport(
            str(self._command[0]), self._command[1:], env=env,
            cwd=str(pathlib.Path.home() / "workspace"))

    def new(self):
        """Return a client for a new session."""
        client = super().new()
        client.transport = self._launch()
        return client


class _Terminals(middleware.Middleware):
    """Offer the tools that work without a window, and open no window."""

    async def on_list_tools(self, context, call_next):
        """Return the offered tools, described as they work here."""
        offered = []
        for tool in await call_next(context):
            if tool.name not in _OFFERED:
                continue
            parameters = {**tool.parameters, "properties": {
                name: _SLOT if name == "slot" else value
                for name, value in tool.parameters.get(
                    "properties", {}).items()
                if name not in ("isolated", "window")}}
            if tool.name == "close-pane":  # See on_call_tool.
                parameters["required"] = ["slot"]
            offered.append(tool.model_copy(
                update={"parameters": parameters}))
        return offered

    async def on_call_tool(self, context, call_next):
        """Make a new terminal an isolated one, in slot 1 unless told.

        Raises ToolError for a tool that is not offered, and for close-pane
        without a number: "all" would close other subagents' terminals too.
        """
        name = context.message.name
        if name not in _OFFERED:
            raise fastmcp.exceptions.ToolError(f"no tool named {name}")
        arguments = context.message.arguments or {}
        if name == "close-pane" and not isinstance(
                arguments.get("slot"), int):
            raise fastmcp.exceptions.ToolError(
                "give the number of your own slot; close them one by one")
        if name in _OPENING:
            arguments = {**arguments, "isolated": True}
            arguments.pop("window", None)  # Refused with isolated.
            if arguments.get("slot") is None:
                arguments["slot"] = 1
            context = context.copy(message=context.message.model_copy(
                update={"arguments": arguments}))
        return await call_next(context)


class _Sessions:
    """ASGI wrapper that turns down MCP versions without client sessions.

    From 2026-07-28 on every request stands alone, so all clients would
    share one tmux-mcp and its terminals. A client offered only an older
    version uses that one.
    """

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        headers = dict(scope.get("headers") or ())
        version = headers.get(b"mcp-protocol-version", b"").decode("latin-1")
        if version not in versions.MODERN_PROTOCOL_VERSIONS:
            await self._app(scope, receive, send)
            return
        reply = responses.JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {
                "code": jsonrpc.UNSUPPORTED_PROTOCOL_VERSION,
                "message": "Unsupported protocol version",
                "data": {"supported": list(
                    versions.HANDSHAKE_PROTOCOL_VERSIONS),
                         "requested": version}}}, status_code=400)
        await reply(scope, receive, send)


def _server(token, command):
    """Return the server, which starts command for each client session.

    Raises ValueError when token is empty, so the server never runs open.
    """
    if not token:
        raise ValueError("TMUX_MCP_TOKEN is not set")
    return proxy.FastMCPProxy(
        client_factory=_Client(command).new_stateful, name="tmux",
        instructions=(
            "Terminals on the user's computer that stay open between calls, "
            "up to 12 hours apart. The user does not see them. "
            "A slot is a terminal's number, 1 unless you give one; "
            "close-pane always needs it. Agents at work at the same time may "
            "share the slots, so a subagent should pick a number from 2 to 64 "
            "at random and keep to it. execute-command runs a command and "
            "waits for it; start-and-watch starts a server or a long job "
            "and returns when a pattern shows up; send-keys with literal "
            "false sends keys such as C-c. Close each of your slots with "
            "close-pane when done. Commands run on the host as the "
            "user, not in a sandbox."),
        # FastMCP means this for tests because the token is in plain text, as
        # it is in stack/.env anyway.
        auth=jwt.StaticTokenVerifier({token: {"client_id": "stack",
                                              "scopes": []}}),
        middleware=[_Terminals()])


if __name__ == "__main__":
    fastmcp.settings.http_session_idle_timeout = _IDLE
    secrets = mcp_sync.env_secrets(os.environ["TMUX_MCP_ENV_FILE"])
    _server(secrets.get("TMUX_MCP_TOKEN"),
            [_TMUX_MCP, "-shell-type", "bash"]).run(
                "http", host=os.environ.get("BIND", "127.0.0.1"),
                port=int(os.environ.get("PORT", "18116")),
                middleware=[asgi.Middleware(_Sessions)], show_banner=False)
