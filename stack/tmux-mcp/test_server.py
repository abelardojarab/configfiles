"""Tests for tmux-mcp's HTTP front; a stand-in plays tmux-mcp itself.

Run from stack/tmux-mcp:
  uv run --no-project --python 3.12 --with fastmcp==4.2.11 \
      --with uvicorn==0.58.0 --with pyyaml==6.0.3 python -m unittest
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
import types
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
             window: bool | None = None, command: str | None = None,
             timeout: float | None = None,
             timeoutSeconds: float | None = None) -> str:
        return json.dumps({"got": [os.getpid(), slot, isolated, command,
                                   window], "timedOut": False})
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
        [part] = reply.content
        return json.loads(part.text)["got"]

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

    # Two chats of one session once both got slot 1 and mixed their commands.
    def test_calls_without_a_slot_get_terminals_of_their_own(self):
        got = self._got(("execute-command", {"command": "ls"}),
                        ("start-and-watch", {"slot": None, "window": True}))
        self.assertEqual([reply[1:] for reply in got],
                         [[True, "ls", None], [True, None, None]])
        self.assertNotEqual(got[0][0], got[1][0])

    def test_a_terminal_is_used_again_by_its_number(self):
        async def run():
            async with self._client() as client:
                slot = (await self._call(client, "execute-command"))[1]
                return slot, [
                    (await self._call(client, name, slot=slot))[1:3]
                    for name in ("execute-command", "send-keys",
                                 "run-in-repl", "capture-pane")]
        slot, got = asyncio.run(run())
        self.assertEqual(got, [[slot, True]] * 3 + [[slot, None]])

    def test_list_slots_needs_no_terminal(self):
        self.assertEqual(self._got(("list-slots", {})), [[None] * 4])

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
            {"type": "object", "required": ["slot"], "properties": {
                "slot": server._SLOT, "keys": text}},
            {"type": "object", "properties": {}}])

    def test_a_tool_that_opens_no_new_terminal_is_shown_to_need_a_slot(self):
        async def tools(_):
            return [fastmcp.tools.Tool(name=name, parameters={
                "type": "object", "properties": {"slot": {}},
                "required": ["command"]})
                    for name in ("run-in-repl", "execute-command")]
        shown = asyncio.run(server._Terminals().on_list_tools(None, tools))
        self.assertEqual([tool.parameters["required"] for tool in shown],
                         [["command", "slot"], ["command"]])
        self.assertIn("Leave it out", str(shown[1].parameters))

    def test_a_tool_that_waits_shows_the_longest_wait(self):
        async def tools(_):
            return [fastmcp.tools.Tool(name="watch-pane", parameters={
                "type": "object", "properties": {
                    "timeout": {"description": "at most 1500 seconds"}}})]
        shown = asyncio.run(server._Terminals().on_list_tools(None, tools))
        [tool] = shown
        self.assertIn("60 by default and 600 at most",
                      str(tool.parameters["properties"]["timeout"]))


class SlotsTest(unittest.IsolatedAsyncioTestCase):
    """Which terminal a call gets, without a server."""

    def setUp(self):
        self.terminals = server._Terminals()
        self.passed_on = []
        self.arguments = None  # Of the last call passed on.
        self.state = None  # What pane-state says once a command timed out.
        self.refused = None  # The tool that answers with an error.

    async def _call(self, name, arguments=None, session="s", wait=None):
        """Return the slot a call got; it takes until wait is set."""
        [part] = (await self._reply(name, arguments, session, wait)).content
        return json.loads(part.text)["slot"]

    async def _reply(self, name, arguments=None, session="s", wait=None):
        async def forward(context):
            self.arguments = context.message.arguments
            slot = self.arguments["slot"]
            self.passed_on.append((context.message.name, slot))
            if wait:
                await wait.wait()
            if context.message.name == self.refused:
                return fastmcp.tools.ToolResult(content="no", is_error=True)
            return fastmcp.tools.ToolResult(content=json.dumps(
                self.state if context.message.name == "pane-state" else
                {"slot": slot, "timedOut": self.state is not None}))
        return await self.terminals.on_call_tool(middleware.MiddlewareContext(
            message=mcp_types.CallToolRequestParams(
                name=name, arguments=arguments),
            fastmcp_context=types.SimpleNamespace(session_id=session)),
                                                 forward)

    async def _start(self, name, arguments=None):
        """Return a call at work, and the event that ends it."""
        done = asyncio.Event()
        count = len(self.passed_on)
        task = asyncio.create_task(self._call(name, arguments, wait=done))
        while len(self.passed_on) == count and not task.done():
            await asyncio.sleep(0)
        return task, done

    async def test_a_slot_that_was_not_given_out_is_refused(self):
        with mock.patch.object(server.random, "choice", return_value=1):
            await self._call("execute-command")
        for name, arguments, session in (
                ("execute-command", {"slot": 2}, "s"),
                ("execute-command", {"slot": 1}, "another"),
                ("send-keys", None, "s"), ("send-keys", {"slot": True}, "s"),
                ("send-keys", {"slot": [1]}, "s"),
                ("close-pane", {"slot": "all"}, "s")):
            with self.subTest(arguments), self.assertRaisesRegex(
                    fastmcp.exceptions.ToolError, "not a terminal of yours"):
                await self._call(name, arguments, session)

    async def test_a_search_through_everything_is_not_passed_on(self):
        slot = await self._call("execute-command", {"command": "ls"})
        self.passed_on.clear()
        for name, arguments in (
                ("execute-command", {"command": "grep -r x ~"}),
                ("execute-command", {"command": "grep -r x .."}),
                ("start-and-watch", {"command": "find / -name x"}),
                ("send-keys", {"slot": slot, "keys": "grep -r x ~"})):
            with self.subTest(name), self.assertRaisesRegex(
                    fastmcp.exceptions.ToolError, "not run"):
                await self._call(name, arguments)
        self.assertEqual(self.passed_on, [])
        # Its folder is not known any more.
        await self._call("execute-command",
                         {"slot": slot, "command": "grep -r x .."})
        self.assertEqual(self.passed_on, [("execute-command", slot)])

    # A "cat" without a file once held a chat until LibreChat ended it.
    async def test_a_command_still_at_work_is_described_in_the_reply(self):
        for waiting, said in ((True, "cat waits for input"),
                              (False, "cat is at work")):
            self.state = {"foregroundCmd": "cat", "waitingForInput": waiting}
            with self.subTest(waiting):
                self.passed_on.clear()
                own, added = (await self._reply(
                    "execute-command", {"timeoutSeconds": "5"})).content
                slot = json.loads(own.text)["slot"]
                self.assertEqual(self.passed_on, [("execute-command", slot),
                                                  ("pane-state", slot)])
                self.assertIn(f"in slot {slot} after 5 seconds: {said}",
                              added.text)

    async def test_a_command_that_ended_gets_no_more_than_its_reply(self):
        reply = await self._reply("execute-command")
        self.assertEqual(len(reply.content), 1)
        self.assertEqual(len(self.passed_on), 1)

    # start-and-watch says itself what still runs.
    async def test_only_execute_command_gets_the_description(self):
        self.state = {"foregroundCmd": "cat", "waitingForInput": True}
        reply = await self._reply("start-and-watch")
        self.assertEqual(len(reply.content), 1)

    async def test_an_error_of_tmux_mcp_is_passed_on_as_it_is(self):
        self.state = {"foregroundCmd": "cat", "waitingForInput": True}
        self.refused = "execute-command"
        reply = await self._reply("execute-command")
        self.assertEqual([part.text for part in reply.content], ["no"])
        self.refused = "pane-state"
        self.assertEqual(len((await self._reply(
            "execute-command")).content), 1)

    async def test_no_call_waits_longer_than_the_longest_wait(self):
        slot = await self._call("execute-command")
        for name, argument, default in (
                ("execute-command", "timeoutSeconds", 600),
                ("run-in-repl", "timeout", 10),
                ("start-and-watch", "timeout", 60),
                ("watch-pane", "timeout", 60)):
            for asked, got in ((None, default), (599, 599), ("600", "600"),
                               (601, 600), ("1500", 600), ("nan", 600),
                               ("soon", "soon"), ([], [])):
                with self.subTest(name, asked=asked):
                    await self._call(name, {"slot": slot, argument: asked})
                    self.assertEqual(self.arguments[argument], got)

    async def test_a_closed_terminal_is_no_longer_the_callers(self):
        slot = await self._call("execute-command")
        await self._call("close-pane", {"slot": slot})
        with self.assertRaisesRegex(fastmcp.exceptions.ToolError, "not a"):
            await self._call("capture-pane", {"slot": slot})
        self.assertEqual(self.passed_on, [("execute-command", slot),
                                          ("close-pane", slot)])

    async def test_two_calls_may_close_a_terminal_with_a_third_at_work(self):
        task, done = await self._start("execute-command")
        slot = self.passed_on[0][1]
        first, close = await self._start("close-pane", {"slot": slot})
        await self._call("close-pane", {"slot": slot})
        with self.assertRaisesRegex(fastmcp.exceptions.ToolError, "not a"):
            await self._call("capture-pane", {"slot": slot})
        with mock.patch.object(server.random, "choice", return_value=slot):
            await self._call("execute-command")
        close.set()
        done.set()
        self.assertEqual([await first, await task], [slot, slot])
        self.assertEqual(await self._call("send-keys", {"slot": slot}), slot)

    # The first is at work and the second was used again, so the third goes.
    async def test_with_all_in_use_the_longest_idle_terminal_goes(self):
        task, done = await self._start("execute-command")
        slots = [await self._call("execute-command") for _ in range(63)]
        self.assertEqual({self.passed_on[0][1], *slots}, set(range(1, 65)))
        await self._call("send-keys", {"slot": slots[0]})
        self.passed_on.clear()
        self.assertEqual(await self._call("execute-command"), slots[1])
        self.assertEqual(self.passed_on, [("close-pane", slots[1]),
                                          ("execute-command", slots[1])])
        done.set()
        await task

    async def test_with_a_call_at_work_in_every_terminal_there_is_none(self):
        started = [await self._start("execute-command") for _ in range(64)]
        with self.assertRaisesRegex(fastmcp.exceptions.ToolError, "every"):
            await self._call("start-and-watch")
        for task, done in started:
            done.set()
            await task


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
