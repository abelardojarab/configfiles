"""Tests for server.py: a real browser, stand-ins for BlueMap and others.

Run inside the image, which has its dependencies (from stack/):
  docker run --rm --init -e HOME=/tmp -v "$PWD/minecraft-map-mcp:/app:ro" \
      -w /app stack-minecraft-map-mcp python -m unittest
"""
# The host's pylint does not see that a decorator uses the function.
# pylint: disable=unused-variable

# The tests check the module's private helpers directly.
# pylint: disable=protected-access

import asyncio
import base64
import http.server
import io
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import mcp  # pylint: disable=import-error
import numpy
import PIL.Image  # pylint: disable=import-error
from mcp.server.mcpserver import Image  # pylint: disable=import-error
from mcp.server.mcpserver import MCPServer  # pylint: disable=import-error
from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)

import blockmap
import fake_bot
import fake_game
import places
import placing
import server
import test_bedrock
import world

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


def _jpeg(noise, height=1080):
    """Return a JPEG 1920 wide; noise, 0 to 255, makes its file larger."""
    pixels = numpy.random.default_rng(0).integers(
        0, noise + 1, (height, 1920, 3), numpy.uint8)
    file = io.BytesIO()
    PIL.Image.fromarray(pixels).save(file, "jpeg", quality=85)
    return file.getvalue()


_JPEG = _jpeg(0)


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


class SmallCopyTest(unittest.TestCase):
    def test_shrinks_only_until_the_copy_fits(self):
        # Black is far under the limit. Noise 360 high is just over it at
        # 1280 wide, with 150,448, and 1080 high also at 1024 wide.
        for noise, height, size in ((0, 1080, (1280, 720)),
                                    (0, 960, (1280, 640)),
                                    (255, 360, (1024, 192)),
                                    (255, 1080, (819, 461))):
            with self.subTest(noise=noise, height=height):
                copy = server._small_copy(_jpeg(noise, height))
                image = PIL.Image.open(io.BytesIO(copy))
                self.assertEqual((image.format, image.size), ("JPEG", size))
                self.assertLessEqual(len(base64.b64encode(copy)), 150_000)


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
        return _JPEG

    async def _call(self, **arguments):
        async with mcp.Client(server.server) as client:
            return await client.call_tool("take_map_picture", arguments)

    def _assert_picture(self, reply):
        """Check for one saved picture and its small copy; return its path."""
        self.assertFalse(reply.is_error)
        self.assertEqual(len(reply.content), 2)
        self.assertEqual(base64.b64decode(reply.content[1].data),
                         server._small_copy(_JPEG))
        self.assertEqual(reply.content[1].mime_type, "image/jpeg")
        path, = self.out.iterdir()
        self.assertEqual(path.read_bytes(), _JPEG)
        return path

    async def test_saves_and_shares_the_picture_and_returns_a_small_copy(self):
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


class ExportTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.models = Path(folder.name)
        printer = MCPServer("print")

        @printer.tool()
        def preview_model(path: str) -> list:
            size = Path(path).stat().st_size
            return [f"3D view of {size} bytes",
                    Image(data=b"png", format="png")]

        self.areas = []
        self.place = None
        for owner, name, value in (
                (server, "_MODELS", self.models), (server, "_PRINT", printer),
                (world, "read", self._read), (places, "find", self._find)):
            patch = mock.patch.object(owner, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def _read(self, folder, *area):
        """Stand in for world.read: ground at y 60 with a tower to y 69."""
        self.areas.append((folder, *area))
        kinds = numpy.zeros((*area[2:], world.HEIGHT), numpy.uint8)
        kinds[:, :, :60 - world.BOTTOM + 1] = 1
        kinds[4:7, 4:7, :69 - world.BOTTOM + 1] = 1
        return kinds

    def _find(self, folder, query):
        """Stand in for places.find."""
        self.assertEqual(folder, Path("/ai-bots"))
        if query == "nowhere":
            raise places.PlaceError("no place is called 'nowhere'")
        return "old barn", self.place

    async def _call(self, **arguments):
        async with mcp.Client(server.server) as client:
            return await client.call_tool("export_model", arguments)

    async def test_saves_the_model_and_returns_its_preview(self):
        reply = await self._call(x=100, z=-50, width=10, depth=20, size_mm=40)
        self.assertFalse(reply.is_error)
        self.assertEqual(self.areas, [(Path("/region"), 95, -60, 10, 20)])
        path, = self.models.iterdir()
        summary, preview, picture = reply.content
        self.assertEqual(summary.text, "\n".join([
            f"Model: {path}", "Area: x 95 to 104, z -60 to -41, from y 60 up",
            "Scale: 2.00 mm per block"]))
        self.assertEqual(preview.text,
                         f"3D view of {path.stat().st_size} bytes")
        self.assertEqual(base64.b64decode(picture.data), b"png")

    async def test_finds_the_area_of_a_named_place(self):
        # _read builds its tower, 3 blocks wide, at 4 to 6 of what it is
        # asked for. That is too thin for a building, and at 64 it is one.
        tower = numpy.s_[60:70, 62:68, :69 - world.BOTTOM + 1]
        known = (7, 8, 30, 20)
        for place, built, area in (
                (places.Place(100, 61, -50), True, (93, -55, 16, 12)),
                (places.Place(100, 61, -50, known), True, (93, -55, 16, 12)),
                (places.Place(100, 61, -50, known), False, known),
                (places.Place(100, 61, -50, known, False), True, known),
                (places.Place(100, 61, -50), False, (76, -74, 48, 48))):
            def read(folder, *asked, built=built):
                kinds = self._read(folder, *asked)
                if built and asked[2:] == (129, 129):
                    kinds[tower] = 1
                return kinds

            self.place = place
            with self.subTest(place=place, built=built), \
                    mock.patch.object(world, "read", read):
                reply = await self._call(place="barn")
                self.assertFalse(reply.is_error)
                self.assertEqual(self.areas[-1][1:], area)
                self.assertRegex(reply.content[0].text,
                                 r"Model: .*/minecraft-old-barn-\d{8}-")

    async def test_refuses_a_place_over_the_limit(self):
        for side, refused in ((256, False), (257, True)):
            for area in ((0, 0, side, 20), (0, 0, 20, side)):
                self.place = places.Place(0, 61, 0, area, False)
                with self.subTest(area=area):
                    reply = await self._call(place="barn")
                    self.assertEqual(reply.is_error, refused)

    async def test_takes_the_asked_size_around_a_named_place(self):
        self.place = places.Place(100, 61, -50, (7, 8, 30, 20))
        for size, area in (({"width": 10}, (95, -74, 10, 48)),
                           ({"depth": 10}, (76, -55, 48, 10))):
            with self.subTest(size=size):
                await self._call(place="barn", **size)
                self.assertEqual([asked[1:] for asked in self.areas], [area])
                self.areas.clear()

    async def test_needs_a_known_place_or_a_whole_point(self):
        for arguments, reason in (
                ({}, "either a place"), ({"x": 1}, "either a place"),
                ({"z": 1}, "either a place"),
                ({"place": "barn", "x": 1, "z": 1}, "either a place"),
                ({"place": "barn", "x": 1}, "either a place"),
                ({"place": "nowhere"}, "no place is called")):
            with self.subTest(arguments=arguments):
                reply = await self._call(**arguments)
                self.assertTrue(reply.is_error)
                self.assertIn(reason, reply.content[0].text)

    async def test_lists_places(self):
        with mock.patch.object(places, "listing",
                               lambda *asked: f"{asked}"):
            async with mcp.Client(server.server) as client:
                reply = await client.call_tool("find_places",
                                               {"query": "barn"})
        self.assertEqual(reply.content[0].text,
                         f"{(Path('/ai-bots'), 'barn')}")

    async def test_starts_at_the_asked_height(self):
        reply = await self._call(x=0, z=0, bottom_y=65)
        self.assertIn("from y 65 up", reply.content[0].text)
        # The plate, then y 66 to 69 of the tower: 6 layers of 48 x 48.
        path, = self.models.iterdir()
        corners = numpy.frombuffer(path.read_bytes()[84:], numpy.uint8)
        corners = numpy.frombuffer(
            corners.reshape(-1, 50)[:, 12:48].tobytes(), "<f4")
        self.assertEqual(corners.reshape(-1, 3).max(axis=0).tolist(),
                         [120, 120, 15])

    async def test_warns_when_a_wall_would_be_too_thin_to_print(self):
        # 38.4 / 48 is a little under 0.8 in floating point.
        for size, width, warned in ((79, 100, True), (80, 100, False),
                                    (38.4, 48, False)):
            with self.subTest(size=size):
                reply = await self._call(x=0, z=0, width=width, size_mm=size)
                self.assertEqual("may not print" in reply.content[0].text,
                                 warned)

    async def test_keeps_the_model_when_there_is_no_preview(self):
        refusing, hanging = MCPServer("print"), MCPServer("print")

        @refusing.tool(name="preview_model")
        def refuse(path: str) -> list:
            raise ToolError(f"no such file: {path}")

        @hanging.tool(name="preview_model")
        async def hang(path: str) -> list:
            await asyncio.sleep(30)
            return [path]

        for printer, reason in (("http://127.0.0.1:1/mcp", "print-mcp failed"),
                                (refusing, "no such file"),
                                (hanging, "Timeout")):
            with self.subTest(reason=reason), \
                    mock.patch.object(server, "_PRINT", printer), \
                    mock.patch.object(server, "_PREVIEW_S", 1):
                reply = await self._call(x=0, z=0)
                self.assertFalse(reply.is_error)
                self.assertRegex(reply.content[1].text,
                                 rf"^Preview: none \(.*{reason}")
        self.assertEqual(len(list(self.models.iterdir())), 3)

    async def test_says_why_the_world_cannot_be_read(self):
        with mock.patch.object(world, "read", side_effect=world.WorldError(
                "nobody has explored 0, 0 yet")):
            reply = await self._call(x=0, z=0)
        self.assertTrue(reply.is_error)
        self.assertIn("nobody has explored", reply.content[0].text)

    async def test_refuses_an_area_or_size_out_of_range(self):
        for name, low, high in (("width", 1, 256), ("depth", 1, 256),
                                ("size_mm", 10, 300), ("bottom_y", -64, 319)):
            for value, refused in ((low - 1, True), (low, False),
                                   (high, False), (high + 1, True)):
                with self.subTest(name=name, value=value):
                    reply = await self._call(x=0, z=0, **{name: value})
                    self.assertEqual(reply.is_error, refused)


class DesignTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.models, game = (
            Path(folder.name) / name for name in ("models", "game"))
        for path in (self.models, game):
            path.mkdir()
        schematics = Path(folder.name) / "schem"
        schematics.mkdir()
        fake_game.write(game)
        self.schematics = schematics
        printer = MCPServer("print")

        @printer.tool()
        def preview_model(path: str) -> list:
            return [f"3D view of {Path(path).name}",
                    Image(data=b"png", format="png")]

        @printer.tool()
        def fetch_model(source: str) -> str:
            if source not in self.fetched:
                raise ToolError(f"Nextcloud has no {source} there")
            return "\n".join(f"Saved: {path}"
                             for path in self.fetched[source])

        self.fetched = {}
        self.bot = fake_bot.FakeBot(schematics, {})
        for name, value in (("_MODELS", self.models), ("_PRINT", printer),
                            ("_SCHEMATICS", schematics),
                            ("_BLUEMAP_FILES", game)):
            patch = mock.patch.object(server, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        for name, value in (("_BOT", self.bot.server), ("_WAIT_S", 0.3),
                            ("_LOAD_S", 0),
                            ("_STEP_S", 0.01), ("LOCK", asyncio.Lock())):
            patch = mock.patch.object(placing, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    async def _call(self, tool, **arguments):
        async with mcp.Client(server.server) as client:
            return await client.call_tool(tool, arguments)

    async def _design(self, *steps, **more):
        """Make a design; return its name and the text of the reply."""
        reply = await self._call("design_model", steps=steps, **{
            "name": "Fishing Boat!", **more})
        self.assertFalse(reply.is_error, reply.content[0].text)
        text = reply.content[0].text
        return text.splitlines()[0].removeprefix("Design: "), text

    async def test_saves_a_design_and_returns_its_view(self):
        steps = ["fill 3 0 5 4 2 5 stone", "setblock 3 3 5 torch"]
        reply = await self._call("design_model", name="Fishing Boat!",
                                 steps=steps)
        summary, preview, picture = reply.content
        name = summary.text.splitlines()[0].removeprefix("Design: ")
        self.assertRegex(name, r"^fishing-boat-\d{8}-\d{6}-\d{3}$")
        self.assertIn("Size: 2 east to west, 1 north to south, 4 high; lowest "
                      "northwest corner at 3 0 5\nBlocks: 6 stone, 1 torch",
                      summary.text)
        self.assertEqual(preview.text, f"3D view of {name}.glb")
        self.assertEqual(base64.b64decode(picture.data), b"png")
        self.assertEqual((self.models / f"{name}.glb").read_bytes()[:4],
                         b"glTF")
        reply = await self._call("read_design", name=name)
        self.assertEqual(reply.content[0].text.splitlines(), steps)

    async def test_names_twelve_kinds_of_block_and_counts_the_rest(self):
        kinds = ("stone", "grass", "glass", "water", "torch", "odd", "log",
                 "oak_slab", "oak_stairs", "oak_fence", "glass_pane",
                 "oak_fence_gate", "stone_wall")
        steps = [f"setblock {x} 0 0 {kind}" for x, kind in enumerate(kinds)]
        self.assertIn(" and 1 other kinds",
                      (await self._design(*steps))[1])
        self.assertNotIn("other kinds",
                         (await self._design(*steps[:12]))[1])

    async def test_a_change_goes_on_from_the_earlier_design(self):
        first, _ = await self._design("fill 0 0 0 1 0 0 stone")
        second, text = await self._design("setblock 0 0 0 glass",
                                          change=first, name="?")
        self.assertIn("Blocks: 1 stone, 1 glass", text)
        self.assertRegex(second, "^design-")
        os.utime(self.models / f"{first}.json", (1, 1))
        reply = await self._call("read_design")
        self.assertEqual(reply.content[0].text, f"{second}\n{first}")

    async def test_says_what_is_wrong(self):
        (self.models.parent / "secret.json").write_text('{"steps": ["x"]}')
        steps = ["setblock 0 0 0 stone"]
        for tool, arguments, reason in (
                ("design_model", {"name": "a", "steps": ["dig"]}, "step 1"),
                ("design_model", {"name": "a", "steps": steps,
                                  "change": "gone"}, "no design 'gone'"),
                ("design_model", {"name": "", "steps": steps}, "at least 1"),
                ("design_model", {"name": "a" * 41, "steps": steps},
                 "at most 40"),
                ("design_model", {"name": "a", "steps": [],
                                  "change": "gone"}, "at least 1"),
                ("design_model", {"name": "a", "steps": steps * 2001},
                 "at most 2000"),
                ("design_model", {"name": "a", "steps": [
                    "setblock 0 0 0 barrier"]}, "nobody sees"),
                ("read_design", {"name": "../secret"}, "no design"),
                ("print_design", {"name": "gone"}, "no design 'gone'"),
                ("print_design", {"name": "a", "size_mm": 9}, "10"),
                ("print_design", {"name": "a", "size_mm": 301}, "300")):
            with self.subTest(tool=tool, arguments=arguments):
                reply = await self._call(tool, **arguments)
                self.assertTrue(reply.is_error)
                self.assertIn(reason, reply.content[0].text)
        reply = await self._call("read_design")
        self.assertEqual(reply.content[0].text, "No designs yet")
        with mock.patch.object(server, "_BLUEMAP_FILES", self.models):
            reply = await self._call("design_model", name="a", steps=steps)
        self.assertIn("not downloaded", reply.content[0].text)

    async def test_prints_a_design_on_a_plate_at_the_asked_size(self):
        name, _ = await self._design("fill 0 0 0 9 0 4 stone",
                                     "fill 0 1 0 0 2 0 stone")
        reply = await self._call("print_design", name=name, size_mm=40)
        summary, preview, _ = reply.content
        path, = self.models.glob("*.stl")
        self.assertRegex(path.name, f"^{name}-print-")
        self.assertEqual(summary.text,
                         f"Model: {path}\nScale: 4.00 mm per block")
        self.assertEqual(preview.text, f"3D view of {path.name}")
        corners = numpy.frombuffer(path.read_bytes()[84:], numpy.uint8)
        corners = numpy.frombuffer(
            corners.reshape(-1, 50)[:, 12:48].tobytes(), "<f4")
        # The plate, a block thick, and three blocks.
        self.assertEqual(corners.reshape(-1, 3).max(axis=0).tolist(),
                         [40, 20, 16])

    async def test_warns_when_a_design_would_be_too_thin_to_print(self):
        name, _ = await self._design("fill 0 0 0 49 0 0 stone")
        for size, warned in ((39, True), (40, False)):
            with self.subTest(size=size):
                reply = await self._call("print_design", name=name,
                                         size_mm=size)
                self.assertEqual("may not print: use a larger size_mm"
                                 in reply.content[0].text, warned)

    async def test_shrinks_a_large_picture_of_a_model(self):
        file = io.BytesIO()
        PIL.Image.effect_noise((400, 900), 255).convert("RGBA").save(
            file, "png")

        printer = MCPServer("print")

        @printer.tool()
        def preview_model(path: str) -> list:
            return [path, Image(data=file.getvalue(), format="png")]

        with mock.patch.object(server, "_PRINT", printer):
            reply = await self._call("design_model", name="a",
                                     steps=["setblock 0 0 0 stone"])
        copy = reply.content[2].data
        self.assertLessEqual(len(copy), 150_000)
        width = PIL.Image.open(io.BytesIO(base64.b64decode(copy))).width
        self.assertIn(width, (400, 320, 256, 204))  # From its own width.

    async def test_shows_the_first_500_steps_of_a_long_design(self):
        steps = ["setblock 0 0 0 stone"] * 501
        name, _ = await self._design(*steps)
        reply = await self._call("read_design", name=name)
        self.assertEqual(reply.content[0].text.splitlines(),
                         steps[:500] + ["and 1 more"])

    def _structure(self, *names):
        """Have print-mcp fetch a row of blocks as My House.mcstructure."""
        path = self.models / "My House.mcstructure"
        test_bedrock.write(path, [len(names), 1, 1],
                           [(name, {}) for name in names],
                           list(range(len(names))))
        self.fetched = {path.name: [path]}
        return path

    async def _import(self, source="My House.mcstructure", **more):
        return await self._call("import_structure", source=source, **more)

    async def test_imports_a_structure_as_a_design(self):
        path = self._structure("stone", "yellow_wool", "yellow_wool")
        self.fetched["one.zip"] = [path, self.models / "readme.stl"]
        for source, name, start in (
                (path.name, "", "my-house-"), ("one.zip", "Barn", "barn-")):
            with self.subTest(source=source):
                reply = await self._import(source, name=name)
                text = reply.content[0].text
                self.assertRegex(text, f"^Design: {start}")
                self.assertRegex(text, "Left out, .*: 2 yellow_wool$")
                self.assertRegex(reply.content[1].text, f"view of {start}")

    async def test_import_cuts_a_long_name_and_tells_only_what_is_missing(
            self):
        self._structure("stone")
        reply = await self._import(name="A" * 60)
        self.assertRegex(reply.content[0].text, "^Design: a{40}-2")
        self.assertNotIn("Left out", reply.content[0].text)

    async def test_import_wants_one_structure_that_print_mcp_can_fetch(self):
        path = self._structure("stone")
        self.fetched.update({"two.zip": [path] * 2,
                             "part.stl": [self.models / "part.stl"]})
        for source, reason in (("two.zip", "holds 2 .mc"),
                               ("part.stl", "holds 0 .mc"),
                               ("gone", "has no gone there")):
            with self.subTest(source=source):
                reply = await self._import(source)
                self.assertTrue(reply.is_error)
                self.assertIn(reason, reply.content[0].text)
        with mock.patch.object(server, "_PRINT", "http://127.0.0.1:9/mcp"):
            reply = await self._import()
        self.assertTrue(reply.is_error)
        self.assertIn("print-mcp, which fetches", reply.content[0].text)

    async def test_import_says_why_nothing_comes_of_a_structure(self):
        for name, reason in (
                ("air", "the design has no blocks$"),
                ("yellow_wool", "nothing is left of it. .*: 1 yellow_wool$")):
            with self.subTest(name=name):
                self._structure(name)
                reply = await self._import()
                self.assertTrue(reply.is_error)
                self.assertRegex(reply.content[0].text, reason)
        with mock.patch.object(server, "_BLUEMAP_FILES", self.models):
            reply = await self._import()
        self.assertTrue(reply.is_error)
        self.assertRegex(reply.content[0].text, "BlueMap has not downloaded")
        self._structure("stone").write_text("x", encoding="utf-8")
        reply = await self._import()
        self.assertTrue(reply.is_error)
        self.assertIn("is not a structure", reply.content[0].text)

    async def _place(self, name, **more):
        """Place a design; return the reply's text and the placement."""
        reply = await self._call("place_design", name=name, **{
            "x": 10, "y": 64, "z": 20, **more})
        text = reply.content[0].text
        return text, text.partition(",")[0].removeprefix("Placed: ")

    async def test_places_a_design_turned_and_takes_it_out(self):
        design_name, _ = await self._design("fill 0 0 0 2 0 0 stone",
                                            "setblock 0 1 0 glass")
        self.assertEqual((await self._call("unplace_design")).content[0].text,
                         "Nothing is placed")
        text, name = await self._place(design_name, turn=90)
        self.assertRegex(name, r"^fishing-boat-\d{8}-\d{6}-\d{3}$")
        self.assertTrue(text.endswith(
            ", 4 blocks changed\nBox: x 10 to 10, y 64 to 65, z 20 to 22"))
        # The west end now lies in the north.
        self.assertEqual(self.bot.blocks[10, 65, 20], "glass")
        self.assertEqual(self.bot.blocks[10, 64, 22], "stone")
        listing = await self._call("unplace_design")
        self.assertEqual(
            listing.content[0].text,
            f"{name}: {design_name} at 10 64 20, size 1 by 2 by 3")
        reply = await self._call("unplace_design", placement=name)
        self.assertRegex(
            reply.content[0].text,
            rf"^Took out {name}, 4 blocks .*load removed-{name}-.*schem and")
        self.assertEqual(set(self.bot.blocks.values()), {"air"})
        reply = await self._call("unplace_design", placement=name)
        self.assertIn("nothing called", reply.content[0].text)

    async def test_a_refused_placement_leaves_no_trace(self):
        self.bot.blocks[10, 64, 20] = "stone_bricks"
        design_name, _ = await self._design("fill 0 0 0 2 0 0 stone")
        text, _ = await self._place(design_name)
        self.assertIn("1 stone_bricks. Nothing was changed", text)
        self.assertEqual(list(self.schematics.iterdir()), [])
        text, name = await self._place(design_name, replace_blocks=True)
        self.assertIn(", 3 blocks changed", text)
        await self._call("unplace_design", placement=name)
        self.assertEqual(self.bot.blocks[10, 64, 20], "stone_bricks")

    async def test_a_placement_that_fails_halfway_can_be_taken_out(self):
        design_name, _ = await self._design("fill 0 0 0 2 0 0 stone")
        self.bot.broken = ("//paste",)
        text, _ = await self._place(design_name)
        self.assertRegex(text, "unplace_design takes out fishing-boat-")
        self.bot.blocks[10, 64, 20] = "stone"  # As far as it came.
        name = text.split()[-1]
        reply = await self._call("unplace_design", placement=name)
        self.assertIn("did not change", reply.content[0].text)
        self.bot.broken = ()
        reply = await self._call("unplace_design", placement=name)
        self.assertRegex(reply.content[0].text, "1 blocks changed")
        self.assertEqual(self.bot.blocks[10, 64, 20], "air")

    async def test_does_one_change_at_a_time(self):
        design_name, _ = await self._design("fill 0 0 0 2 0 0 stone")
        _, name = await self._place(design_name)
        replies = await asyncio.gather(*(
            self._call("unplace_design", placement=name) for _ in range(2)))
        self.assertEqual(sorted(reply.is_error for reply in replies),
                         [False, True])
        self.assertIn("nothing called", "".join(
            reply.content[0].text for reply in replies))

    async def test_a_copy_of_another_place_leaves_no_trace(self):
        self.bot.corners["//pos2"] = (10, 64, 20)
        self.bot.broken = ("//pos2",)
        design_name, _ = await self._design("fill 0 0 0 2 0 0 stone")
        text, _ = await self._place(design_name)
        self.assertRegex(text, "nothing was changed$")
        self.assertEqual(list(self.schematics.iterdir()), [])

    async def test_takes_out_the_last_of_two_that_overlap_first(self):
        design_name, _ = await self._design("fill 0 0 0 2 0 0 stone")
        _, first = await self._place(design_name)
        await self._place(design_name, x=13)
        _, over = await self._place(design_name, y=63, x=12, turn=270)
        self.assertFalse(server._overlaps(
            *(server._placements()[name] for name in (first, over))))
        _, over = await self._place(design_name, x=12, replace_blocks=True)
        reply = await self._call("unplace_design", placement=first)
        self.assertIn(f"{over} was placed over it", reply.content[0].text)
        for name in (over, first):
            reply = await self._call("unplace_design", placement=name)
            self.assertFalse(reply.is_error)

    async def test_refuses_a_place_outside_the_world(self):
        name, _ = await self._design("line 0 0 0 0 2 0 stone")
        for height, refused in ((-65, True), (-64, False), (317, False),
                                (318, True)):
            with self.subTest(height=height):
                text, _ = await self._place(name, y=height)
                self.assertEqual("the world goes from y -64 to 319" in text,
                                 refused)


class BlockMapTest(unittest.IsolatedAsyncioTestCase):
    async def _call(self, **arguments):
        async with mcp.Client(server.server) as client:
            return await client.call_tool("read_block_map", arguments)

    async def test_draws_the_area_around_a_point_from_the_asked_height(self):
        kinds = numpy.ones((4, 6, world.HEIGHT), numpy.uint8)
        with mock.patch.object(world, "read", return_value=kinds) as read:
            reply = await self._call(x=10, z=-20, width=4, depth=6,
                                     ground_y=300)
        read.assert_called_once_with(Path("/region"), 8, -23, 4, 6)
        self.assertEqual(reply.content[0].text,
                         blockmap.draw(kinds, 8, -23, 300))

    async def test_says_why_the_world_cannot_be_read(self):
        with mock.patch.object(world, "read", side_effect=world.WorldError(
                "nobody has explored 0, 0 yet")):
            reply = await self._call(x=0, z=0)
        self.assertTrue(reply.is_error)
        self.assertIn("nobody has explored", reply.content[0].text)

    async def test_refuses_an_area_or_height_out_of_range(self):
        def read(_, *area):
            return numpy.ones((*area[2:], world.HEIGHT), numpy.uint8)

        with mock.patch.object(world, "read", read):
            for name, low, high in (("width", 1, 128), ("depth", 1, 128),
                                    ("ground_y", -64, 319)):
                for value, refused in ((low - 1, True), (low, False),
                                       (high, False), (high + 1, True)):
                    with self.subTest(name=name, value=value):
                        reply = await self._call(x=0, z=0, **{name: value})
                        self.assertEqual(reply.is_error, refused)


if __name__ == "__main__":
    unittest.main()
