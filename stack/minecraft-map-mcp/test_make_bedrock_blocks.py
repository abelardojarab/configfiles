"""Tests for make_bedrock_blocks.py and the table it made.

Run inside the image, as test_server.py says.
"""

import contextlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import nbtlib  # pylint: disable=import-error

import make_bedrock_blocks


def _report(blocks):
    """Return the game's report of {name: [properties, the default last]}."""
    numbers = iter(range(99))
    return {f"minecraft:{name}": {"states": [
        {"id": next(numbers), "properties": state,
         **({"default": True} if state is states[-1] else {})}
        for state in states]} for name, states in blocks.items()}


class TableTest(unittest.TestCase):
    def test_the_state_most_like_the_default_wins(self):
        rows = make_bedrock_blocks.table([
            {"bedrock_identifier": "wooden_door",
             "state": {"open_bit": is_open}}
            for is_open in (1, 1, 0, 0)], _report({"oak_door": [
                {"open": opened, "powered": powered}
                for opened in ("true", "false")
                for powered in ("true", "false")]}))
        self.assertEqual(rows, {"wooden_door": [
            [{"open_bit": 0}, "oak_door[open=false,powered=false]"],
            [{"open_bit": 1}, "oak_door[open=true,powered=false]"]]})

    def test_keeps_only_the_properties_a_design_needs(self):
        links = {"north": "true", "east": "true", "south": "true",
                 "west": "true"}
        for name, state, bedrock, row in (
                ("oak_fence", {**links, "waterlogged": "true"},
                 {"minecraft:connection_north": 1}, [{}, "oak_fence"]),
                ("glass_pane", links, {}, [{}, "glass_pane"]),
                ("iron_bars", links, {}, [{}, "iron_bars"]),
                ("stone_wall", {**links, "up": "true"}, {},
                 [{}, "stone_wall"]),
                ("vine", {"north": "true"}, {"vine_direction_bits": 4},
                 [{"vine_direction_bits": 4}, "vine[north=true]"]),
                ("oak_leaves", {"distance": "7", "persistent": "true"},
                 {"persistent_bit": 1, "update_bit": 0},
                 [{"persistent_bit": 1}, "oak_leaves[persistent=true]"]),
                ("oak_stairs", {"half": "top", "shape": "inner_left",
                                "waterlogged": "false"},
                 {"minecraft:corner": "inner_left"},
                 [{}, "oak_stairs[half=top]"]),
                ("rail", {"shape": "east_west"}, {"rail_direction": 1},
                 [{"rail_direction": 1}, "rail[shape=east_west]"]),
                ("chest", {"facing": "north"},
                 {"minecraft:cardinal_direction": "north"},
                 [{"cardinal_direction": "north"}, "chest[facing=north]"]),
                ("jukebox", {"playlist_mode": "false"}, {},
                 [{}, "jukebox"])):
            with self.subTest(name=name):
                self.assertEqual(make_bedrock_blocks.table(
                    [{"state": bedrock}], _report({name: [state]})),
                                 {name: [row]})

    def test_leaves_out_what_bedrock_does_not_have(self):
        self.assertEqual(make_bedrock_blocks.table(
            [{"bedrock_identifier": "unknown"}], _report({"a": [{}]})), {})

    def test_refuses_files_of_different_versions(self):
        with self.assertRaisesRegex(SystemExit, "different versions"):
            make_bedrock_blocks.table([], _report({"stone": [{}]}))

    def test_reads_geysers_jar_and_prints_a_block_a_line(self):
        with tempfile.TemporaryDirectory() as name:
            jar, report, mappings = (Path(name) / file for file in (
                "Geyser.jar", "blocks.json", "blocks.nbt"))
            nbtlib.File({"bedrock_mappings": nbtlib.List[nbtlib.Compound]([
                nbtlib.Compound({"state": nbtlib.Compound({
                    "pillar_axis": nbtlib.String(axis)})})
                for axis in "xy"])}, gzipped=True).save(mappings)
            with zipfile.ZipFile(jar, "w") as archive:
                archive.write(mappings, "mappings/blocks.nbt")
            report.write_text(json.dumps(_report({"log": [
                {"axis": "x"}, {"axis": "y"}]})), encoding="utf-8")
            with mock.patch.object(sys, "argv", ["", str(jar), str(report)]), \
                    contextlib.redirect_stdout(io.StringIO()) as printed:
                make_bedrock_blocks.main()
        self.assertEqual(
            printed.getvalue(), '{"log":[[{"pillar_axis":"y"},"log[axis=y]"],'
            '[{"pillar_axis":"x"},"log[axis=x]"]]}\n')

    def test_the_table_knows_what_a_player_builds_with(self):
        path = Path(__file__).with_name("bedrock_blocks.json")
        rows = json.loads(path.read_text(encoding="utf-8"))
        self.assertGreater(len(rows), 1300)
        for name, java in (("grass_block", "grass_block"),
                           ("normal_stone_stairs", "stone_stairs"),
                           ("lit_furnace", "furnace"),
                           ("wooden_door", "oak_door")):
            self.assertEqual({block.partition("[")[0]
                              for _, block in rows[name]}, {java})
        self.assertIn([{"cardinal_direction": "west", "door_hinge_bit": 0,
                        "open_bit": 1, "upper_block_bit": 0},
                       "oak_door[facing=south,half=lower,hinge=left,"
                       "open=true,powered=false]"], rows["wooden_door"])


if __name__ == "__main__":
    unittest.main()
