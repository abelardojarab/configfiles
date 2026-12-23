"""Tests for emacs-mcp's HTTP front; a stand-in plays Emacs.

Run from stack/emacs-mcp:
  uv run --no-project --python 3.12 --with fastmcp==4.2.11 \
      --with uvicorn==0.58.0 --with pyyaml==6.0.3 python -m unittest test_server
"""

# The tests check the module's private helpers directly.
# pylint: disable=protected-access

import asyncio
import json
import pathlib
import socket
import socketserver
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

import fastmcp  # pylint: disable=import-error
import uvicorn  # pylint: disable=import-error

import server


class _Emacs(socketserver.StreamRequestHandler):
    """Answers as the server in Emacs does, one JSON message to a line."""

    def handle(self):
        with self.server.state:
            self.server.opened += 1
            self.server.active += 1
        try:
            self._answer()
        finally:
            with self.server.state:
                self.server.active -= 1
                self.server.state.notify_all()

    def _answer(self):
        for line in self.rfile:
            message = json.loads(line)
            if "id" not in message:
                continue
            result = self._result(message["method"], message.get("params"))
            if result is None:
                return
            self.wfile.write(json.dumps({
                "jsonrpc": "2.0", "id": message["id"],
                "result": result}).encode() + b"\n")

    def _result(self, method, params):
        """Return the result for a request, or None to never answer it."""
        if method == "initialize":
            return {"protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "mcp-server", "version": "0.7.0"}}
        if method == "tools/list":
            return {"tools": [{"name": "eval-elisp", "inputSchema": {
                "type": "object",
                "properties": {"expression": {"type": "string"}},
                "required": ["expression"]}}]}
        if params["arguments"]["expression"] == "(while t)":
            self.server.release.wait(20)
            return None
        return {"content": [{"type": "text",
                             "text": params["arguments"]["expression"]}]}


class ServerTest(unittest.TestCase):
    """Calls the server over HTTP, as the clients do."""

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.socket = pathlib.Path(folder.name) / "emacs.sock"
        app = server._server("secret", cls.socket, 2)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        cls.url = f"http://127.0.0.1:{port}/mcp"
        web = uvicorn.Server(uvicorn.Config(app.http_app(), port=port,
                                            log_level="error"))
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

    def _emacs(self):
        """Start a stand-in for Emacs; return it and what stops it."""
        self.socket.unlink(missing_ok=True)
        emacs = socketserver.ThreadingUnixStreamServer(
            str(self.socket), _Emacs)
        emacs.daemon_threads = True
        emacs.release = threading.Event()
        emacs.state = threading.Condition()
        emacs.opened = emacs.active = 0
        threading.Thread(target=emacs.serve_forever, daemon=True).start()

        def stop():
            emacs.release.set()
            emacs.shutdown()
            emacs.server_close()
        return emacs, stop

    def _eval(self, expression):
        """Return the text that eval-elisp answers with."""
        async def run():
            async with fastmcp.Client(self.url, auth="secret") as client:
                reply = await client.call_tool("eval-elisp",
                                               {"expression": expression})
                return reply.content[0].text
        return asyncio.run(run())

    def test_passes_a_call_on_also_after_emacs_restarts(self):
        for expression in ("(+ 1 2)", '"a\u00f1b"'):
            _, stop = self._emacs()
            try:
                self.assertEqual(self._eval(expression), expression)
            finally:
                stop()

    def test_leaves_no_connection_open(self):
        emacs, stop = self._emacs()
        self.addCleanup(stop)
        self._eval("(+ 1 2)")
        with emacs.state:
            self.assertGreater(emacs.opened, 0)
            self.assertTrue(emacs.state.wait_for(
                lambda: emacs.active == 0, timeout=5))

    def test_says_that_emacs_is_down(self):
        self.socket.unlink(missing_ok=True)

        async def run():
            # Connecting works; only what needs Emacs fails.
            async with fastmcp.Client(self.url, auth="secret") as client:
                for ask in (client.list_tools(), client.call_tool(
                        "eval-elisp", {"expression": "(+ 1 2)"})):
                    with self.assertRaisesRegex(Exception,
                                                "Emacs is not running"):
                        await ask
        asyncio.run(run())

    def test_a_full_queue_does_not_count_as_down(self):
        self.socket.unlink(missing_ok=True)
        with socket.socket(socket.AF_UNIX) as emacs, \
                socket.socket(socket.AF_UNIX) as waiting:
            emacs.bind(str(self.socket))
            emacs.listen(0)
            waiting.connect(str(self.socket))
            passed_on = []

            async def call_next(context):
                passed_on.append(context.method)
            # In a thread, as a connect that waits would hang the test.
            thread = threading.Thread(target=lambda: asyncio.run(
                server._Running(self.socket).on_request(
                    mock.Mock(method="tools/call"), call_next)), daemon=True)
            thread.start()
            thread.join(5)
            self.assertEqual(passed_on, ["tools/call"])

    def test_gives_up_on_a_call_that_hangs_emacs(self):
        self.addCleanup(self._emacs()[1])
        start = time.monotonic()
        with self.assertRaisesRegex(Exception, "timed out"):
            self._eval("(while t)")
        self.assertLess(time.monotonic() - start, 10)

    def test_a_request_without_the_token_is_refused(self):
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            request = urllib.request.Request(self.url, b"{}", headers)
            with self.subTest(headers=headers), \
                    self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request, timeout=10)
            with caught.exception as reply:
                self.assertEqual(reply.code, 401)

    def test_will_not_start_without_a_token(self):
        for token in (None, ""):
            with self.subTest(token=token), self.assertRaises(ValueError):
                server._server(token, self.socket, 2)


if __name__ == "__main__":
    unittest.main()
