"""Tests for placing.py, with the bot and world of fake_bot.py.

Run inside the image, as test_server.py says.
"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import nbtlib  # pylint: disable=import-error
import numpy
from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)

import assets
import design
import fake_bot
import fake_game
import placing

_LOW = (10, 64, 20)


class PlacingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        fake_game.write(self.folder)
        with assets.Assets(self.folder) as blocks:
            built = design.Design(
                ["fill 0 0 0 2 0 1 stone", "setblock 0 1 0 glass"], blocks)
        self.source = self.folder / "placed-a.schem"
        self.backup = self.folder / "before-a.schem"
        built.write_schematic(self.source, _LOW)
        self.names = built.names()
        self.world = {(10, 64, 20): "dirt", (12, 65, 21): "oak_log",
                      (11, 65, 20): "short_grass", (9, 64, 20): "gold_block"}
        self.bot = fake_bot.FakeBot(self.folder, dict(self.world))
        for name, value in (("_BOT", self.bot.server), ("_WAIT_S", 0.3),
                            ("_LOAD_S", 0),
                            ("_STEP_S", 0.01), ("LOCK", asyncio.Lock())):
            patch = mock.patch.object(placing, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    async def _place(self, clear=False, force=True):
        return await placing.place(
            self.source, self.backup, _LOW, self.names, clear=clear,
            force=force)

    def _left(self):
        """Return the blocks that are not air."""
        return {spot: name for spot, name in self.bot.blocks.items()
                if name != "air"}

    async def test_places_a_design_and_restores_what_stood_there(self):
        self.assertEqual(await self._place(), 7)
        stones = {(x, 64, z): "stone" for x in (10, 11, 12) for z in (20, 21)}
        self.assertEqual(self._left(), {
            **self.world, **stones, (10, 65, 20): "glass"})
        self.bot.blocks[11, 64, 21] = "chest"
        copy = self.folder / "removed-a.schem"
        self.assertEqual(await placing.restore(self.backup, copy, _LOW), 7)
        self.assertEqual(self._left(), self.world)
        self.assertEqual(placing.read(copy)[1, 1, 0], "chest")

    async def test_the_bot_goes_there_as_a_spectator_and_back(self):
        await self._place()
        self.assertEqual(self.bot.typed[:2], [
            "/gamemode spectator",
            "/execute in minecraft:overworld run tp @s 11 67 20"])
        self.assertEqual((self.bot.spot, self.bot.mode),
                         ((5, 70, 5), "survival"))
        self.assertEqual(self.bot.typed[-1], "/gamemode survival")

    async def test_a_bot_that_sinks_has_still_arrived(self):
        self.bot.sunk = 100
        self.assertEqual(await self._place(), 7)

    async def test_clearing_empties_the_rest_of_the_box_only(self):
        self.assertEqual(await self._place(clear=True), 9)
        self.assertNotIn((12, 65, 21), self._left())
        self.assertNotIn((11, 65, 20), self._left())
        self.assertIn((9, 64, 20), self._left())

    async def test_refuses_when_blocks_are_in_the_way(self):
        for clear, reason in ((False, "^1 blocks .*: 1 dirt. Nothing"),
                              (True, "^2 blocks .*: 1 dirt, 1 oak_log.")):
            with self.subTest(clear=clear), \
                    self.assertRaisesRegex(placing.PlacingError, reason):
                await self._place(clear=clear, force=False)
            self.assertEqual(self._left(), self.world)
            self.assertFalse(self.backup.exists())
            self.assertEqual(self.bot.mode, "survival")
        del self.bot.blocks[10, 64, 20]
        self.assertEqual(await self._place(force=False), 7)

    async def test_waits_for_a_schematic_that_loads_slowly(self):
        self.bot.slow = 3
        await self._place()
        self.assertEqual(self.bot.blocks[10, 65, 20], "glass")

    async def test_changes_nothing_without_a_saved_copy(self):
        self.bot.corners["//pos2"] = _LOW  # Left from an earlier use.
        for broken, reason in (("//pos2", "another place, so nothing"),
                               ("//schem save", "no copy .*, so nothing"),
                               ("/execute", "could not go there")):
            self.bot.broken = (broken,)
            with self.subTest(broken=broken), \
                    self.assertRaisesRegex(placing.PlacingError, reason):
                await self._place()
            self.assertEqual(self._left(), self.world)
            self.assertNotIn("//paste -oa", self.bot.typed)
            self.assertFalse(self.backup.exists())

    async def test_says_so_when_the_paste_does_nothing(self):
        self.bot.broken = ("//paste",)
        with self.assertRaisesRegex(placing.PlacingError, "did not change"):
            await self._place()
        self.assertTrue(self.backup.exists())
        self.assertEqual(self.bot.mode, "survival")

    async def test_pastes_what_was_there_when_nothing_loads(self):
        self.bot.broken = ("//schem load",)
        with self.assertRaisesRegex(placing.PlacingError, "did not change"):
            await self._place()
        self.assertEqual(self._left(), self.world)

    async def test_pastes_also_blocks_that_may_only_face_another_way(self):
        await self._place()
        self.bot.typed.clear()
        self.assertEqual(await self._place(), 0)
        self.assertEqual(self.bot.typed.count("//paste -oa"), 1)

    async def test_what_people_put_there_is_in_the_way(self):
        for name in ("stone", "rail", "torch", "oak_sign", "poppy", "water",
                     "grass_block", "snow_block"):
            self.bot.blocks[10, 64, 20] = name
            with self.subTest(name=name), self.assertRaisesRegex(
                    placing.PlacingError, f"1 {name}"):
                await self._place(force=False)

    async def test_says_what_the_bot_says_when_it_is_not_in_the_game(self):
        with mock.patch.object(self.bot, "spot", ("a", 0, "c")), \
                self.assertRaisesRegex(placing.PlacingError, "not in the g"):
            await self._place()

    async def test_says_so_when_minecraft_mcp_is_off(self):
        with mock.patch.object(placing, "_BOT", "http://127.0.0.1:9/mcp"), \
                self.assertRaisesRegex(placing.PlacingError,
                                       "minecraft-mcp failed"):
            await self._place()

    async def test_the_bot_gets_its_own_game_mode_back(self):
        self.bot.mode = "creative"
        await self._place()
        self.assertEqual(self.bot.mode, "creative")
        self.bot.mode = "?"
        with self.assertRaisesRegex(placing.PlacingError, "mode is unknown"):
            await self._place()

    async def test_the_first_failure_is_the_one_told(self):
        self.bot.broken = ("//schem save", "/execute in minecraft:overworld "
                           "run tp @s 5")
        with self.assertRaisesRegex(placing.PlacingError, "saved no copy"):
            await self._place()

    async def test_says_what_the_bot_says_when_a_tool_fails(self):
        def fail() -> str:
            raise ToolError("not connected")
        self.bot.server.remove_tool("get-position")
        self.bot.server.tool(name="get-position")(fail)
        with self.assertRaisesRegex(placing.PlacingError,
                                    "^BotBuilder: .*not connected"):
            await self._place()

    async def test_a_strange_answer_about_a_block_is_no_block(self):
        def look(x: int, y: int, z: int) -> str:
            return f"Chunk of {x} {y} {z} is not loaded"
        self.bot.server.remove_tool("get-block-info")
        self.bot.server.tool(name="get-block-info")(look)
        with self.assertRaisesRegex(placing.PlacingError, "did not change"):
            await self._place()

    async def test_looks_at_a_few_of_many_blocks_near_the_bot(self):
        with assets.Assets(self.folder) as blocks:
            built = design.Design(["fill 0 0 0 99 0 9 stone"], blocks)
            built.write_schematic(self.source, _LOW)
        self.names = built.names()
        self.assertEqual(await self._place(), 1000)
        self.assertEqual(len(self.bot.seen), 8)
        self.assertLess(max(abs(x - 60) for x, _, _ in self.bot.seen), 30)

    async def test_wants_most_of_the_blocks_it_looks_at(self):
        for lost, enough in ((3, True), (4, False)):
            self.bot.lost = {(x, 64, z) for x in (10, 11, 12)
                             for z in (20, 21)}
            self.bot.lost = set(sorted(self.bot.lost)[:lost])
            self.bot.blocks = dict(self.world)
            with self.subTest(lost=lost):
                if enough:
                    await self._place()
                else:
                    with self.assertRaisesRegex(placing.PlacingError,
                                                "did not change"):
                        await self._place()

    async def test_says_so_when_the_saved_copy_is_damaged(self):
        await self._place()
        self.backup.write_bytes(self.backup.read_bytes()[:40])
        with self.assertRaisesRegex(placing.PlacingError, "cannot read bef"):
            await placing.restore(self.backup, self.folder / "c.schem", _LOW)

    async def test_reads_indexes_of_two_bytes(self):
        path = self.folder / "long.schem"
        nbtlib.File({
            "Width": nbtlib.Short(3), "Height": nbtlib.Short(1),
            "Length": nbtlib.Short(1),
            "Palette": nbtlib.Compound({
                "minecraft:air": nbtlib.Int(0),
                "minecraft:log[axis=x]": nbtlib.Int(300),
                "minecraft:stone": nbtlib.Int(1)}),
            "BlockData": nbtlib.ByteArray(numpy.array(
                [1, 300 & 127 | 128, 300 >> 7, 0], "u1").astype("i1")),
        }, gzipped=True).save(path)
        self.assertEqual(placing.read(path).ravel().tolist(),
                         ["stone", "log", "air"])


if __name__ == "__main__":
    unittest.main()
