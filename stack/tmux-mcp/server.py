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
them, and all of a user's LibreChat chats use one session. So the server
gives out the numbers: execute-command and start-and-watch without one open
a new terminal. With 64 open, that closes the least recently used one with
no call at work. The terminals are on a tmux server apart from the user's
sessions. To watch:
  tmux -L mcp-headless attach
A session ends when its client closes it or is idle for _IDLE seconds. Its
terminals close when the next session starts.

tmux-mcp follows commands through PROMPT_COMMAND, which dotfiles/.bashrc
keeps in these terminals. It needs tmux 3.2 or later.

A call waits for its command for _LONGEST_WAIT seconds at most; the command
goes on after that, and the reply of execute-command says what it is doing.

A search through the whole home folder or a whole drive is refused, see
broad_search.py: it takes hours, and the agent waits for it.

A caller can run any command as the user, on the host. So every request
must carry "Authorization: Bearer $TMUX_MCP_TOKEN"; the server reads that
token from the file TMUX_MCP_ENV_FILE names (stack/.env) and will not start
without it.
"""

import collections
import json
import os
import pathlib
import random
import sys
import types

# The host's pylint lacks fastmcp; uv installs it for this script.
import fastmcp  # pylint: disable=import-error
from fastmcp.client import transports  # pylint: disable=import-error
from fastmcp.server import middleware  # pylint: disable=import-error
from fastmcp.server.auth.providers import jwt  # pylint: disable=import-error
from fastmcp.server.providers import proxy  # pylint: disable=import-error
import mcp_types  # pylint: disable=import-error
from mcp_types import jsonrpc  # pylint: disable=import-error
from mcp_types import version as versions  # pylint: disable=import-error
from starlette import middleware as asgi  # pylint: disable=import-error
from starlette import responses  # pylint: disable=import-error

sys.path.insert(0, str(
    pathlib.Path(__file__).resolve().parent.parent / "mcp-groups"))
import mcp_sync  # noqa: E402  pylint: disable=C0413,E0401
import broad_search  # noqa: E402  pylint: disable=C0413,C0411

_TMUX_MCP = pathlib.Path.home() / ".local/bin/tmux-mcp"
# Where a new terminal starts.
_FOLDER = str(pathlib.Path.home() / "workspace")
# This server's own settings. A program that an agent starts may read PORT.
# With the uv ones, "uv pip install" would change this server's packages.
_OWN = ("BIND", "PORT", "TMUX_MCP_ENV_FILE", "VIRTUAL_ENV", "UV",
        "UV_RUN_RECURSION_DEPTH")
# Long enough for a job that runs overnight. The library's default is 30
# minutes; without a limit, clients that never close would add up.
_IDLE = 12 * 3600
# LibreChat ends a reply after 20 minutes without progress, and tmux-mcp
# itself lets one call wait for 25.
_LONGEST_WAIT = 600
# The tools that wait: the argument that says how long, and its default.
_WAITS = {"execute-command": ("timeoutSeconds", _LONGEST_WAIT),
          "run-in-repl": ("timeout", 10),
          "start-and-watch": ("timeout", 60),
          "watch-pane": ("timeout", 60)}
# The tools that open a new terminal when the call names no slot.
_STARTING = frozenset(("execute-command", "start-and-watch"))
# The tools that open a terminal when its slot has none.
_OPENING = _STARTING | {"send-keys", "run-in-repl"}
# The rest of tmux-mcp's tools show things in the user's own window, which
# there is none of here, or start a browser.
_OFFERED = _OPENING | {"capture-pane", "pane-state", "watch-pane",
                       "list-slots", "close-pane"}

# In place of tmux-mcp's own, which speaks of the user's window.
_SLOT = {"type": "integer", "minimum": 1, "maximum": 64,
         "description": "The number of your terminal, from the reply to the "
                        "call that opened it."}
_NEW_SLOT = {**_SLOT, "description": _SLOT["description"] + (
    " Leave it out to open a new terminal.")}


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
            cwd=_FOLDER)

    def new(self):
        """Return a client for a new session."""
        client = super().new()
        client.transport = self._launch()
        return client


class _Terminals(middleware.Middleware):
    """Offer the tools that work without a window, and give out the slots."""

    def __init__(self):
        # For each session, the terminals in its open slots, the least
        # recently used first. calls counts the calls at work in one.
        self._sessions = collections.defaultdict(collections.OrderedDict)

    async def on_list_tools(self, context, call_next):
        """Return the offered tools, described as they work here."""
        offered = []
        for tool in await call_next(context):
            if tool.name not in _OFFERED:
                continue
            starting = tool.name in _STARTING
            parameters = {**tool.parameters, "properties": {
                name: (_NEW_SLOT if starting else _SLOT)
                if name == "slot" else value
                for name, value in tool.parameters.get(
                    "properties", {}).items()
                if name not in ("isolated", "window")}}
            waits = _WAITS.get(tool.name)
            if waits:
                argument, default = waits
                parameters["properties"][argument] = {
                    "type": "number", "description":
                    f"Seconds to wait before the call answers, {default} by "
                    f"default and {_LONGEST_WAIT} at most. What runs in the "
                    "terminal goes on after that."}
            if not starting and "slot" in parameters["properties"]:
                parameters["required"] = [
                    *parameters.get("required", ()), "slot"]
            offered.append(tool.model_copy(
                update={"parameters": parameters}))
        return offered

    async def on_call_tool(self, context, call_next):
        """Pass a call on to the caller's own terminal, or to a new one.

        Raises ToolError for a tool that is not offered, for a slot that was
        not given out, for a search through a whole home folder or drive,
        and when a call is at work in every slot.
        """
        name = context.message.name
        if name not in _OFFERED:
            raise fastmcp.exceptions.ToolError(f"no tool named {name}")
        if name == "list-slots":
            return await call_next(context)
        arguments = dict(context.message.arguments or {})
        slots = self._sessions[context.fastmcp_context.session_id]
        slot = arguments.get("slot")
        broad = broad_search.find(
            str(arguments.get("keys" if name == "send-keys" else "command")
                or ""),
            _FOLDER if slot is None else None)
        if broad:
            raise fastmcp.exceptions.ToolError(
                f"not run: a search through all of {broad} takes hours. "
                "Search one project folder instead, such as "
                "~/containers/librechat, or use the code tools for source "
                "trees")
        reused = False
        if slot is None and name in _STARTING:
            slot, reused = self._free(slots)
        elif (isinstance(slot, bool) or not isinstance(slot, int)
              or slot not in slots):
            raise fastmcp.exceptions.ToolError(
                f"slot {slot} is not a terminal of yours. To open one, call "
                "execute-command or start-and-watch without a slot; the "
                "reply has its number")
        terminal = slots.setdefault(slot, types.SimpleNamespace(calls=0))
        terminal.calls += 1
        slots.move_to_end(slot)
        try:
            if reused:
                await call_next(self._call(
                    context, "close-pane", {"slot": slot}))
            arguments["slot"] = slot
            if name in _OPENING:
                arguments["isolated"] = True
                arguments.pop("window", None)  # Refused with isolated.
            waits = _WAITS.get(name)
            if waits:
                argument, default = waits
                arguments[argument] = _wait(arguments.get(argument), default)
            result = await call_next(self._call(context, name, arguments))
            # An error is plain text, not JSON.
            if (name == "execute-command" and not result.is_error
                    and json.loads(result.content[0].text)["timedOut"]):
                state = await call_next(self._call(
                    context, "pane-state", {"slot": slot}))
                if not state.is_error:  # The terminal may be closed by now.
                    result.content.append(mcp_types.TextContent(
                        type="text", text=_still_running(
                            slot, arguments[argument],
                            json.loads(state.content[0].text))))
        finally:
            terminal.calls -= 1
        # Another call may have closed it, and its slot been given out again.
        if name == "close-pane" and slots.get(slot) is terminal:
            del slots[slot]
        return result

    @staticmethod
    def _call(context, name, arguments):
        """Return the context of a call to another tool or slot."""
        return context.copy(message=context.message.model_copy(
            update={"name": name, "arguments": arguments}))

    @staticmethod
    def _free(slots):
        """Return a slot for a new terminal, and whether one is open there.

        With all in use it is the least recently used one without a call at
        work; raises ToolError when there is none. A random number, so that
        one from before a restart of the server is seldom another agent's.
        """
        unused = [slot for slot in range(1, _SLOT["maximum"] + 1)
                  if slot not in slots]
        if unused:
            return random.choice(unused), False
        for slot, terminal in slots.items():
            if not terminal.calls:
                return slot, True
        raise fastmcp.exceptions.ToolError(
            "a command is running in every terminal; try again later")


def _wait(asked, default):
    """Return how long a call may wait, in seconds.

    That is default when asked is None, and _LONGEST_WAIT when asked is a
    number above it, a string of one, or NaN. Anything else is returned as it
    is; tmux-mcp refuses what is below 1 or not a number.
    """
    if asked is None:
        return default
    try:
        fits = float(asked) <= _LONGEST_WAIT
    except (TypeError, ValueError):
        fits = True
    return asked if fits else _LONGEST_WAIT


def _still_running(slot, seconds, state):
    """Return what to tell an agent whose command has not ended.

    state is the reply of pane-state for the command's terminal.
    """
    stop = 'stop it with send-keys, keys "C-c" and literal false'
    if state["waitingForInput"]:
        doing = (f"{state['foregroundCmd']} waits for input, which will not "
                 f"come by itself. Send it with send-keys, or {stop}.")
    else:
        doing = (f"{state['foregroundCmd']} is at work. Wait for it with "
                 f"watch-pane, or {stop}.")
    return (f"The command still runs in slot {slot} after {seconds} "
            f"seconds: {doing} What it printed is in output, above.")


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
            "A slot is a terminal's number. execute-command and "
            "start-and-watch open a new terminal when you give no slot, and "
            "the reply has its number: give that number to go on in the same "
            "terminal. list-slots also shows the terminals of other agents "
            "at work; leave those alone. execute-command runs a command and "
            f"waits for it, for {_LONGEST_WAIT} seconds at most: then it "
            "says what still runs, and the command goes on. Do not run what "
            "reads the keyboard, such as cat without a file. "
            "start-and-watch starts a server or a long job "
            "and returns when a pattern shows up; send-keys with literal "
            "false sends keys such as C-c. Close each of your slots with "
            "close-pane when done. Never search the whole home folder or a "
            "whole drive: that is refused. Commands run on the host as the "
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
