"""Tests for glb.py, on the small game of fake_game.py.

Run inside the image, as test_server.py says.
"""

import io
import json
import tempfile
import unittest
from pathlib import Path

import numpy
import PIL.Image  # pylint: disable=import-error

import assets
import design
import fake_game
import glb


class WriteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name)
        fake_game.write(cls.folder)
        cls.blocks = assets.Assets(cls.folder)
        cls.addClassCleanup(cls.blocks.__exit__)

    def _write(self, *steps):
        """Return {alphaMode: {attribute or "indices": array}}, the image."""
        path = self.folder / "design.glb"
        glb.write(design.Design(steps, self.blocks), self.blocks, path)
        data = path.read_bytes()
        numbers = numpy.frombuffer(data[:20], "<u4").tolist()
        self.assertEqual(data[:4] + data[16:20], b"glTFJSON")
        self.assertEqual(numbers[1:3], [2, len(data)])
        body = 28 + numbers[3]
        self.assertEqual(data[body - 4:body], b"BIN\0")
        self.assertEqual(int.from_bytes(data[body - 8:body - 4], "little"),
                         len(data) - body)
        scene = json.loads(data[20:body - 8])

        def view(number):
            place = scene["bufferViews"][number]
            self.assertEqual(place["byteOffset"] % 4, 0)
            start = body + place["byteOffset"]
            return data[start:start + place["byteLength"]]

        def array(number):
            about = scene["accessors"][number]
            form = {5126: "<f4", 5125: "<u4"}[about["componentType"]]
            width = {"SCALAR": 1, "VEC2": 2, "VEC3": 3}[about["type"]]
            found = numpy.frombuffer(view(about["bufferView"]), form)
            self.assertEqual(len(found), width * about["count"])
            if "min" in about:
                found = found.reshape(-1, 3)
                self.assertEqual([found.min(axis=0).tolist(),
                                  found.max(axis=0).tolist()],
                                 [about["min"], about["max"]])
            return found.reshape(-1, width)

        parts = {}
        for primitive in scene["meshes"][0]["primitives"]:
            mode = scene["materials"][primitive["material"]]["alphaMode"]
            parts[mode] = {name: array(number) for name, number
                           in primitive["attributes"].items()}
            parts[mode]["indices"] = array(primitive["indices"]).ravel()
        image = PIL.Image.open(io.BytesIO(
            view(scene["images"][0]["bufferView"])))
        return parts, image

    def _sides(self, *steps):
        """Return {alphaMode: how many sides of blocks are drawn}."""
        return {mode: len(part["POSITION"]) // 4
                for mode, part in self._write(*steps)[0].items()}

    def test_puts_blocks_in_their_place_with_y_up_and_faces_out(self):
        parts, _ = self._write("setblock 5 5 5 stone", "setblock 6 8 9 stone")
        part = parts["OPAQUE"]
        corners = part["POSITION"]
        self.assertEqual(corners.max(axis=0).tolist(), [2, 4, 5])
        triangles = corners[part["indices"]].reshape(-1, 3, 3)
        self.assertEqual(len(triangles), 24)
        crosses = numpy.cross(triangles[:, 1] - triangles[:, 0],
                              triangles[:, 2] - triangles[:, 0])
        numpy.testing.assert_allclose(
            crosses, part["NORMAL"][part["indices"][::3]], atol=1e-6)
        middle = numpy.where(triangles[:, :, 1].mean(axis=1)[:, None] > 2,
                             [1.5, 3.5, 4.5], [0.5, 0.5, 0.5])
        self.assertTrue(((triangles.mean(axis=1) - middle) * crosses
                         ).sum(axis=1).min() > 0)

    def test_leaves_out_the_sides_that_nobody_sees(self):
        for steps, sides in (
                (["fill 0 0 0 1 0 0 stone"], {"OPAQUE": 10}),
                (["fill 0 0 0 0 1 0 stone"], {"OPAQUE": 10}),
                (["fill 0 0 0 0 0 1 stone"], {"OPAQUE": 10}),
                (["fill 0 0 0 1 0 0 glass"], {"MASK": 10}),
                # One sees stone through glass, but no glass behind stone.
                (["setblock 0 0 0 glass", "setblock 1 0 0 stone"],
                 {"MASK": 5, "OPAQUE": 6}),
                (["setblock 0 0 0 glass", "setblock 1 0 0 water"],
                 {"MASK": 6, "BLEND": 6}),
                # The sides of two slabs that touch stay: nothing hides them.
                (["fill 0 0 0 1 0 0 oak_slab"], {"OPAQUE": 12}),
                (["fill 0 0 0 1 0 0 oak_stairs[facing=east]"],
                 {"OPAQUE": 24}),
                (["setblock 0 0 0 torch"], {"OPAQUE": 1}),
                (["setblock 0 0 0 stone", "setblock 1 0 0 barrier"],
                 {"OPAQUE": 6})):
            with self.subTest(steps=steps):
                self.assertEqual(self._sides(*steps), sides)

    def test_refuses_a_design_that_nobody_can_see(self):
        with self.assertRaisesRegex(assets.AssetsError, "nobody sees"):
            self._write("setblock 0 0 0 stone", "setblock 0 0 0 barrier")

    def test_each_side_shows_its_own_texture(self):
        parts, image = self._write("setblock 0 0 0 stone",
                                   "setblock 2 0 0 grass",
                                   "setblock 4 0 0 water")
        seen = set()
        for part in parts.values():
            for uvs in part["TEXCOORD_0"].reshape(-1, 4, 2):
                low, high = (uvs.min(axis=0) * image.size,
                             uvs.max(axis=0) * image.size)
                numpy.testing.assert_allclose(high - low, [16, 16], atol=1e-3)
                left, top = low.round().astype(int).tolist()
                # As far as four pixels outside, where a renderer may look.
                area = image.crop((left - 4, top - 4, left + 20, top + 20))
                (_, colour), = area.getcolors()
                seen.add(colour)
        self.assertEqual(seen, {(100, 100, 100, 255), (57, 74, 35, 255),
                                (0, 0, 200, 128)})

    def test_starts_a_new_row_when_textures_fill_one(self):
        images = {number: PIL.Image.new("RGBA", (400, 16), (number, 0, 0, 255))
                  for number in range(3)}
        # The test checks the module's private helper directly.
        # pylint: disable-next=protected-access
        atlas, places = glb._atlas(images)
        self.assertEqual(atlas.size, (1024, 48))
        self.assertEqual([atlas.getpixel(places[number])[0]
                          for number in images], [0, 1, 2])


if __name__ == "__main__":
    unittest.main()
