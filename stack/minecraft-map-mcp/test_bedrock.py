"""Tests for bedrock.py.

Run inside the image, as test_server.py says.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import nbtlib  # pylint: disable=import-error
import numpy

import assets
import bedrock
import design
import fake_game

_STATES = {bool: nbtlib.Byte, int: nbtlib.Int, str: nbtlib.String}


def write(path, size, palette, first, second=None, entities=None):
    """Write a structure as Bedrock does.

    palette lists (name, states); first and second are its two layers, an
    index for each block by x, then y, then z.
    """
    first = nbtlib.List[nbtlib.Int](first)
    second = nbtlib.List[nbtlib.Int](second or [-1] * len(first))
    nbtlib.File({
        "format_version": nbtlib.Int(1),
        "size": nbtlib.List[nbtlib.Int](size),
        "structure": nbtlib.Compound({
            "block_indices": nbtlib.List[nbtlib.List[nbtlib.Int]](
                [first, second]),
            "entities": nbtlib.List[nbtlib.Compound]([]),
            "palette": nbtlib.Compound({"default": nbtlib.Compound({
                "block_palette": nbtlib.List[nbtlib.Compound]([
                    nbtlib.Compound({
                        "name": nbtlib.String(f"minecraft:{name}"),
                        "states": nbtlib.Compound({
                            key: _STATES[type(value)](value)
                            for key, value in states.items()}),
                        "version": nbtlib.Int(18168865)})
                    for name, states in palette]),
                "block_position_data": nbtlib.Compound({
                    str(number): nbtlib.Compound({
                        "block_entity_data": nbtlib.Compound(entity)})
                    for number, entity in (entities or {}).items()})})})}),
        "structure_world_origin": nbtlib.List[nbtlib.Int]([0, 0, 0]),
    }, byteorder="little").save(path)


class StepsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.path = Path(folder.name) / "house.mcstructure"
        fake_game.write(Path(folder.name))
        cls.blocks = assets.Assets(folder.name)
        cls.addClassCleanup(cls.blocks.__exit__)

    def _steps(self, *structure, **more):
        write(self.path, *structure, **more)
        return bedrock.steps(self.path, self.blocks)

    def test_reads_x_then_y_then_z_and_leaves_out_air_and_voids(self):
        steps, missing = self._steps(
            [2, 3, 4], [("stone", {}), ("air", {}), ("glass", {})],
            [0] + [1] * 10 + [2] + [-1] * 11 + [0])
        self.assertEqual(sorted(steps), [
            "fill 0 0 0 0 0 0 stone", "fill 0 2 3 0 2 3 glass",
            "fill 1 2 3 1 2 3 stone"])
        self.assertFalse(missing)

    def test_covers_any_blocks_with_few_boxes(self):
        steps, _ = self._steps([4, 5, 6], [("stone", {})], [0] * 120)
        self.assertEqual(steps, ["fill 0 0 0 3 4 5 stone"])
        numbers = numpy.random.default_rng(2).integers(-1, 2, (5, 6, 7))
        steps, _ = self._steps([5, 6, 7], [("stone", {}), ("glass", {})],
                               numbers.ravel().tolist())
        found = numpy.full((5, 6, 7), -1)
        for step in steps:
            words = step.split()
            low, high = (numpy.array(words[start:start + 3], int)
                         for start in (1, 4))
            box = tuple(map(slice, low, high + 1))
            self.assertTrue((found[box] == -1).all())
            found[box] = ["stone", "glass"].index(words[7])
        self.assertTrue((found == numbers).all())
        self.assertGreater(design.Design(steps, self.blocks).cells.sum(), 0)

    def test_turns_states_into_those_of_java(self):
        for name, states, java in (
                ("oak_stairs", {"weirdo_direction": 1, "upside_down_bit": True},
                 "oak_stairs[facing=west,half=top,shape=straight]"),
                ("oak_slab", {"minecraft:vertical_half": "top"},
                 "oak_slab[type=top]"),
                ("oak_double_slab", {}, None),
                # A property of another version of Bedrock is no hindrance.
                ("oak_slab", {"minecraft:vertical_half": "top", "new": 1},
                 "oak_slab[type=top]"),
                # As older files say it.
                ("fence", {"wood_type": "oak"},
                 "oak_fence[east=false,north=false,south=false,west=false]"),
                ("yellow_wool", {}, None), ("no_such_block", {}, None)):
            with self.subTest(name=name, states=states):
                steps, missing = self._steps([1, 1, 1], [(name, states)], [0])
                self.assertEqual(
                    steps, [f"fill 0 0 0 0 0 0 {java}"] if java else [])
                self.assertEqual(missing, {} if java else {name: 1})

    def test_takes_the_nearest_number_that_java_has(self):
        for name, states, java in (
                ("beetroot", {"growth": 6}, "beetroots[age=3]"),
                ("beetroot", {"growth": 2}, "beetroots[age=1]"),
                ("beetroot", {"growth": "full"}, "beetroots[age=0]"),
                ("cauldron", {"cauldron_liquid": "water", "fill_level": 5},
                 "water_cauldron[level=2]"),
                ("cauldron", {"cauldron_liquid": 1, "fill_level": 0},
                 "cauldron"),
                ("cauldron", {"cauldron_liquid": "lava", "fill_level": 3},
                 "lava_cauldron")):
            with self.subTest(name=name, states=states):
                write(self.path, [1, 1, 1], [(name, states)], [0])
                self.assertEqual(bedrock.steps(self.path, mock.Mock(
                    state=lambda text: (text, {})))[0],
                                 [f"fill 0 0 0 0 0 0 {java}"])

    def test_ignores_a_property_that_does_not_count_for_the_block(self):
        keys = ("hanging", "attached_bit", "ground_sign_direction")
        for *numbers, java in (
                (0, 0, 0, "wall_hanging_sign[facing=east]"),
                (0, 1, 0, "wall_hanging_sign[facing=east]"),
                (1, 0, 0, "attached=false,rotation=12]"),
                (1, 1, 11, "attached=true,rotation=11]")):
            state = dict(zip(keys, numbers), facing_direction=5)
            self._check("oak_hanging_sign", state, java)
        self._check("icicle", {"hanging": 0, "attached_bit": 1,
                               "dripstone_thickness": "tip"},
                    "[attached=true,thickness=tip,vertical_direction=up]")
        for level, java in ((0, " cauldron"), (6, " lava_cauldron")):
            self._check("cauldron", {"cauldron_liquid": "lava",
                                     "fill_level": level}, java)

    def _check(self, name, state, java):
        """Check how the Java block of a Bedrock block ends."""
        with self.subTest(name=name, state=state):
            write(self.path, [1, 1, 1], [(name, state)], [0])
            step, = bedrock.steps(self.path, mock.Mock(
                state=lambda text: (text, {})))[0]
            self.assertEqual(step[-len(java):], java)

    def test_words_count_first_then_how_many_differ_then_how_far(self):
        for state, *choices in (
                ({"kind": "a", "one": 0, "two": 0},
                 {"kind": "b", "one": 0, "two": 0},
                 {"kind": "a", "one": 1, "two": 1}),
                ({"one": 0, "two": 0}, {"one": 1, "two": 1},
                 {"one": 0, "two": 5}),
                ({"one": 3}, {"one": 0}, {"one": 4})):
            with self.subTest(state=state):
                # pylint: disable-next=protected-access
                self.assertEqual(bedrock._java("block", state, {"block": [
                    [choice, number] for number, choice
                    in enumerate(choices)]}), 1)

    def test_finds_the_new_names_of_old_blocks(self):
        blocks = mock.Mock(state=lambda text: (text, {}))
        for name, states, java in (
                ("planks", {"wood_type": "dark_oak"}, "dark_oak_planks"),
                ("log2", {"pillar_axis": "x", "new_log_type": "acacia"},
                 "acacia_log[axis=x]"),
                ("wood", {"wood_type": "oak", "stripped_bit": 1,
                          "pillar_axis": "y"}, "stripped_oak_wood[axis=y]"),
                ("wooden_slab", {"wood_type": "oak", "top_slot_bit": 1},
                 "oak_slab[type=top]"),
                ("wooden_slab", {"wood_type": "oak", "top_slot_bit": 0},
                 "oak_slab[type=bottom]"),
                ("stained_glass", {"color": "silver"},
                 "light_gray_stained_glass"),
                ("stone", {"stone_type": "granite"}, "granite"),
                ("dirt", {"dirt_type": "normal"}, "dirt"),
                ("sandstone", {"sand_stone_type": "cut"}, "cut_sandstone"),
                ("cobblestone_wall", {"wall_block_type": "cobblestone"},
                 "cobblestone_wall"),
                ("chest", {"facing_direction": 4},
                 "chest[facing=west,type=single]"),
                ("chest", {"direction": 3}, "chest[facing=east,type=single]"),
                ("chest", {"cardinal_direction": "south", "direction": 3},
                 "chest[facing=south,type=single]"),
                ("chest", {"cardinal_direction": "south",
                           "facing_direction": 4},
                 "chest[facing=south,type=single]"),
                ("barrel", {"facing_direction": 1, "open_bit": 0},
                 "barrel[facing=up,open=false]"),
                ("structure_block", {"structure_block_type": "corner"},
                 "structure_block[mode=corner]"),
                ("grass", {}, "grass_block[snowy=false]"), ("chain", {}, None)):
            with self.subTest(name=name, states=states):
                write(self.path, [1, 1, 1], [(name, states)], [0])
                steps, missing = bedrock.steps(self.path, blocks)
                self.assertFalse(missing)
                self.assertIn(java or "iron_chain", steps[0])
                if java:
                    self.assertEqual(steps[0].split()[-1], java)

    def test_reports_a_kind_of_block_that_it_does_not_know(self):
        for name, states in (
                ("cobblestone_wall", {"wall_block_type": "andesite"}),
                ("bed", {"bed_type": "bunk"}),
                ("planks", {"wood_type": "plastic"})):
            with self.subTest(name=name):
                write(self.path, [1, 1, 1], [(name, states)], [0])
                self.assertEqual(bedrock.steps(self.path, mock.Mock(
                    state=lambda text: (text, {}))), ([], {name: 1}))

    def test_the_old_kinds_of_block_are_all_in_the_table(self):
        rows = json.loads(Path(bedrock.__file__).with_name(
            "bedrock_blocks.json").read_text(encoding="utf-8"))
        # The test checks the module's private table directly.
        # pylint: disable-next=protected-access
        for kinds in bedrock._OLD_KINDS.values():
            self.assertLessEqual(set(kinds.values()), set(rows))

    def test_the_second_layer_holds_water(self):
        blocks = mock.Mock(wraps=self.blocks)
        blocks.state = lambda text: (text, {"waterlogged": "false"})
        write(self.path, [3, 1, 1], [
            ("stone", {}), ("snow_layer", {}), ("water", {})], [0, 0, 0],
              [2, -1, 1])
        steps, _ = bedrock.steps(self.path, blocks)
        self.assertEqual(steps, [
            "fill 0 0 0 0 0 0 stone[waterlogged=true]",
            "fill 1 0 0 2 0 0 stone[waterlogged=false]"])
        # A block that cannot hold water.
        write(self.path, [1, 1, 1], [("stone", {}), ("water", {})], [0], [1])
        self.assertEqual(bedrock.steps(self.path, self.blocks)[0],
                         ["fill 0 0 0 0 0 0 stone"])

    def test_beds_and_banners_get_their_colour(self):
        blocks = mock.Mock()
        blocks.state = lambda text: (text.partition("[")[0], {})
        write(self.path, [7, 1, 1], [
            ("bed", {}), ("standing_banner", {}), ("wall_banner", {})],
              [0, 0, 1, 1, 0, 1, 2], entities={
                  6: {"Base": nbtlib.Int(4)},
                  0: {"color": nbtlib.Byte(0)}, 1: {"color": nbtlib.Byte(11)},
                  2: {"Base": nbtlib.Int(15)}, 3: {"Base": nbtlib.Int(1)}})
        steps, _ = bedrock.steps(self.path, blocks)
        self.assertEqual([step.split()[-1] for step in steps], [
            "white_bed", "blue_bed", "white_banner", "red_banner", "red_bed",
            "white_banner", "blue_wall_banner"])

    def test_refuses_a_colour_or_direction_that_is_none(self):
        for name, states, entity in (
                ("bed", {}, {"color": nbtlib.Byte(16)}),
                ("bed", {}, {"color": nbtlib.Byte(-1)}),
                ("wall_banner", {}, {"Base": nbtlib.String("red")}),
                ("chest", {"direction": 4}, {})):
            with self.subTest(name=name, entity=entity), \
                    self.assertRaisesRegex(bedrock.BedrockError,
                                           "the structure has .* where one"):
                self._steps([1, 1, 1], [(name, states)], [0],
                            entities={0: entity})

    def test_reads_a_file_without_data_of_blocks(self):
        write(self.path, [1, 1, 1], [("stone", {})], [0], entities={0: {}})
        file = nbtlib.load(self.path, byteorder="little")
        palette = file["structure"]["palette"]["default"]
        for data, key in ((palette["block_position_data"]["0"],
                           "block_entity_data"),
                          (palette, "block_position_data")):
            del data[key]
            file.save()
            with self.subTest(key=key):
                self.assertEqual(bedrock.steps(self.path, self.blocks)[0],
                                 ["fill 0 0 0 0 0 0 stone"])

    def test_says_so_when_a_file_is_something_else(self):
        write(self.path, [1, 1, 1], [("stone", {})], [0])
        good = self.path.read_bytes()
        write(self.path, [1, 1, 1], [("stone", {})], [1])
        beyond = self.path.read_bytes()
        self.path.write_bytes(good)
        file = nbtlib.load(self.path, byteorder="little")
        del file["structure"]["block_indices"][1]
        file.save()
        one_layer = self.path.read_bytes()
        shapes = []
        for size in ([1, 1], [1, 1, 1, 1], [-1, 1, 1]):
            write(self.path, size, [("stone", {})], [0])
            shapes.append(self.path.read_bytes())
        for data in (b"", b"text", good[:60], beyond, one_layer, *shapes):
            self.path.write_bytes(data)
            with self.subTest(data=data[:9]), self.assertRaisesRegex(
                    bedrock.BedrockError, "house.mcstructure is not a"):
                bedrock.steps(self.path, self.blocks)


if __name__ == "__main__":
    unittest.main()
