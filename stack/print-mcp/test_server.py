"""Tests for server.py; the network, slicer and printer are stand-ins.

Run inside the image, which has its dependencies (from stack/):
  docker run --rm -v "$PWD/print-mcp:/app" -w /app stack-print-mcp \
      python -m unittest test_cura test_qidi test_server
"""

# The tests check the module's private helpers directly.
# pylint: disable=protected-access,too-many-public-methods

import http.client
import http.server
import io
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

import trimesh  # pylint: disable=import-error
import vtk  # pylint: disable=import-error
from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)

import cura
import qidi
import server

_LISTING = b"""<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
<d:response><d:href>/dav/3D%20Prints/</d:href><d:propstat><d:prop>
<oc:fileid>1</oc:fileid></d:prop></d:propstat></d:response>
<d:response><d:href>/dav/3D%20Prints/my%20part.stl</d:href><d:propstat><d:prop>
<oc:fileid>7</oc:fileid></d:prop></d:propstat></d:response>
<d:response><d:href>/dav/3D%20Prints/notes.txt</d:href><d:propstat><d:prop>
<oc:fileid>8</oc:fileid></d:prop></d:propstat></d:response>
<d:response><d:href>/dav/3D%20Prints/no-id.stl</d:href></d:response>
<d:response/><d:responsedescription>x</d:responsedescription>
</d:multistatus>"""


def _http_error(code):
    return urllib.error.HTTPError("u", code, "no", {}, io.BytesIO())


def _zip(files):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files:
            archive.writestr(name, content)
    return data.getvalue()


class ServerTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "3d-print"
        self.root.mkdir()
        self.cloud = self._patch(server, "_nextcloud", return_value=_LISTING)
        self._patch(server, "_ROOT", self.root)
        self.gcode = self.root.parent / "gcode"
        self._patch(server, "_GCODE", self.gcode)
        self.printer = mock.MagicMock()
        self.printer.__enter__.return_value = self.printer
        self.printer.status.return_value = {"printing": False}
        self.printer.files.return_value = [("part.gcode", 4)]
        self._patch(qidi, "Printer", return_value=self.printer)

    def _patch(self, target, name, *args, **kwargs):
        patcher = mock.patch.object(target, name, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _box(self, name="box.stl"):
        path = self.root / name
        box = trimesh.creation.box((10, 20, 30))
        box.apply_translation((3, 4, 5))
        box.export(path)
        return path

    def _gcode(self, name="part.gcode"):
        path = self.gcode / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("G28\n", encoding="utf-8")
        return path

    def test_a_path_that_is_outside_missing_or_another_type_is_refused(self):
        outside = self.root.parent / "secret.stl"
        outside.write_text("x", encoding="utf-8")
        (self.root / "link.stl").symlink_to(outside)
        (self.root / "part.gcode").touch()
        for path, message in ((str(outside), "not under"),
                              ("../secret.stl", "not under"),
                              ("link.stl", "not under"),
                              ("part.gcode", "not one of"),
                              ("none.stl", "does not exist")):
            with self.subTest(path), self.assertRaisesRegex(
                    ToolError, message):
                server._existing(path, self.root, server._MESHES)

    def test_new_path_is_safe_and_carries_one_time(self):
        first = server._new_path(self.root / "a", "my part; rm", ".stl")
        self.assertRegex(first.name, r"^my-part-rm-\d{8}-\d{6}-\d{3}\.stl$")
        second = server._new_path(self.gcode, first.stem, ".gcode")
        self.assertRegex(second.name, r"^my-part-rm-\d{8}-\d{6}-\d{3}\.gcode$")
        for name, clean in (("-a.", "a"), ("..", "model"), ("\u00e9", "model")):
            self.assertEqual(server._clean(name), clean)

    def test_new_paths_never_repeat(self):
        paths = {server._new_path(self.root, "a", ".stl") for _ in range(20)}
        self.assertEqual(len(paths), 20)

    def test_list_shows_nextclouds_models_the_local_ones_and_gcode(self):
        self._box()
        self._gcode()
        (self.root / "folder.stl").mkdir()
        (self.root / "here.txt").touch()
        listing = server.list_models()
        self.assertIn("my part.stl", listing)
        self.assertIn("box.stl", listing)
        self.assertRegex(listing, r"\nSliced .*:\npart\.gcode$")
        self.assertNotIn(".txt", listing)
        self.assertNotIn("folder", listing)

    def test_list_leaves_out_the_copies_of_previews(self):
        self.cloud.return_value = _LISTING.replace(
            b"my%20part.stl", b"my-part-20261222-223111-816.stl")
        self.assertNotIn("my-part", server.list_models())

    def test_list_works_before_the_nextcloud_folder_exists(self):
        self._box()
        self.cloud.side_effect = _http_error(404)
        self.assertIn("box.stl", server.list_models())

    def test_nextcloud_errors_are_explained(self):
        for error, message in (
                (_http_error(401), "401"), (OSError("down"), "down"),
                (http.client.IncompleteRead(b""), "IncompleteRead")):
            self.cloud.side_effect = error
            with self.assertRaisesRegex(ToolError, message):
                server.list_models()
            with self.assertRaisesRegex(ToolError, message):
                server.fetch_model("a.stl")
        self.cloud.side_effect = None
        self.cloud.return_value = b"<html>"
        with self.assertRaisesRegex(ToolError, "Nextcloud: "):
            server.list_models()

    def test_publish_links_the_file_and_never_replaces_one(self):
        self.cloud.side_effect = [_http_error(405), b"", _LISTING]
        path = self._box("my part.stl")
        self.assertRegex(server._publish(path, path.name), r"/index\.php/f/7$")
        put = self.cloud.call_args_list[1].args
        self.assertEqual(put[:2], ("PUT", "my part.stl"))
        self.assertEqual(put[3], {"If-None-Match": "*"})

    def test_publish_gives_a_picture_a_line_that_shows_it(self):
        self.cloud.side_effect = [b"", b"", _LISTING.replace(b".stl", b".png")]
        path = self._box("my part.stl").rename(self.root / "my part.png")
        with mock.patch.object(server, "_NC_URL", "https://nc.test"):
            text = server._publish(path, path.name)
        self.assertEqual(
            text.partition(": https://nc.test/index.php/f/7\n")[2],
            "To show it in a chat, copy this: ![picture](https://nc.test"
            "/index.php/core/preview?fileId=7&x=1024&y=1024&a=1)")

    def test_publish_says_why_there_is_no_copy(self):
        self.cloud.side_effect = _http_error(507)
        self.assertIn("no copy (HTTP Error 507",
                      server._publish(self._box(), "box.stl"))
        self.assertEqual(self.cloud.call_count, 1)
        self.cloud.side_effect = ToolError("not configured")
        self.assertIn("no copy (not configured",
                      server._publish(self._box(), "box.stl"))
        self.cloud.side_effect = None
        for name in ("box.stl", "no-id.stl"):
            self.assertIn("no copy", server._publish(self._box(), name))

    def test_fetch_takes_a_structure_of_minecraft(self):
        self.cloud.return_value = b"blocks"
        path = Path(server.fetch_model("hut.mcstructure")
                    .removeprefix("Saved: "))
        self.assertRegex(path.name, r"^hut-.*\.mcstructure$")
        self.assertEqual(path.read_bytes(), b"blocks")

    def test_fetch_takes_models_from_a_zip_without_its_folders(self):
        self.cloud.return_value = _zip([
            ("../../a/lid.STL", "one"), ("b/lid.stl", "two"),
            ("c.stl/", ""), (".stl", "x"), ("readme.txt", "x"),
            ("b/hut.mcstructure", "three")])
        paths = [Path(line.removeprefix("Saved: "))
                 for line in server.fetch_model("thing.zip").splitlines()]
        for path, name in zip(paths, (r"lid-.*\.stl", r"lid-.*\.stl",
                                      r"hut-.*\.mcstructure")):
            self.assertEqual(path.parent, self.root / "models")
            self.assertRegex(path.name, f"^{name}$")
        self.assertEqual([path.read_text(encoding="utf-8")
                          for path in paths], ["one", "two", "three"])

    def test_fetch_takes_a_nextcloud_name_as_it_is(self):
        self.cloud.return_value = b"solid"
        server.fetch_model("lid #1 50%25.stl")
        self.cloud.assert_called_once_with("GET", "lid #1 50%25.stl")

    def test_fetch_refuses_zips_that_are_empty_broken_or_huge(self):
        self.cloud.return_value = _zip([("readme.txt", "x")])
        with self.assertRaisesRegex(ToolError, "holds no STL"):
            server.fetch_model("a.zip")
        self.cloud.return_value = b"not a zip"
        with self.assertRaisesRegex(ToolError, "cannot read the zip"):
            server.fetch_model("a.zip")
        # The first bytes of its data say how it is packed; 7 is no way.
        self.cloud.return_value = _zip([("a.stl", "12345")]).replace(
            b"a.stl3", b"a.stl\x07", 1)
        with self.assertRaisesRegex(ToolError, "cannot read the zip"):
            server.fetch_model("a.zip")
        self.cloud.return_value = _zip([("a.stl", "12345")])
        with mock.patch.object(server, "_MAX_BYTES", 5):
            server.fetch_model("a.zip")
        self.cloud.return_value = _zip([("a.stl", "123"), ("b.stl", "45")])
        with mock.patch.object(server, "_MAX_BYTES", 4):
            with self.assertRaisesRegex(ToolError, "over 200 MB"):
                server.fetch_model("a.zip")

    def test_fetch_refuses_gcode_and_pages(self):
        for source in ("evil.gcode", ".stl", "https://x.org/thing:1",
                       "https://x.org/evil.gcode"):
            with self.subTest(source), self.assertRaisesRegex(
                    ToolError, "not a link to"):
                server.fetch_model(source)
        self.cloud.assert_not_called()

    def _gateway(self, status, body=b"", **headers):
        """Stand in for browser-gateway; return the list of what it is asked.

        It answers the first request so, and any after that with 403.
        """
        asked = []

        class Gateway(http.server.BaseHTTPRequestHandler):
            """Answers for every address, as a proxy."""

            def do_GET(self):  # pylint: disable=invalid-name
                """Answer one request."""
                asked.append(self.path)
                self.send_response(status if len(asked) == 1 else 403)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            do_CONNECT = do_GET  # pylint: disable=invalid-name

            def log_message(self, *_args):  # pylint: disable=arguments-differ
                """Keep the test's output clean."""
        gateway = http.server.HTTPServer(("127.0.0.1", 0), Gateway)
        threading.Thread(target=gateway.serve_forever, daemon=True).start()
        self.addCleanup(gateway.server_close)
        self.addCleanup(gateway.shutdown)
        self._patch(server, "_PROXY",
                    f"http://127.0.0.1:{gateway.server_port}")
        return asked

    def test_a_link_is_fetched_through_the_gateway(self):
        asked = self._gateway(200, b"solid")
        reply = server.fetch_model("HTTP://x.org/a%20b.stl?download=1")
        self.assertEqual(asked, ["HTTP://x.org/a%20b.stl?download=1"])
        self.assertRegex(reply, r"/a-b-[-0-9]+\.stl$")
        with self.assertRaisesRegex(ToolError, "403.*ask the user to put"):
            server.fetch_model("http://x.org/a.stl")

    def test_a_redirect_cannot_leave_the_gateway(self):
        for target, asks_for in (
                ("http://10.0.0.1/a.stl", "http://10.0.0.1/a.stl"),
                ("https://10.0.0.1/a.stl", "10.0.0.1:443"),
                ("ftp://10.0.0.1/a.stl", "ftp://10.0.0.1/a.stl")):
            asked = self._gateway(302, Location=target)
            with self.subTest(target), self.assertRaisesRegex(
                    ToolError, "403"):
                server.fetch_model("http://x.org/a.stl")
            self.assertEqual(asked, ["http://x.org/a.stl", asks_for])

    def test_a_download_has_a_size_limit(self):
        for limit in (5, 4):
            self._gateway(200, b"solid")
            with mock.patch.object(server, "_MAX_BYTES", limit):
                if limit == 5:
                    server.fetch_model("http://x.org/a.stl")
                    continue
                with self.assertRaisesRegex(ToolError, "over 200 MB"):
                    server.fetch_model("http://x.org/a.stl")

    def test_preview_draws_the_part_and_gives_its_size(self):
        text, image = server.preview_model(str(self._box()))
        self.assertIn("10.0 x 20.0 x 30.0 mm", text)
        self.assertIn("closed solid", text)
        self.assertNotIn("NOT", text)
        self.assertEqual(Path(image.path).read_bytes()[:4], b"\x89PNG")
        # The model's copy is in Nextcloud only, beside its picture.
        self.assertEqual([path.name for path in self.root.rglob("*.stl")],
                         ["box.stl"])
        names = [call.args[1] for call in self.cloud.call_args_list
                 if call.args[0] == "PUT"]
        self.assertEqual(names, [Path(image.path).name,
                                 Path(image.path).stem + ".stl"])

    def test_preview_warns_about_an_open_shape_and_refuses_a_broken_one(self):
        mesh = trimesh.creation.box((1, 1, 1))
        mesh.update_faces([True] * 11 + [False])
        mesh.export(self.root / "open.stl")
        self.assertIn("NOT a closed solid", server.preview_model("open.stl")[0])
        (self.root / "bad.3mf").write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(ToolError, "cannot read bad.3mf"):
            server.preview_model("bad.3mf")
        (self.root / "none.obj").write_text("v 0 0 0\n", encoding="utf-8")
        with self.assertRaisesRegex(ToolError, "no solid shape"):
            server.preview_model("none.obj")

    def _scene(self, *boxes):
        """Write house.glb with 2 mm boxes of (colour, middle)."""
        scene = trimesh.Scene()
        for colour, middle in boxes:
            box = trimesh.creation.box((2, 2, 2))
            box.apply_translation(middle)
            box.visual = trimesh.visual.TextureVisuals(
                material=trimesh.visual.material.PBRMaterial(
                    baseColorFactor=colour, metallicFactor=0,
                    roughnessFactor=1))
            scene.add_geometry(box)
        scene.export(self.root / "house.glb")

    def test_preview_draws_a_glb_in_its_own_colours_with_y_up(self):
        self._scene(((255, 0, 0, 255), (0, 0, 0)),
                    ((0, 255, 0, 255), (0, 2, 0)))
        _, image = server.preview_model("house.glb")
        reader = vtk.vtkPNGReader()
        reader.SetFileName(str(image.path))
        reader.Update()
        picture = reader.GetOutput()
        # VTK counts from the bottom; the scene's middle is at 400.
        below, above, outside = (
            [picture.GetScalarComponentAsFloat(500, height, 0, band)
             for band in range(3)] for height in (200, 500, 5))
        self.assertGreater(below[0], 150)
        self.assertLess(max(below[1:]), 100)
        self.assertGreater(above[1], 150)
        self.assertLess(max(above[0], above[2]), 100)
        self.assertEqual(outside, [255, 255, 255])

    def test_preview_shares_a_glb_and_gives_no_size(self):
        self._scene(((255, 0, 0, 255), (0, 0, 0)))
        text, image = server.preview_model("house.glb")
        self.assertIn("for viewing only", text)
        self.assertNotIn(" mm", text)
        stem = Path(image.path).stem
        self.assertEqual([call.args[1] for call in self.cloud.call_args_list
                          if call.args[0] == "PUT"],
                         [f"{stem}.png", f"{stem}.glb"])

    def test_preview_refuses_a_glb_that_is_broken_or_empty(self):
        (self.root / "bad.glb").write_text("x", encoding="utf-8")
        text = b'{"asset":{"version":"2.0"},"scenes":[{}],"scene":0}'
        text += b" " * (-len(text) % 4)
        (self.root / "empty.glb").write_bytes(
            b"glTF" + b"".join(number.to_bytes(4, "little") for number in (
                2, 20 + len(text), len(text))) + b"JSON" + text)
        for name in ("bad.glb", "empty.glb"):
            with self.subTest(name=name), self.assertRaisesRegex(
                    ToolError, f"cannot read {name}"):
                server.preview_model(name)

    def test_slice_refuses_a_glb(self):
        self._scene(((255, 0, 0, 255), (0, 0, 0)))
        with self.assertRaisesRegex(ToolError, "is not one of"):
            server.slice_model("house.glb")

    def _slice(self, **options):
        """Slice a 10 x 20 x 30 box; return the reply, call and bounds."""
        seen = {}

        def fake(stl, gcode, quality, material, changes):
            seen.update(bounds=trimesh.load(stl).bounds.round(3).tolist(),
                        call=(quality, material, changes))
            gcode.write_text("G28", encoding="utf-8")
            return {"seconds": 3660, "metres": 1.5, "grams": 4.4}
        with mock.patch.object(cura, "slice_stl", fake):
            reply = server.slice_model(str(self._box()), **options)
        return reply, seen["call"], seen["bounds"]

    def test_slice_centres_the_part_and_keeps_the_users_settings(self):
        reply, call, bounds = self._slice()
        self.assertEqual(call, ("fine", "pla", {}))
        self.assertEqual(bounds, [[-5, -10, 0], [5, 10, 30]])
        self.assertIn("1 h 1 min, 1.50 m (4 g)", reply)

    def test_slice_passes_on_what_is_asked(self):
        _, call, bounds = self._slice(
            quality="high", material="PETG", supports=False, infill=40,
            brim=True, scale=2, rotate=(90, 0, 0))
        self.assertEqual(call, ("high", "petg", {
            "support_enable": "False", "infill_sparse_density": "40",
            "adhesion_type": "brim"}))
        self.assertEqual(bounds, [[-10, -30, 0], [10, 30, 40]])

    def test_a_slice_removes_gcode_older_than_a_month(self):
        now = time.time()
        for name, days in (("old.gcode", 31), ("new.gcode", 29)):
            path = self._gcode(name)
            os.utime(path, (now, now - days * 86400))
        # Listed, but without a file, as when another slice has removed it.
        (self.gcode / "gone.gcode").symlink_to("nothing")
        self._slice()
        (self.gcode / "gone.gcode").unlink()
        names = [path.name for path in self.gcode.iterdir()]
        self.assertNotIn("old.gcode", names)
        self.assertIn("new.gcode", names)
        self.assertEqual(len(names), 2)

    def test_slice_refuses_bad_numbers_and_leaves_no_file_on_failure(self):
        for options in ({"infill": 0}, {"infill": 100}, {"scale": 0.01},
                        {"scale": 100}):
            self._slice(**options)
        for path in self.gcode.iterdir():
            path.unlink()
        for options in ({"infill": 101}, {"infill": -1}, {"scale": 0},
                        {"scale": 101}):
            with self.subTest(options), self.assertRaises(ToolError):
                self._slice(**options)

        def fail(_stl, gcode, *_args):
            gcode.write_text("half", encoding="utf-8")
            raise cura.SliceError("does not fit")
        with mock.patch.object(cura, "slice_stl", fail):
            with self.assertRaisesRegex(ToolError, "does not fit"):
                server.slice_model(str(self._box()))
        self.assertEqual(list(self.gcode.iterdir()), [])

    def test_start_needs_a_clear_bed_an_idle_printer_and_the_file(self):
        self._gcode()
        with self.assertRaisesRegex(ToolError, "bed is empty"):
            server.start_print("part.gcode", False)
        for files in ([], [("part.gcode", 3)]):
            self.printer.files.return_value = files
            with self.assertRaisesRegex(ToolError, "not on the printer"):
                server.start_print("part.gcode", True)
        self.printer.files.return_value = [("part.gcode", 4), ("x.gcode", 1)]
        with self.assertRaisesRegex(ToolError, "does not exist"):
            server.start_print("x.gcode", True)
        self.printer.status.return_value = {"printing": True}
        with self.assertRaisesRegex(ToolError, "already printing"):
            server.start_print("part.gcode", True)
        self.printer.start.assert_not_called()

    def test_start_registers_with_the_printer_then_prints(self):
        self._gcode()
        self.assertEqual(server.start_print("part.gcode", True),
                         "Printing part.gcode")
        self.printer.start.assert_called_once_with("part.gcode")
        names = [call[0] for call in self.printer.method_calls]
        self.assertEqual(names, ["connect", "status", "files", "start"])
        self.printer.__exit__.assert_called_once()

    def test_one_call_at_a_time_uses_the_printer(self):
        self._gcode()

        def during(*_args):
            with self.assertRaisesRegex(ToolError, "another call"):
                server.printer_status()
        self.printer.upload.side_effect = during
        with mock.patch.object(server, "_LOCK_WAIT", 0):
            server.upload_gcode("part.gcode")
            self.printer.upload.side_effect = qidi.QidiError("lost")
            with self.assertRaisesRegex(ToolError, "lost"):
                server.upload_gcode("part.gcode")
            self.assertIn("part.gcode", server.printer_status())

    def test_each_tool_says_if_it_reads_downloads_or_moves_the_printer(self):
        tools = {tool.name: tool.annotations
                 for tool in server.mcp._tool_manager.list_tools()}
        self.assertEqual({name for name, hints in tools.items()
                          if hints.destructive_hint is not False
                          and not hints.read_only_hint},
                         {"start_print", "control_print"})
        self.assertEqual([name for name, hints in tools.items()
                          if hints.open_world_hint], ["fetch_model"])
        self.assertEqual({name for name, hints in tools.items()
                          if hints.read_only_hint},
                         {"list_models", "printer_status"})

    def test_upload_sends_only_sliced_files_to_an_idle_printer(self):
        path = self._gcode()
        other = self.root / "other.gcode"
        other.write_text("M104 S999", encoding="utf-8")
        for name in (str(other), "../3d-print/other.gcode"):
            with self.assertRaisesRegex(ToolError, "not under"):
                server.upload_gcode(name)
        server.upload_gcode("part.gcode")
        self.printer.upload.assert_called_once_with(str(path), "part.gcode")
        self.printer.status.return_value = {"printing": True}
        with self.assertRaisesRegex(ToolError, "is printing"):
            server.upload_gcode("part.gcode")

    def test_status_and_control_reach_the_printer(self):
        self.assertIn("part.gcode", server.printer_status())
        server.control_print("pause")
        self.printer.control.assert_called_once_with("pause")

    def test_printer_errors_are_explained(self):
        self.printer.control.side_effect = qidi.QidiError("refused")
        with self.assertRaisesRegex(ToolError, "refused"):
            server.control_print("stop")
        self.printer.connect.side_effect = qidi.QidiError("no reply")
        with self.assertRaisesRegex(ToolError, "may be off"):
            server.printer_status()

    def test_rotate_is_exactly_three_numbers_with_items_in_its_schema(self):
        # VS Code's Copilot refuses a tool with an array without items.
        tool = server.mcp._tool_manager.get_tool("slice_model")
        rotate = tool.parameters["properties"]["rotate"]
        self.assertEqual(rotate["type"], "array")
        self.assertEqual(rotate["items"], {"type": "number"})
        self.assertEqual((rotate["minItems"], rotate["maxItems"]), (3, 3))


class NextcloudTest(unittest.TestCase):
    def test_nothing_is_sent_without_a_password(self):
        login = {"_NC_URL": "https://c", "_NC_USER": "me",
                 "_NC_PASSWORD": "p"}
        for missing in login:
            with mock.patch.multiple(server, **{**login, missing: ""}), \
                    mock.patch.object(server.urllib.request,
                                      "urlopen") as send:
                with self.assertRaisesRegex(ToolError, "not configured"):
                    server._nextcloud("GET", "a.stl")
            send.assert_not_called()

    def test_a_file_over_the_size_limit_is_refused(self):
        with mock.patch.multiple(server, _NC_URL="https://c", _NC_USER="me",
                                 _NC_PASSWORD="p", _MAX_BYTES=0), \
                mock.patch.object(server.urllib.request, "urlopen") as send:
            body = send.return_value.__enter__.return_value
            body.read.return_value = b"x"
            with self.assertRaisesRegex(ToolError, "over 200 MB"):
                server._nextcloud("GET", "a.stl")

    def test_a_request_has_the_file_its_headers_and_the_login(self):
        with mock.patch.multiple(server, _NC_URL="https://c", _NC_USER="me",
                                 _NC_PASSWORD="p"), \
                mock.patch.object(server.urllib.request, "urlopen") as send:
            body = send.return_value.__enter__.return_value
            body.read.return_value = b"x"
            for name, end in (("../a b.stl", "/..%2Fa%20b.stl"), ("", "")):
                self.assertEqual(server._nextcloud("GET", name), b"x")
                self.assertEqual(
                    send.call_args.args[0].full_url,
                    "https://c/remote.php/dav/files/me/3D%20Prints" + end)
            server._nextcloud("PUT", "a.stl", b"x", {"If-None-Match": "*"})
            request = send.call_args.args[0]
        self.assertEqual((request.method, request.data), ("PUT", b"x"))
        self.assertEqual(request.get_header("If-none-match"), "*")
        self.assertEqual(request.get_header("Authorization"), "Basic bWU6cA==")


if __name__ == "__main__":
    unittest.main()
