"""Tests for server.py: a real browser, a stand-in for BlueMap's page.

Run inside the image, which has its dependencies (from stack/):
  docker run --rm --init -e HOME=/tmp -v "$PWD/minecraft-map-mcp:/app:ro" \
      -w /app stack-minecraft-map-mcp python -m unittest test_server
"""
# The host's pylint does not see that a decorator uses the function.
# pylint: disable=unused-variable

# The tests check the module's private helpers directly.
# pylint: disable=protected-access

import asyncio
import base64
import http.server
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import mcp  # pylint: disable=import-error
from mcp.server.mcpserver import MCPServer  # pylint: disable=import-error
from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)

import server

# What server.py uses of BlueMap 5.30, by the same names. The part of the
# map that ?part= names is busy, as ?sign= says, on the first check and,
# after two quiet ones, on the fourth. The "picture" is the page's state.
_PAGE = b"""<script>
const asked = new URLSearchParams(location.search);
let checks = 0;
const part = name => without(asked.get("gone"), {
  busy(sign) {
    return asked.get("part") === name && asked.get("sign") === sign
        && [1, 4].includes(checks);
  },
  get currentlyLoading() { return this.busy("loading") ? 1 : 0; },
  get loadTimeout() { return this.busy("queued") ? 7 : null; },
  get tiles() { return {size: this.busy("empty") ? 0 : 5}; },
});
function without(field, part) { delete part[field]; return part; }
const map = {
  get hiresTileManager() { checks += viewer.updated ? 1 : 0; return hires; },
  lowresTileManager: [part("lowres 1"), part("lowres 2")],
};
const hires = part("hires");
const viewer = {
  data: without(asked.get("gone"), {loadedHiresViewDistance: 100}),
  updateLoadedMapArea() { this.updated = this.data.loadedHiresViewDistance; },
  renderer: {domElement: {toDataURL: (type, quality) =>
      "data:image/jpeg;base64," + btoa(JSON.stringify({
        checks, type, quality, detail: viewer.updated, hash: location.hash,
        size: [innerWidth, innerHeight]}))}},
};
window.bluemap = {mapViewer: viewer};
// The map comes after the page, as in BlueMap.
if (!asked.has("no-map")) setTimeout(() => { viewer.map = map; }, 100);
</script>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # pylint: disable=invalid-name
        """Note the address and answer every one with _PAGE."""
        self.server.asked.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(_PAGE)

    def log_message(self, *args):  # pylint: disable=arguments-differ
        """Keep the test output clean."""


class DrawTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        web.asked = cls.asked = []
        cls.addClassCleanup(web.server_close)
        cls.addClassCleanup(web.shutdown)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{web.server_port}/"

    async def test_draws_the_asked_view_with_detail_for_the_city(self):
        with mock.patch.object(server, "_BLUEMAP", self.url):
            address = server._address(-40, 92, 300, "angled")
        state = json.loads(await server._draw(address))
        self.assertEqual(state["hash"],
                         "#world:-40:68:92:195:0:0.8:0:0:perspective")
        self.assertEqual(state["size"], [1920, 1080])
        self.assertEqual(state["detail"], 200)
        self.assertEqual((state["type"], state["quality"]),
                         ("image/jpeg", 0.85))

    async def test_waits_until_no_part_has_loaded_for_four_checks(self):
        cases = [("hires", "loading"), ("hires", "queued"),
                 ("hires", "empty"), ("lowres 2", "loading")]
        states = await asyncio.gather(*(
            server._draw(f"{self.url}?part={part}&sign={sign}#world")
            for part, sign in cases))
        for case, state in zip(cases, states):
            with self.subTest(case=case):
                self.assertEqual(json.loads(state)["checks"], 8)

    async def test_says_so_when_bluemap_has_renamed_a_field(self):
        for field in ("loadedHiresViewDistance", "currentlyLoading",
                      "loadTimeout"):
            with self.subTest(field=field), \
                    self.assertRaisesRegex(ToolError, "this version of Blue"):
                await server._draw(f"{self.url}?gone={field}#world")

    async def test_says_so_when_the_map_does_not_load(self):
        with mock.patch.object(server, "_TIMEOUT_S", 4), \
                self.assertRaisesRegex(ToolError, "did not draw.*Timeout"):
            await server._draw(self.url + "?no-map#world")
        self.assertIn("/?no-map", self.asked)

    async def test_gives_up_on_a_page_that_hangs(self):
        hang = "() => fetch('/hung').then(() => new Promise(() => {}))"
        with mock.patch.object(server, "_TIMEOUT_S", 4), \
                mock.patch.object(server, "_PICTURE", hang), \
                self.assertRaisesRegex(ToolError, "did not draw.*Timeout"):
            await server._draw(self.url + "#world")
        self.assertIn("/hung", self.asked)

    async def test_says_so_when_bluemap_is_off(self):
        with socket.create_server(("127.0.0.1", 0)) as closed_soon:
            port = closed_soon.getsockname()[1]
        with self.assertRaisesRegex(ToolError, "did not draw.*REFUSED"):
            await server._draw(f"http://127.0.0.1:{port}/#world")

    async def test_says_so_when_the_browser_does_not_start(self):
        with mock.patch.dict(os.environ, PLAYWRIGHT_BROWSERS_PATH="/none"), \
                self.assertRaisesRegex(ToolError, "did not draw.*Executable"):
            await server._draw(self.url + "#world")


class AddressTest(unittest.TestCase):
    def test_top_looks_straight_down(self):
        self.assertEqual(
            server._address(5, -6, 60, "top"),
            "http://minecraft-java:8100/#world:5:68:-6:39:0:0:0:1:flat")


class ToolTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)
        office = MCPServer("office")

        @office.tool()
        def share_file(path: str) -> str:
            return f"Link: https://cloud/{Path(path).name}"

        self.drawing = 0
        self.addresses = []
        for name, value in (("_OUT_DIR", self.out), ("_OFFICE", office),
                            ("_draw", self._draw)):
            patch = mock.patch.object(server, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    async def _draw(self, address):
        self.drawing += 1
        self.assertEqual(self.drawing, 1, "two browsers at a time")
        await asyncio.sleep(0.01)
        self.drawing -= 1
        self.addresses.append(address)
        return b"jpeg"

    async def _call(self, **arguments):
        async with mcp.Client(server.server) as client:
            return await client.call_tool("take_map_picture", arguments)

    def _assert_picture(self, reply):
        """Check that a reply holds the one saved picture; return its path."""
        self.assertFalse(reply.is_error)
        self.assertEqual(len(reply.content), 2)
        self.assertEqual(base64.b64decode(reply.content[1].data), b"jpeg")
        self.assertEqual(reply.content[1].mime_type, "image/jpeg")
        path, = self.out.iterdir()
        self.assertEqual(path.read_bytes(), b"jpeg")
        return path

    async def test_saves_shares_and_returns_the_picture(self):
        reply = await self._call(x=1, z=2, blocks=60, view="top")
        path = self._assert_picture(reply)
        self.assertEqual(
            reply.content[0].text,
            f"Saved: {path}\nLink: https://cloud/{path.name}")
        self.assertEqual(self.addresses, [server._address(1, 2, 60, "top")])

    async def test_shows_the_city_unless_asked_otherwise(self):
        await self._call()
        self.assertEqual(self.addresses,
                         [server._address(-40, 92, 300, "angled")])

    async def test_keeps_the_picture_when_office_mcp_is_off(self):
        with mock.patch.object(server, "_OFFICE", "http://127.0.0.1:1/mcp"):
            reply = await self._call()
        self._assert_picture(reply)
        self.assertRegex(reply.content[0].text,
                         r"Saved: .*\nLink: none \(office-mcp failed")

    async def test_keeps_the_picture_when_office_mcp_refuses_it(self):
        office = MCPServer("office")

        @office.tool()
        def share_file(path: str) -> str:
            raise ToolError(f"no such file: {path}")

        with mock.patch.object(server, "_OFFICE", office):
            reply = await self._call()
        self._assert_picture(reply)
        self.assertRegex(reply.content[0].text,
                         r"\nLink: none \(.*no such file: /")

    async def test_keeps_the_picture_when_office_mcp_hangs(self):
        office = MCPServer("office")

        @office.tool()
        async def share_file(path: str) -> str:
            await asyncio.sleep(30)
            return path

        with mock.patch.object(server, "_OFFICE", office), \
                mock.patch.object(server, "_TIMEOUT_S", 0.2):
            reply = await self._call()
        self._assert_picture(reply)
        self.assertRegex(reply.content[0].text, r"\nLink: none \(.*Timeout")

    async def test_refuses_a_span_bluemap_cannot_show_well(self):
        for blocks, refused in ((29, True), (30, False), (1500, False),
                                (1501, True)):
            with self.subTest(blocks=blocks):
                reply = await self._call(blocks=blocks)
                self.assertEqual(reply.is_error, refused)

    async def test_draws_one_picture_at_a_time(self):
        replies = await asyncio.gather(self._call(), self._call())
        self.assertEqual([reply.is_error for reply in replies],
                         [False, False])
        self.assertEqual(len(list(self.out.iterdir())), 2)


if __name__ == "__main__":
    unittest.main()
