"""Tests for design.py, on the small game of fake_game.py.

Run inside the image, as test_server.py says.
"""

import re
import tempfile
import unittest
from pathlib import Path

import nbtlib  # pylint: disable=import-error
import numpy

import assets
import design
import fake_game


class DesignTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name)
        fake_game.write(cls.folder)
        cls.blocks = assets.Assets(cls.folder)
        cls.addClassCleanup(cls.blocks.__exit__)

    def _design(self, *steps):
        return design.Design(steps, self.blocks)

    def _spots(self, *steps):
        """Return the x, y, z of all blocks, from the lowest corner."""
        return {(x, y, z) for x, z, y in numpy.argwhere(
            self._design(*steps).cells).tolist()}

    def _state(self, built, x, y, z):
        """Return the state of the block at x, y, z of the steps."""
        spot = numpy.array([x, y, z]) - built.origin
        return built.palette[built.cells[tuple(spot[[0, 2, 1]])]][1]

    def test_fills_a_box_from_any_two_corners(self):
        built = self._design("/fill 5 -1 7 4 1 7 stone")
        self.assertEqual(built.cells.shape, (2, 1, 3))
        self.assertEqual(built.origin, (4, -1, 7))
        self.assertEqual(built.counts(), [("stone", 6)])

    def test_draws_round_shapes_as_wide_as_their_box(self):
        cross = {(1, 0, 0), (0, 0, 1), (1, 0, 1), (2, 0, 1), (1, 0, 2)}
        for shape, end, expected in (
                ("cylinder", "3 0 3", 12), ("cylinder", "3 4 3", 60),
                ("cylinder_x", "4 3 3", 60), ("cylinder_z", "3 3 4", 60),
                ("ellipsoid", "0 0 0", 1), ("ellipsoid", "3 3 3", 32)):
            with self.subTest(shape=shape, end=end):
                self.assertEqual(
                    len(self._spots(f"{shape} 0 0 0 {end} stone")), expected)
        ball = self._spots("ellipsoid 0 0 0 2 2 2 stone")
        self.assertEqual({(x, 0, z) for x, y, z in ball if y == 1} & cross,
                         cross)
        self.assertNotIn((0, 0, 0), ball)

    def test_draws_a_slanted_line_without_gaps(self):
        self.assertEqual(self._spots("line 3 0 0 0 1 0 stone"),
                         {(3, 0, 0), (2, 0, 0), (1, 1, 0), (0, 1, 0)})

    def test_hollow_empties_the_inside(self):
        built = self._design("fill 0 0 0 4 4 4 stone",
                             "fill 1 1 1 3 3 3 glass hollow")
        self.assertEqual(built.counts(), [("stone", 98), ("glass", 26)])
        self.assertEqual(built.cells[2, 2, 2], 0)

    def test_replace_changes_only_blocks_of_that_name(self):
        built = self._design("fill 0 0 0 3 0 0 oak_slab[type=top]",
                             "setblock 0 0 0 stone",
                             "fill 0 0 0 4 0 0 glass replace oak_slab",
                             "fill 0 0 0 5 0 0 torch replace air")
        self.assertEqual([built.palette[index][0]
                          for index in built.cells[:, 0, 0]],
                         ["stone"] + 3 * ["glass"] + 2 * ["torch"])
        self.assertEqual(built.counts(),
                         [("glass", 3), ("torch", 2), ("stone", 1)])

    def test_air_cuts_and_the_empty_border_goes(self):
        built = self._design("fill 0 0 0 9 0 0 stone",
                             "fill -5 -5 -5 3 5 5 air")
        self.assertEqual(built.cells.shape, (6, 1, 1))
        self.assertEqual(built.origin, (4, 0, 0))

    def test_says_which_step_is_wrong_and_why(self):
        for step, reason in (
                ("", "must start with"), ("sphere 0 0 0 1 stone", "must star"),
                ("fill 0 0 0 1 1 stone", "needs 6 whole"),
                ("fill 0 0 0 1 1 1", "needs 6 whole"),
                ("setblock 0 0 stone", "needs 3 whole"),
                ("setblock 0 ~ 0 stone", "needs 3 whole"),
                ("setblock 30000001 0 0 stone", "too far"),
                ("setblock -30000001 0 0 stone", "too far"),
                ("setblock 0 0 0 ston", "no block 'ston'"),
                ("setblock 0 0 0 stone keep", "only hollow or replace"),
                ("setblock 0 0 0 stone keep glass", "only hollow or replace"),
                ("setblock 0 0 0 stone replace", "only hollow or replace"),
                ("setblock 0 0 0 stone replace oak_slab[type=top]",
                 "without a state"),
                ("setblock 0 0 0 stone replace no", "no block 'no'")):
            with self.subTest(step=step), self.assertRaisesRegex(
                    design.DesignError,
                    f"^step 2, '{re.escape(step)}': .*{reason}"):
                self._design("setblock 0 0 0 stone", step)

    def test_refuses_a_design_that_is_empty_or_too_large(self):
        self.assertEqual(self._design("line 0 0 0 0 127 0 stone")
                         .cells.shape, (1, 1, 128))
        for steps, reason in (
                (["line 0 0 0 0 128 0 stone"], "1 by 1 and 129 high"),
                (["setblock 0 0 0 air"], "has no blocks$"),
                (["setblock 0 0 0 stone", "setblock 0 0 0 air"], "left"),
                (["setblock 0 0 0 stone", "fill 1 0 0 257 0 0 air"],
                 "step 2, .*over 256"),
                (["setblock 0 0 0 stone", "fill 0 0 0 128 127 127 air"],
                 "step 2, .*or 2097152 in all"),
                (["setblock 0 0 0 stone", "line 0 0 0 0 0 -256 air"],
                 "step 2, .*over 256")):
            with self.subTest(steps=steps), \
                    self.assertRaisesRegex(design.DesignError, reason):
                self._design(*steps)
        self._design("setblock 0 0 0 stone", " /fill 1 0 0 256 0 0 air")

    def test_joins_fences_to_their_kind_gates_and_full_blocks(self):
        for step, side, linked in (
                ("setblock 1 0 0 oak_fence", "east", "true"),
                ("setblock 0 0 1 stone", "south", "true"),
                ("setblock 0 0 -1 glass", "north", "false"),
                ("setblock -1 0 0 oak_slab", "west", "false"),
                ("setblock 1 0 0 glass_pane", "east", "false"),
                ("setblock 1 0 0 oak_fence_gate[facing=north]", "east",
                 "true"),
                ("setblock 0 0 1 oak_fence_gate[facing=north]", "south",
                 "false")):
            with self.subTest(step=step):
                state = self._state(self._design(
                    "setblock 0 0 0 oak_fence", step), 0, 0, 0)
                self.assertEqual(state.pop(side), linked)
                self.assertEqual(set(state.values()), {"false"})

    def test_walls_have_a_post_except_in_a_straight_run(self):
        run = "fill 0 0 0 2 0 0 stone_wall"
        for more, middle in (([], ("low", "false")),
                             (["setblock 1 0 1 stone_wall"], ("low", "true")),
                             (["setblock 1 1 0 torch"], ("low", "true"))):
            with self.subTest(more=more):
                state = self._state(self._design(run, *more), 1, 0, 0)
                self.assertEqual((state["east"], state["up"]), middle)
        end = self._state(self._design(run), 0, 0, 0)
        self.assertEqual((end["west"], end["up"]), ("none", "true"))
        pane = self._state(self._design(
            "setblock 0 0 0 glass_pane", "setblock 1 0 0 stone_wall"), 0, 0, 0)
        self.assertEqual(pane["east"], "true")

    # As the game bends them: stairs at 0 0 0 that face north, and others.
    def test_bends_stairs_at_a_corner(self):
        for others, shape in (
                ([], "straight"),
                ([(0, -1, "west")], "outer_left"),
                ([(0, -1, "east")], "outer_right"),
                ([(0, -1, "south")], "straight"),
                ([(0, 1, "west")], "inner_left"),
                ([(0, 1, "east")], "inner_right"),
                # The row goes on beside them, so that there is no corner.
                ([(0, -1, "west"), (1, 0, "north")], "straight"),
                ([(0, -1, "west"), (-1, 0, "north")], "outer_left"),
                ([(0, 1, "west"), (-1, 0, "north")], "straight"),
                ([(0, 1, "west"), (1, 0, "north")], "inner_left")):
            with self.subTest(others=others):
                built = self._design("setblock 0 0 0 oak_stairs", *(
                    f"setblock {x} 0 {z} oak_stairs[facing={facing}]"
                    for x, z, facing in others))
                self.assertEqual(self._state(built, 0, 0, 0)["shape"], shape)
        built = self._design(
            "setblock 0 0 0 oak_stairs",
            "setblock 0 0 -1 oak_stairs[facing=west, half=top]")
        self.assertEqual(self._state(built, 0, 0, 0)["shape"], "straight")

    def test_halves_keep_stairs_and_slabs_above_an_empty_plate(self):
        built = self._design("setblock 0 0 0 oak_stairs[facing=east]",
                             "setblock 1 0 0 oak_slab[type=top]",
                             "setblock 2 0 0 glass", "setblock 3 0 0 torch",
                             "setblock 4 0 0 stone")
        halves = built.halves()
        self.assertEqual(halves.shape, (10, 2, 4))
        for south in (0, 1):
            self.assertEqual((halves[:, south] > 0).astype(int).tolist(), [
                [0, 0, 1, 0], [0, 0, 1, 1], [0, 0, 0, 1], [0, 0, 0, 1],
                [0, 0, 1, 1], [0, 0, 1, 1], [0, 0, 0, 0], [0, 0, 0, 0],
                [0, 0, 1, 1], [0, 0, 1, 1]])

    def test_halves_keep_south_and_up_apart(self):
        halves = self._design("setblock 0 0 0 stone",
                              "setblock 0 1 2 stone").halves()
        self.assertEqual(numpy.argwhere(halves)[:, 1:].max(axis=0).tolist(),
                         [5, 5])
        self.assertFalse(halves[:, 4:, :4].any())

    def test_halves_make_a_thin_block_whole(self):
        halves = self._design("setblock 0 0 0 oak_fence").halves()
        self.assertTrue(halves[:, :, 2:].all())

    def test_halves_keep_which_way_stairs_face(self):
        halves = self._design(
            "setblock 0 0 0 oak_stairs[facing=south]").halves()
        self.assertEqual(halves[:, :, 3].tolist(), [[0, 1], [0, 1]])
        halves = self._design(
            "setblock 0 0 0 oak_stairs[facing=south,half=top]").halves()
        self.assertEqual(halves[:, :, 2].tolist(), [[0, 1], [0, 1]])
        self.assertTrue(halves[:, :, 3].all())

    def test_turns_clockwise_with_all_that_points_somewhere(self):
        built = self._design("setblock 0 0 0 oak_stairs[facing=north]",
                             "setblock 1 0 0 log[axis=x]",
                             "setblock 0 0 2 stone",
                             "setblock 1 0 2 oak_fence", )
        built.turn(1)
        self.assertEqual(built.cells.shape, (3, 2, 1))
        self.assertEqual(built.names()[:, :, 0].tolist(), [
            ["stone", "oak_fence"], ["air", "air"], ["oak_stairs", "log"]])
        states = dict(built.palette)
        self.assertEqual(states["oak_stairs"]["facing"], "east")
        self.assertEqual(states["log"], {"axis": "z"})
        self.assertEqual({side for side, value in states["oak_fence"].items()
                          if value == "true"}, {"north"})
        # The test checks the module's private helper directly.
        # pylint: disable-next=protected-access
        turned = design._turned
        for key, value, expected in (
                ("rotation", "14", "2"), ("axis", "y", "y"),
                ("half", "top", "top"), ("shape", "north_south", "east_west"),
                ("shape", "east_west", "north_south"),
                ("shape", "south_east", "south_west"),
                ("shape", "north_east", "south_east"),
                ("shape", "ascending_west", "ascending_north"),
                ("shape", "outer_left", "outer_left"),
                ("orientation", "up_east", "up_south")):
            with self.subTest(key=key, value=value):
                self.assertEqual(turned({key: value}), {key: expected})

    def test_the_schematic_holds_every_block_and_state(self):
        # More than 128 kinds would need two bytes; so does a long palette.
        built = self._design("setblock 0 0 0 stone",
                             "setblock 1 2 3 oak_slab[type=top]")
        built.palette += [("filler", {"n": str(number)})
                          for number in range(200)]
        built.cells[0, 1, 0] = 150
        path = self.folder / "design.schem"
        built.write_schematic(path, (7, -8, 9))
        file = nbtlib.load(path)
        self.assertEqual(file.root_name, "Schematic")
        self.assertEqual([int(file[key]) for key in (
            "Version", "DataVersion", "Width", "Height", "Length",
            "PaletteMax")], [2, 4903, 2, 3, 4, 203])
        self.assertEqual(file["Offset"].tolist(), [7, -8, 9])
        names = {int(index): name for name, index in file["Palette"].items()}
        data, numbers, shift, number = file["BlockData"], [], 0, 0
        for byte in data:
            number |= (int(byte) & 127) << shift
            shift += 7
            if int(byte) & 128 == 0:
                numbers.append(number)
                shift = number = 0
        self.assertEqual(len(numbers), 24)
        self.assertEqual({index: names[number] for index, number
                          in enumerate(numbers) if number}, {
                              0: "minecraft:stone",
                              2: "minecraft:filler[n=147]",
                              23: "minecraft:oak_slab[type=top]"})


if __name__ == "__main__":
    unittest.main()
