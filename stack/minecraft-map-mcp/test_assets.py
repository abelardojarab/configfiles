"""Tests for assets.py, on the small game of fake_game.py.

Run inside the image, as test_server.py says.
"""

import os
import tempfile
import unittest
from pathlib import Path

import numpy

import assets
import fake_game

# The tests check the module's private constants directly.
# pylint: disable=protected-access


class AssetsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name)
        fake_game.write(cls.folder)
        cls.blocks = assets.Assets(cls.folder)
        cls.addClassCleanup(cls.blocks.__exit__)

    def test_closes_the_files_at_the_end(self):
        with assets.Assets(self.folder) as blocks:
            for quad in blocks.quads(*blocks.state("oak_slab[type=top]")):
                blocks.texture(*quad.texture)
            caches = (blocks._definition, blocks._values, blocks._model,
                      blocks.texture)
            for cache in caches:
                self.assertGreater(cache.cache_info().currsize, 0)
        self.assertIsNone(blocks._jar.fp)
        self.assertIsNone(blocks._extra.fp)
        for cache in caches:
            self.assertEqual(cache.cache_info().currsize, 0)
        with self.assertRaisesRegex(ValueError, "closed"):
            blocks.quads(*blocks.state("stone"))

    def _quads(self, text):
        return self.blocks.quads(*self.blocks.state(text))

    def _bounds(self, text):
        """Return the lowest and highest corner of each quad's block."""
        corners = numpy.concatenate(
            [quad.corners for quad in self._quads(text)]).round(6)
        return corners.min(axis=0).tolist(), corners.max(axis=0).tolist()

    def test_reads_the_newest_client(self):
        self.assertEqual(self.blocks.data_version, 4903)
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            with self.assertRaisesRegex(assets.AssetsError, "not downloaded"):
                assets.Assets(folder)
            fake_game.write(folder)
            for name in ("resourceExtensions", "defaultBlockstates"):
                path = folder / f"{name}.zip"
                path.rename(folder / "away")
                with self.subTest(name=name), self.assertRaisesRegex(
                        assets.AssetsError, "not downloaded"):
                    assets.Assets(folder)
                (folder / "away").rename(path)
            old = folder / "minecraft-client-9.jar"
            old.write_text("not a zip", encoding="utf-8")
            os.utime(old, (1, 1))
            with assets.Assets(folder):
                pass

    def test_state_fills_in_the_defaults(self):
        for text, expected in (
                ("minecraft:oak_slab", {"type": "bottom"}),
                ("oak_slab[type=top]", {"type": "top"}),
                ("oak_leaves", {"distance": "7", "persistent": "true"}),
                ("oak_leaves[persistent=false]",
                 {"distance": "7", "persistent": "false"}),
                ("stone", {}), ("stone[]", {})):
            with self.subTest(text=text):
                self.assertEqual(self.blocks.state(text)[1], expected)
        for text in ("air", "cave_air", "minecraft:void_air", "cave_air[,]"):
            with self.subTest(text=text):
                self.assertEqual(self.blocks.state(text), ("air", {}))

    def test_state_says_what_is_wrong(self):
        for text, reason in (
                ("oak_stair", "no block 'oak_stair'; maybe oak_"),
                ("a b", "no block 'a b'"),
                ("oak_slab[half=top]", "no property 'half', only type"),
                ("stone[axis=x]", "no property 'axis', only none"),
                ("air[axis=x]", "no property 'axis', only none"),
                ("oak_slab[type=up]", "type is one of bottom, top"),
                ("oak_leaves[persistent]", "is one of false, true"),
                ("oak_leaves[distance=far]", "is like 7, not 'far'"),
                ("oak_leaves[distance=]", "is like 7, not ''"),
                ("oak_fence_gate[facing=3]", "is like north, not '3'"),
                ("oak_fence[north=1]", "north is one of false, true"),
                ("stone_wall[north=high]", "north is one of low, none, tr"),
                ("stone_wall[west=low]", "west is one of none, true")):
            with self.subTest(text=text), \
                    self.assertRaisesRegex(assets.AssetsError, reason):
                self.blocks.state(text)

    def test_state_takes_what_a_model_names_or_the_like_of_the_default(self):
        for text, side in (("oak_leaves[distance=3]", "distance"),
                           ("oak_fence_gate[facing=east]", "facing"),
                           ("oak_fence[north=true]", "north"),
                           ("stone_wall[north=low,north=none]", "north"),
                           ("stone_wall[north=low]", "north"),
                           ("stone_wall[east=true]", "east"),
                           ("stone_wall[south=true]", "south")):
            with self.subTest(text=text):
                self.assertEqual(self.blocks.state(text)[1][side],
                                 text[:-1].rpartition("=")[2])

    def test_every_side_of_a_cube_faces_out_with_its_texture_upright(self):
        quads = self._quads("stone")
        self.assertEqual({quad.hides for quad in quads},
                         set(assets._STEPS.values()))
        for quad in quads:
            with self.subTest(side=quad.hides):
                down, right = (quad.corners[1] - quad.corners[0],
                               quad.corners[2] - quad.corners[1])
                self.assertEqual(numpy.cross(down, right).tolist(),
                                 list(quad.hides))
                if quad.hides[1] == 0:
                    self.assertEqual(down.tolist(), [0, -1, 0])
                self.assertEqual(quad.uvs.tolist(),
                                 [[0, 0], [0, 1], [1, 1], [1, 0]])

    # Stairs that face east are high in the east; y turns them clockwise.
    def test_turns_a_model_as_its_variant_says(self):
        for facing, low, high in (("east", 0.5, 1), ("west", 0, 0.5)):
            tops = [quad.corners for quad in self._quads(
                f"oak_stairs[facing={facing}]")
                    if (quad.corners[:, 1].round(6) == 1).all()]
            self.assertEqual((tops[0][:, 0].min().round(6),
                              tops[0][:, 0].max().round(6)), (low, high))
        south = [quad.corners for quad in self._quads(
            "oak_stairs[facing=south]")
                 if (quad.corners[:, 1].round(6) == 1).all()][0]
        self.assertEqual(south[:, 2].min().round(6), 0.5)
        ends = {quad.hides for quad in self._quads("log[axis=x]")
                if quad.texture[0] == "block/lamp"}
        self.assertEqual(ends, {(1, 0, 0), (-1, 0, 0)})

    def test_uvlock_lays_the_texture_as_if_nothing_had_turned(self):
        self.assertEqual(self._bounds("oak_slab[type=top]"),
                         ([0, 0.5, 0], [1, 1, 1]))
        for quad in self._quads("oak_slab[type=top]"):
            if quad.hides in (assets._STEPS["north"], assets._STEPS["east"]):
                self.assertEqual(sorted(set(quad.uvs[:, 1].round(6))),
                                 [0, 0.5])

    def test_a_multipart_adds_the_parts_whose_condition_holds(self):
        for links, count in (("", 6), ("north=true", 12), ("south=true", 6),
                             ("east=true", 12),
                             ("south=true,west=true", 12),
                             ("north=true,east=true", 18)):
            with self.subTest(links=links):
                self.assertEqual(len(self._quads(f"oak_fence[{links}]")),
                                 count)
        self.assertEqual(len(self._quads("stone_wall[north=low]")), 12)

    def test_twists_and_stretches_an_element_and_turns_its_texture(self):
        quad = self._quads("torch")[0]
        self.assertIsNone(quad.hides)
        # A diagonal from corner to corner.
        self.assertEqual(self._bounds("torch"), ([0, 0, 0], [1, 0.5, 1]))
        self.assertEqual(quad.uvs.tolist(),
                         [[0, 1], [0.5, 1], [0.5, 0], [0, 0]])

    def test_takes_other_ways_to_write_a_twist_and_a_texture(self):
        # pylint: disable-next=unbalanced-tuple-unpacking
        above, east = self._quads("odd")
        self.assertEqual(above.texture, ("block/stone", None))
        self.assertEqual(east.texture, ("bluemap:block/missing", None))
        # Turned by 90 degrees, from the east to the north.
        self.assertTrue((east.corners[:, 2].round(6) == 0).all())
        self.assertEqual(
            self.blocks.texture(*east.texture).getpixel((0, 0)),
            (255, 0, 255, 255))

    def test_tints_only_the_sides_that_ask_for_it(self):
        tints = {quad.hides: quad.texture[1] for quad in self._quads("grass")}
        self.assertEqual(tints.pop((0, 1, 0)), 0x91BD59)
        self.assertEqual(set(tints.values()), {None})
        self.assertEqual(self.blocks.texture("block/stone", 0xFF8000)
                         .getpixel((3, 3)), (100, 50, 0, 255))

    # Its blockstates come from the overlay for this version of the game.
    def test_water_is_a_blue_cube(self):
        quads = self._quads("water")
        self.assertEqual(len(quads), 6)
        self.assertEqual(quads[0].texture, ("block/water", 0x0000FF))
        self.assertEqual(self._bounds("water"), ([0, 0, 0], [1, 1, 1]))

    def test_shows_the_first_frame_of_a_texture_that_moves(self):
        self.assertEqual(self.blocks.texture("block/lamp", None).size,
                         (16, 16))

    def test_only_a_whole_block_without_holes_fills(self):
        for text, fills in (("stone", True), ("glass", False),
                            ("water", False), ("oak_slab", False),
                            ("lidless", False),
                            ("oak_stairs", False), ("torch", False)):
            with self.subTest(text=text):
                self.assertEqual(
                    self.blocks.fills(*self.blocks.state(text)), fills)


if __name__ == "__main__":
    unittest.main()
