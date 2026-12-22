"""Tests for tmux-mcp's HTTP front; a stand-in plays tmux-mcp itself.

Run from stack/tmux-mcp:
  uv run --no-project --python 3.12 --with fastmcp==4.2.11 \
      --with uvicorn==0.58.0 --with pyyaml==6.0.3 python -m unittest test_server
"""

# The tests check the module's private helpers directly.
# pylint: disable=protected-access

import asyncio
import json
import os
import pathlib
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

import fastmcp  # pylint: disable=import-error
import mcp_types  # pylint: disable=import-error
import uvicorn  # pylint: disable=import-error
from fastmcp.server import middleware  # pylint: disable=import-error
from starlette import middleware as asgi  # pylint: disable=import-error

import server

# Every tool answers with its process and the arguments it got.
_STAND_IN = '''
import json, os, fastmcp
app = fastmcp.FastMCP("stand-in")
def add(name):
    @app.tool(name=name)
    def tool(slot: int | None = None, isolated: bool | None = None,
             window: bool | None = None, command: str | None = None) -> str:
        return json.dumps([os.getpid(), slot, isolated, command, window])
for name in ("execute-command", "send-keys", "run-in-repl",
             "start-and-watch", "capture-pane", "pane-state", "watch-pane",
             "list-slots", "close-pane", "notify"):
    add(name)
app.run(show_banner=False)
'''


class ServerTest(unittest.TestCase):
    """Calls the server over HTTP, as the clients do."""

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        stand_in = pathlib.Path(folder.name) / "stand_in.py"
        stand_in.write_text(_STAND_IN, encoding="utf-8")
        app = server._server("secret", [sys.executable, str(stand_in)])
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        cls.url = f"http://127.0.0.1:{port}/mcp"
        web = uvicorn.Server(uvicorn.Config(
            app.http_app(middleware=[asgi.Middleware(server._Sessions)]),
            port=port, log_level="error"))
        thread = threading.Thread(target=web.run, daemon=True)
        thread.start()
        # uvicorn has only a flag for this, no event to wait on.
        deadline = time.monotonic() + 30
        while not web.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("the server did not start")
            time.sleep(0.05)

        def stop():
            web.should_exit = True
            thread.join(10)
        cls.addClassCleanup(stop)

    def _client(self):
        return fastmcp.Client(self.url, auth="secret")

    @staticmethod
    async def _call(client, name, **arguments):
        """Return the pid, slot, isolated, command and window it got."""
        reply = await client.call_tool(name, arguments)
        return json.loads(reply.content[0].text)

    def _post(self, **headers):
        """Return the status and body of a request the server refuses."""
        request = urllib.request.Request(self.url, b"{}", {
            name.replace("_", "-"): value for name, value in headers.items()})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        with caught.exception as reply:
            return reply.code, reply.read()

    def test_each_session_has_its_own_tmux_mcp(self):
        async def run():
            async with self._client() as one, self._client() as two:
                return [(await self._call(client, "list-slots"))[0]
                        for client in (one, two, one, two)]
        pids = asyncio.run(run())
        self.assertNotEqual(pids[0], pids[1])
        self.assertEqual(pids[:2], pids[2:])

    def _got(self, *calls):
        """Return what the stand-in got for each call, without its pid."""
        async def run():
            async with self._client() as client:
                return [(await self._call(client, name, **arguments))[1:]
                        for name, arguments in calls]
        return asyncio.run(run())

    def test_a_new_terminal_is_isolated_and_has_a_number(self):
        self.assertEqual(self._got(
            ("execute-command", {"command": "ls"}),
            ("send-keys", {"slot": 3, "isolated": False}),
            ("run-in-repl", {"slot": None}),
            ("start-and-watch", {})), [
                [1, True, "ls", None], [3, True, None, None],
                [1, True, None, None], [1, True, None, None]])

    def test_a_new_terminal_never_asks_for_a_window(self):
        self.assertEqual(self._got(("start-and-watch", {"window": True})),
                         [[1, True, None, None]])

    def test_a_call_that_opens_no_terminal_is_passed_on_as_it_is(self):
        self.assertEqual(self._got(("capture-pane", {"slot": 2}),
                                   ("capture-pane", {})),
                         [[2, None, None, None], [None, None, None, None]])

    def test_tools_that_need_a_window_are_not_offered(self):
        async def run():
            async with self._client() as client:
                names = {tool.name for tool in await client.list_tools()}
                with self.assertRaisesRegex(Exception, "no tool named"):
                    await client.call_tool("notify", {})
                return names
        self.assertEqual(asyncio.run(run()), server._OFFERED)

    def test_a_request_without_the_token_is_refused(self):
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            self.assertEqual(self._post(**headers)[0], 401)

    def test_a_version_without_sessions_is_turned_down(self):
        status, body = self._post(Authorization="Bearer secret",
                                  MCP_Protocol_Version="2026-07-28")
        self.assertEqual(status, 400)
        error = json.loads(body)["error"]
        self.assertEqual(error["code"], -32022)
        self.assertIn("2025-11-25", error["data"]["supported"])
        self.assertNotIn("2026-07-28", error["data"]["supported"])


class TerminalsTest(unittest.TestCase):
    """The changes to the tools and to a call, without a server."""

    def test_a_tool_shows_a_number_for_the_slot_and_no_choice_of_window(self):
        text, choice = {"type": "string"}, {"type": "boolean"}

        async def tools(_):
            return [fastmcp.tools.Tool(name="send-keys", parameters=schema)
                    for schema in (
                        {"type": "object", "properties": {
                            "slot": text, "keys": text,
                            "window": choice, "isolated": choice}},
                        {"type": "object"})]
        shown = asyncio.run(server._Terminals().on_list_tools(None, tools))
        self.assertEqual([tool.parameters for tool in shown], [
            {"type": "object", "properties": {
                "slot": server._SLOT, "keys": text}},
            {"type": "object", "properties": {}}])

    def test_only_close_pane_is_shown_to_need_a_slot(self):
        async def tools(_):
            return [fastmcp.tools.Tool(name=name, parameters={
                "type": "object", "properties": {}, "required": []})
                    for name in ("close-pane", "pane-state")]
        shown = asyncio.run(server._Terminals().on_list_tools(None, tools))
        self.assertEqual([tool.parameters["required"] for tool in shown],
                         [["slot"], []])

    def test_a_call_may_leave_out_the_arguments(self):
        async def forward(context):
            return context.message.arguments
        call = middleware.MiddlewareContext(
            message=mcp_types.CallToolRequestParams(name="run-in-repl"))
        self.assertEqual(
            asyncio.run(server._Terminals().on_call_tool(call, forward)),
            {"slot": 1, "isolated": True})

    def test_close_pane_takes_the_number_of_one_slot_only(self):
        async def forward(context):
            return context.message.arguments

        def close(arguments):
            return asyncio.run(server._Terminals().on_call_tool(
                middleware.MiddlewareContext(
                    message=mcp_types.CallToolRequestParams(
                        name="close-pane", arguments=arguments)), forward))
        self.assertEqual(close({"slot": 3}), {"slot": 3})
        for arguments in (None, {}, {"slot": None}, {"slot": "all"}):
            with self.subTest(arguments), self.assertRaisesRegex(
                    fastmcp.exceptions.ToolError, "your own slot"):
                close(arguments)


class LaunchTest(unittest.TestCase):
    """What a terminal gets from this server's environment."""

    def test_a_terminal_gets_neither_the_servers_settings_nor_a_history(self):
        with mock.patch.dict(os.environ, {
                "PORT": "1", "BIND": "a", "TMUX_MCP_ENV_FILE": "b",
                "PATH": "/bin"}, clear=True):
            env = server._Client(["tmux-mcp"])._launch().env
        self.assertEqual(env, {"PATH": "/bin", "HISTFILE": "/dev/null"})

    def test_a_terminal_does_not_get_the_servers_own_python(self):
        with mock.patch.dict(os.environ, {
                "VIRTUAL_ENV": "/uv/a", "UV": "/uv/uv",
                "UV_RUN_RECURSION_DEPTH": "1",
                "PATH": "/uv/a/bin:/home/bin:/bin"}, clear=True):
            env = server._Client(["tmux-mcp"])._launch().env
        self.assertEqual(env, {"PATH": "/home/bin:/bin",
                               "HISTFILE": "/dev/null"})


class TokenTest(unittest.TestCase):
    """There must be a token."""

    def test_without_a_token_there_is_no_server(self):
        for token in (None, ""):
            with self.subTest(token), self.assertRaisesRegex(
                    ValueError, "TMUX_MCP_TOKEN"):
                server._server(token, ["tmux-mcp"])


if __name__ == "__main__":
    unittest.main()
