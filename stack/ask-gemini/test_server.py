"""Tests for ask-gemini: input checks, the tools offered and the loop.

Run from stack/ask-gemini:
  uv run --no-project --python 3.12 --with mcp==2.3.0 \
      --with pyyaml==6.0.3 --with httpx2==2.18.1 \
      python -m unittest test_server
"""

# The tests check the module's private helpers and limits directly.
# pylint: disable=protected-access

import asyncio
import contextlib
import fcntl
import json
import os
import pathlib
import tempfile
import types
import unittest
from unittest import mock

import httpx2  # pylint: disable=import-error
from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)
from mcp.types import (  # pylint: disable=import-error
    CallToolResult, ImageContent, TextContent, Tool, ToolAnnotations)

os.environ.update(MCP_NETWORK="host", CLI_PROXY_URL="http://proxy/v1")
import server  # noqa: E402  pylint: disable=wrong-import-position

_ASYNC_CLIENT = httpx2.AsyncClient  # PostTest patches the module's

_MANIFEST = {
    "groups": {"web": ["fetch", "site"], "local": ["fetch", "ask-gemini"]},
    "servers": {"fetch": {"command": "uvx", "args": ["fetch"]},
                "site": {"url": "http://h/mcp",
                         "headers": {"Authorization": "Bearer ${TOKEN}"}},
                "ask-gemini": {"command": "uv"}},
}


def _tool(name, read_only):
    annotations = (None if read_only is None
                   else ToolAnnotations(readOnlyHint=read_only))
    return Tool(name=name, description=f"{name} it", annotations=annotations,
                inputSchema={"type": "object"})


class _Session:
    """A started server: lists tools, and answers calls with result.

    list_tools raises list_error when it is set.
    """

    def __init__(self, tools=(), result=None, list_error=None):
        self.tools, self.result, self.calls = list(tools), result, []
        self.list_error = list_error

    async def list_tools(self):
        if self.list_error:
            raise self.list_error
        return types.SimpleNamespace(tools=self.tools)

    async def call_tool(self, name, arguments, read_timeout_seconds):
        self.calls.append((name, arguments, read_timeout_seconds))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _reply(content=None, calls=()):
    """A reply's message; calls are (id, name, arguments JSON)."""
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = [
            {"id": ident, "type": "function", "extra_content": {"sig": ident},
             "function": {"name": name, "arguments": arguments}}
            for ident, name, arguments in calls]
    return message


class ServersTest(unittest.TestCase):

    def test_groups_give_servers_in_order_once_without_this_one(self):
        self.assertEqual(server._servers(_MANIFEST, ["local", "web"]),
                         ["fetch", "site"])
        self.assertEqual(server._servers(_MANIFEST, []), [])
        manifest = dict(_MANIFEST, groups={"web": ["fetch", "site"],
                                           "ops": ["zab", "site"]})
        self.assertEqual(server._servers(manifest, ["ops", "web"]),
                         ["zab", "site", "fetch"])

    def test_an_unknown_group_raises_naming_the_known_ones(self):
        with self.assertRaisesRegex(ToolError, "unknown groups ops; "
                                    "known: web, local"):
            server._servers(_MANIFEST, ["web", "ops"])

    def test_settings_must_be_set_and_allowed(self):
        for value in ("", "lan"):
            with (self.subTest(value=value),
                  mock.patch.dict(os.environ, MCP_NETWORK=value),
                  self.assertRaisesRegex(SystemExit, "one of host, stack")):
                server._setting("MCP_NETWORK", ("host", "stack"))
        with (mock.patch.dict(os.environ, CLI_PROXY_URL=""),
              self.assertRaisesRegex(SystemExit, "manifest.yaml says$")):
            server._setting("CLI_PROXY_URL")
        with mock.patch.dict(os.environ):
            del os.environ["CLI_PROXY_URL"]
            with self.assertRaisesRegex(SystemExit, "CLI_PROXY_URL=''"):
                server._setting("CLI_PROXY_URL")
        with mock.patch.dict(os.environ, CLI_PROXY_URL="http://p"):
            self.assertEqual(server._setting("CLI_PROXY_URL"), "http://p")

    def test_the_lock_is_aider_mcp_gemini_and_opus_lock(self):
        stack = pathlib.Path(__file__).resolve().parent.parent
        self.assertEqual(server._LOCK_FILE,
                         stack / "aider-mcp" / ".aider-mcp.lock")


class StartTest(unittest.IsolatedAsyncioTestCase):

    async def test_offers_only_read_only_tools_and_reports_problems(self):
        # fetch starts; site's ${TOKEN} is not in the secrets, so it fails
        # in build_entry and fetch's tools are still offered.
        session = _Session([_tool("get", True), _tool("put", False),
                            _tool("odd", None)])
        opened = []

        async def fake_open(_stack, entry):
            opened.append(entry)
            return session
        with mock.patch.object(server, "_open", fake_open):
            tools, schemas, problems = await server._start(
                contextlib.AsyncExitStack(), _MANIFEST, ["fetch", "site"], {})
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0]["command"], "uvx")
        self.assertEqual(tools, {"fetch__get": (session, "get")})
        self.assertEqual(schemas, [{"type": "function", "function": {
            "name": "fetch__get", "description": "get it",
            "parameters": {"type": "object"}}}])
        self.assertEqual(problems, ["site: did not start: ValueError: TOKEN "
                                    "is not set in stack/.env"])

    # A server set to offer_all_tools offers tools that are not marked
    # read-only, whether marked as writing or not marked at all.
    async def test_offer_all_tools_offers_unmarked_and_writing_tools(self):
        session = _Session([_tool("put", False), _tool("odd", None)])

        async def fake_open(_stack, _entry):
            return session
        manifest = dict(_MANIFEST, servers=dict(
            _MANIFEST["servers"],
            fetch={"command": "uvx", "offer_all_tools": True}))
        with mock.patch.object(server, "_open", fake_open):
            tools, _, _ = await server._start(
                contextlib.AsyncExitStack(), manifest, ["fetch"], {})
        self.assertEqual(sorted(tools), ["fetch__odd", "fetch__put"])

    # validate() rejects these values first; _start still keeps the
    # read-only rule for a manifest that skipped it.
    async def test_offer_all_tools_other_than_true_offers_read_only_ones(self):
        session = _Session([_tool("get", True), _tool("put", False)])

        async def fake_open(_stack, _entry):
            return session
        for value in (False, "false", 1):
            manifest = dict(_MANIFEST, servers=dict(
                _MANIFEST["servers"],
                fetch={"command": "uvx", "offer_all_tools": value}))
            with (self.subTest(value=value),
                  mock.patch.object(server, "_open", fake_open)):
                tools, _, _ = await server._start(
                    contextlib.AsyncExitStack(), manifest, ["fetch"], {})
                self.assertEqual(list(tools), ["fetch__get"])

    async def test_started_servers_close_with_the_stack_failed_ones_at_once(
            self):
        closed = []
        sessions = {"uvx": _Session([_tool("get", True)]),
                    "npx": _Session(list_error=OSError("no list")),
                    "pad": _Session([_tool("put", False)])}

        async def fake_open(own, entry):
            async def close():
                closed.append(entry["command"])
                if entry["command"] in ("pad", "uvx"):
                    raise OSError("stuck")
            own.push_async_callback(close)
            return sessions[entry["command"]]
        manifest = dict(_MANIFEST, servers=dict(
            _MANIFEST["servers"], site={"command": "npx"},
            pad={"command": "pad"}))
        with mock.patch.object(server, "_open", fake_open):
            async with contextlib.AsyncExitStack() as stack:
                tools, _, problems = await server._start(
                    stack, manifest, ["fetch", "site", "pad"], {})
                # pad offers no tool, so it closes at once too.
                self.assertEqual(closed, ["npx", "pad"])
        self.assertEqual(closed, ["npx", "pad", "uvx"])
        # Closing the stack adds the kept server's failure to problems.
        self.assertEqual(list(tools), ["fetch__get"])
        self.assertEqual(problems, ["site: did not start: OSError: no list",
                                    "pad: did not close: OSError: stuck",
                                    "fetch: did not close: OSError: stuck"])

    async def test_a_tool_without_a_description_gets_an_empty_one(self):
        tool = _tool("get", True)
        tool.description = None

        async def fake_open(_stack, _entry):
            return _Session([tool])
        with mock.patch.object(server, "_open", fake_open):
            _, schemas, _ = await server._start(
                contextlib.AsyncExitStack(), _MANIFEST, ["fetch"], {})
        self.assertEqual(len(schemas), 1)
        self.assertEqual(schemas[0]["function"]["description"], "")

    async def test_servers_past_the_startup_budget_are_not_started(self):
        opened = []

        async def slow_open(_stack, entry):
            opened.append(entry["command"])
            await asyncio.sleep(5)
        with (mock.patch.object(server, "_open", slow_open),
              mock.patch.object(server, "_STARTUP_TIMEOUT", 0.05)):
            tools, _, problems = await server._start(
                contextlib.AsyncExitStack(), _MANIFEST, ["fetch", "site"],
                {"TOKEN": "t"})
        self.assertEqual((tools, opened), ({}, ["uvx"]))
        self.assertEqual(problems, [
            "fetch: did not start: TimeoutError: ",
            "site: did not start: the 0.05s for starting servers ran out"])

    async def test_a_server_that_hangs_times_out_alone(self):
        async def slow_open(_stack, _entry):
            await asyncio.sleep(5)
        with (mock.patch.object(server, "_open", slow_open),
              mock.patch.object(server, "_START_TIMEOUT", 0.01)):
            tools, _, problems = await server._start(
                contextlib.AsyncExitStack(), _MANIFEST, ["fetch"], {})
        self.assertEqual(tools, {})
        self.assertEqual(problems, ["fetch: did not start: TimeoutError: "])


class CallTest(unittest.IsolatedAsyncioTestCase):

    async def call(self, session, name="s__t", arguments='{"q": 1}'):
        return await server._call(
            {"s__t": (session, "t")},
            {"function": {"name": name, "arguments": arguments}})

    async def test_result_text_is_returned_and_long_text_cut(self):
        session = _Session(result=CallToolResult(content=[
            TextContent(type="text", text="a" * server._MAX_RESULT),
            TextContent(type="text", text="b")]))
        text = await self.call(session)
        self.assertEqual(session.calls, [("t", {"q": 1},
                                          server._TOOL_TIMEOUT)])
        self.assertEqual(text, "a" * server._MAX_RESULT + "\n... (cut)")

    async def test_text_at_the_limit_is_whole_and_other_parts_skipped(self):
        session = _Session(result=CallToolResult(content=[
            ImageContent(type="image", data="", mimeType="image/png"),
            TextContent(type="text", text="a" * server._MAX_RESULT)]))
        self.assertEqual(await self.call(session), "a" * server._MAX_RESULT)

    async def test_failures_reach_gemini_as_text(self):
        failed = CallToolResult(content=[TextContent(type="text",
                                                     text="no such page")],
                                isError=True)
        cases = (
            (_Session(), "s__x", "{}", "error: there is no tool s__x"),
            (_Session(), "s__t", "{bad", "error: JSONDecodeError: "),
            (_Session(result=OSError("gone")), "s__t", "{}",
             "error: OSError: gone"),
            (_Session(result=failed), "s__t", "{}", "error: no such page"),
            (_Session(result=CallToolResult(content=[])), "s__t", "",
             "(no text in the result)"),
        )
        for session, name, arguments, expected in cases:
            with self.subTest(expected=expected):
                text = await self.call(session, name, arguments)
                self.assertTrue(text.startswith(expected), text)


class ConverseTest(unittest.IsolatedAsyncioTestCase):

    def patch_post(self, replies):
        """Patch _post to give replies in turn; return the bodies sent."""
        bodies = []

        async def fake_post(body, key):
            self.assertEqual(key, "k")
            bodies.append(json.loads(json.dumps(body)))
            return replies[len(bodies) - 1]
        patcher = mock.patch.object(server, "_post", fake_post)
        patcher.start()
        self.addCleanup(patcher.stop)
        return bodies

    async def test_runs_tool_calls_and_returns_the_answer(self):
        session = _Session(result=CallToolResult(content=[
            TextContent(type="text", text="42")]))
        first = _reply(calls=[("c1", "s__t", '{"q": 1}')])
        bodies = self.patch_post([first, _reply("It is 42.")])
        answer, calls = await server._converse(
            "ask", {"s__t": (session, "t")}, ["schema"], "k")
        self.assertEqual((answer, calls), ("It is 42.", ["s__t"]))
        self.assertEqual(len(bodies), 2)
        self.assertEqual(len(bodies[0]["messages"]), 2)
        self.assertEqual(bodies[0]["model"], server._MODEL)
        self.assertEqual(bodies[0]["tools"], ["schema"])
        self.assertEqual(bodies[0]["messages"][0]["content"], server._SYSTEM)
        # The assistant's message goes back whole, signature included.
        self.assertEqual(bodies[1]["messages"][2:], [
            first,
            {"role": "tool", "tool_call_id": "c1", "content": "42"}])

    async def test_no_tools_are_offered_when_there_are_none(self):
        bodies = self.patch_post([_reply("hi")])
        await server._converse("ask", {}, [], "k")
        self.assertEqual(len(bodies), 1)
        self.assertNotIn("tools", bodies[0])

    async def test_the_last_turn_offers_no_tools(self):
        loop = _reply(calls=[("c", "s__x", "{}")])
        bodies = self.patch_post([loop, loop, _reply("done")])
        with mock.patch.object(server, "_MAX_TURNS", 3):
            answer, calls = await server._converse("ask", {}, ["s"], "k")
        self.assertEqual((answer, calls), ("done", ["s__x", "s__x"]))
        self.assertEqual(["tools" in body for body in bodies],
                         [True, True, False])

    async def test_an_empty_answer_raises(self):
        for content in ("  ", None):
            self.patch_post([_reply(content)])
            with (self.subTest(content=content),
                  self.assertRaisesRegex(ToolError, "no answer")):
                await server._converse("ask", {}, [], "k")


class PostTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.clients = []

    def answer_with(self, handler):
        """Route _post's requests to handler(request) -> Response.

        Each client's keyword arguments are appended to self.clients.
        """
        self.clients.clear()

        def client(**kwargs):
            self.clients.append(kwargs)
            return _ASYNC_CLIENT(transport=httpx2.MockTransport(handler),
                                 **kwargs)
        patcher = mock.patch.object(server.httpx2, "AsyncClient", client)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_posts_the_body_with_the_key_and_returns_the_message(self):
        sent = []

        def handler(request):
            sent.append(request)
            return httpx2.Response(200, json={"choices": [{"message": {
                "content": "hi"}}]})
        self.answer_with(handler)
        self.assertEqual(await server._post({"m": 1}, "k"), {"content": "hi"})
        self.assertEqual(self.clients, [{"timeout": server._REQUEST_TIMEOUT}])
        self.assertEqual(len(sent), 1)
        self.assertEqual(str(sent[0].url), "http://proxy/v1/chat/completions")
        self.assertEqual(sent[0].headers["Authorization"], "Bearer k")
        self.assertEqual(json.loads(sent[0].content), {"m": 1})

    async def test_a_rate_limit_raises_with_the_hint(self):
        self.answer_with(lambda _request: httpx2.Response(429, text="quota"))
        with self.assertRaises(ToolError) as raised:
            await server._post({}, "k")
        self.assertIn("answered 429: quota", str(raised.exception))
        self.assertIn(server._RATE_LIMITED_HINT, str(raised.exception))

    async def test_other_failures_raise_without_the_hint(self):
        def unreachable(error):
            def handler(request):
                raise error("down", request=request)
            return handler
        cases = (
            (lambda _request: httpx2.Response(500, text="x"),
             "answered 500: x"),
            (unreachable(httpx2.ConnectError), "cannot reach cli-proxy-api"),
            (unreachable(httpx2.ReadTimeout), "ReadTimeout: down"),
            (lambda _request: httpx2.Response(200, text="<html>"),
             "sent no message: <html>"),
            (lambda _request: httpx2.Response(200, json={"choices": []}),
             "sent no message"),
            (lambda _request: httpx2.Response(200, text="null"),
             "sent no message: null"),
            (lambda _request: httpx2.Response(200, json={"choices": [
                {"message": None}]}), "sent no message"),
            (lambda _request: httpx2.Response(200, json={"choices": [
                {"message": "hi"}]}), "sent no message"),
        )
        for handler, expected in cases:
            self.answer_with(handler)
            with (self.subTest(expected=expected),
                  self.assertRaises(ToolError) as raised):
                await server._post({}, "k")
            self.assertIn(expected, str(raised.exception))
            self.assertNotIn(server._RATE_LIMITED_HINT, str(raised.exception))

    async def test_a_long_error_reply_is_cut(self):
        long_body = "x" * 3 * server._MAX_DETAIL
        self.answer_with(
            lambda _request: httpx2.Response(500, text=long_body))
        with self.assertRaises(ToolError) as raised:
            await server._post({}, "k")
        self.assertIn("x" * server._MAX_DETAIL, str(raised.exception))
        self.assertNotIn("x" * (server._MAX_DETAIL + 1), str(raised.exception))


class AskGeminiTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.lock = pathlib.Path(scratch.name) / "lock"
        for name, value in (("_LOCK_FILE", self.lock),
                            ("_LOCK_WAIT", 0)):
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.secrets = {"CLI_PROXY_API_KEY": "k"}
        self.lock_free_at_start = None  # fake_start sets it
        for name, function in (
                ("load_manifest", lambda: _MANIFEST),
                ("env_secrets", lambda: self.secrets)):
            patcher = mock.patch.object(server.mcp_sync, name, function)
            patcher.start()
            self.addCleanup(patcher.stop)

    def patch_run(self, converse, problems=("site: did not start: x",)):
        async def fake_start(stack, _manifest, names, _secrets):
            self.assertEqual(names, ["fetch", "site"])
            self.lock_free_at_start = self.lock_is_free()
            listed = list(problems)
            # As _start's _close does for a server that fails to close.
            stack.callback(listed.append, "fetch: did not close: x")
            return {}, [], listed
        for name, function in (("_start", fake_start),
                               ("_converse", converse)):
            patcher = mock.patch.object(server, name, function)
            patcher.start()
            self.addCleanup(patcher.stop)

    def lock_is_free(self):
        with open(self.lock, "a") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    async def test_returns_the_answer_calls_and_server_problems(self):
        async def converse(task, _tools, _schemas, key):
            self.assertEqual((task, key), ("ask", "k"))
            self.assertFalse(self.lock_is_free())
            return "answer", ["fetch__get"]
        self.patch_run(converse)
        self.assertEqual(await server.ask_gemini("ask", ["web"]), (
            "answer\n\n--- tool calls (1) ---\nfetch__get\n\n"
            "--- server problems ---\nsite: did not start: x\n"
            "fetch: did not close: x"))
        self.assertTrue(self.lock_is_free())
        # Servers start before the lock is taken.
        self.assertTrue(self.lock_free_at_start)

    async def test_a_task_of_the_longest_length_runs(self):
        async def converse(task, *_args):
            return f"{len(task)}", []
        self.patch_run(converse, problems=())
        answer = await server.ask_gemini("x" * server._MAX_TASK, ["web"])
        self.assertTrue(answer.startswith(f"{server._MAX_TASK}\n"))

    async def test_no_problems_leave_out_their_heading(self):
        async def converse(*_args):
            return "answer", []
        self.patch_run(converse, problems=())
        with mock.patch.object(server, "_start", self.start_quietly):
            self.assertEqual(await server.ask_gemini("ask", ["web"]),
                             "answer\n\n--- tool calls (0) ---")

    async def start_quietly(self, _stack, _manifest, _names, _secrets):
        return {}, [], []

    async def test_bad_input_or_no_key_is_rejected_before_starting(self):
        # A start or a turn raises TypeError, which fails the test.
        for name in ("_start", "_converse"):
            patcher = mock.patch.object(server, name, None)
            patcher.start()
            self.addCleanup(patcher.stop)
        cases = (("", ["web"], "task must be"),
                 ("  ", ["web"], "task must be"),
                 ("x" * (server._MAX_TASK + 1), [], "task must be"),
                 ("ask", ["ops"], "unknown groups"))
        for task, groups, expected in cases:
            with (self.subTest(expected=expected),
                  self.assertRaisesRegex(ToolError, expected)):
                await server.ask_gemini(task, groups)
        self.secrets = {}
        with self.assertRaisesRegex(ToolError, "CLI_PROXY_API_KEY"):
            await server.ask_gemini("ask", [])

    async def test_a_run_over_the_timeout_raises(self):
        async def converse(*_args):
            await asyncio.sleep(5)
        self.patch_run(converse)
        with (mock.patch.object(server, "_TIMEOUT", 0.01),
              self.assertRaisesRegex(ToolError, "took over")):
            await server.ask_gemini("ask", ["web"])

    async def test_the_lock_is_retried_until_it_is_free(self):
        held = open(self.lock, "a")  # noqa: SIM115
        fcntl.flock(held, fcntl.LOCK_EX)
        waits = []
        sleep = asyncio.sleep

        async def release(seconds):
            waits.append(seconds)
            held.close()  # the other run ends
            await sleep(0)
        with (mock.patch.object(server, "_LOCK_WAIT", 60),
              mock.patch.object(server.asyncio, "sleep", release)):
            handle = await server._lock()
        handle.close()
        self.assertEqual(waits, [2])

    async def test_ask_gemini_is_marked_open_world(self):
        (tool,) = await server.mcp.list_tools()
        self.assertIs(tool.annotations.open_world_hint, True)

    # Clients that weigh hints must not take ask_gemini for read-only,
    # since office and minecraft can act through it.
    async def test_ask_gemini_is_marked_as_one_that_may_act(self):
        (tool,) = await server.mcp.list_tools()
        self.assertIs(tool.annotations.read_only_hint, False)
        self.assertIs(tool.annotations.destructive_hint, True)

    async def test_a_held_lock_raises_after_the_wait(self):
        self.patch_run(None)
        with open(self.lock, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ToolError, "still going"):
                await server.ask_gemini("ask", ["web"])


if __name__ == "__main__":
    unittest.main()
