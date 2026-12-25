"""Tests of bin/minecraft-live-push, without a Minecraft server.

Run in this folder: python3 -m unittest test_push
"""
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

# pylint: disable=protected-access

PATH = pathlib.Path(__file__).parents[3] / "bin/minecraft-live-push"
LOADER = importlib.machinery.SourceFileLoader("push", str(PATH))
push = importlib.util.module_from_spec(
    importlib.util.spec_from_loader("push", LOADER))
LOADER.exec_module(push)

AREA = {"name": "city", "from_x": -2, "from_z": 0, "to_x": 1, "to_z": 1}
CITY, WILD = (0, 0), (32, 0)
BOTS = {"Qwen", "BotBuilder"}


class ChooseTest(unittest.TestCase):
    def test_the_edges_of_the_area(self):
        for wanted, at in ((True, (-32, 0)), (False, (-32.1, 0)),
                           (True, (31.9, 31.9)), (False, (32, 0)),
                           (False, (0, 32)), (False, (0, -0.1))):
            with self.subTest(at=at):
                self.assertEqual(push.inside(at, AREA), wanted)

    def test_whom_to_follow(self):
        for wanted, where, now in (
                (None, {}, None),
                (None, {"Abe": CITY, "Qwen": CITY}, None),
                ("Qwen", {"Qwen": WILD}, None),
                # a person before a bot, and also when they are in the city
                ("Abe", {"Abe": WILD, "Qwen": WILD, "Eve": CITY}, "Qwen"),
                (None, {"Abe": CITY, "Qwen": WILD}, "Qwen"),
                # the one followed is kept, until back in the city or gone
                ("Zoe", {"Abe": WILD, "Zoe": WILD}, "Zoe"),
                ("Abe", {"Abe": WILD, "Zoe": CITY}, "Zoe"),
                ("Abe", {"Abe": WILD}, "Zoe")):
            with self.subTest(where=where, now=now):
                self.assertEqual(push.choose(where, AREA, BOTS, now), wanted)


class ServerTest(unittest.TestCase):
    def answer(self, replies):
        return mock.patch.object(push, "command", side_effect=replies.get)

    def test_players_of_the_overworld(self):
        with self.answer({
                "list": "There are 3 of a max of 20 players online: "
                        "Abe, Zoe, Al\n",
                "data get entity Abe Dimension":
                    'Abe has: "minecraft:overworld"',
                "data get entity Abe Pos": "Abe has: [-41.5d, 69.0d, 4.2E-4d]",
                "data get entity Al Dimension":
                    'Al has: "minecraft:overworld"',
                "data get entity Al Pos": "No entity was found",
                "data get entity Zoe Dimension":
                    'Zoe has: "minecraft:the_nether"'}):
            self.assertEqual(push.players(), {"Abe": (-41.5, 0.00042)})
        with self.answer({
                "list": "There are 0 of a max of 20 players online: \n"}):
            self.assertEqual(push.players(), {})

    def test_the_player_followed_is_not_the_city(self):
        city = "Currently Recording Chunks:\n[name = city, length = 1]\n"
        head = "Replay Status:\n"
        for wanted, status in (
                (None, head + city),
                ("Abe", head + "Currently Recording Players:\n"
                 "[name = Abe, length = 1]\n" + city)):
            with self.subTest(wanted=wanted), \
                    self.answer({"replay status": status}):
                self.assertEqual(push.followed(), wanted)


class RoundTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name)
        self.write("area.json",
                   json.dumps({"chunks": [{"name": "nether"}, AREA]}))
        self.write("config/npcs.json", '{"npcs": [{"name": "Qwen"}]}')
        self.city = self.write("chunks/city/1.zip")
        self.write("chunks/city/2.zip", age=0)
        self.sent, self.commands = [], []

    def write(self, name, text="", age=60):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        then = path.stat().st_mtime - age
        os.utime(path, (then, then))
        return path

    def round(self, where, now):
        def send(paths, *options):
            self.assertTrue(paths)
            self.assertEqual(options, ("--remove-source-files",))
            self.sent += [path.name for path in paths]
        with mock.patch.multiple(
                push, _AREA=self.root / "area.json", _BOTS=self.root,
                _RECORDINGS=self.root, players=lambda: where,
                followed=lambda: now, send=send,
                command=self.commands.append), mock.patch("builtins.print"):
            push.main()

    def test_the_city_is_sent(self):
        self.round({"Abe": CITY}, None)
        self.assertEqual(self.sent, ["1.zip"])
        self.assertEqual(self.commands, [])

    def test_nothing_is_sent_when_nothing_is_ready(self):
        self.city.unlink()
        self.round({"Abe": CITY}, None)
        self.assertEqual(self.sent, [])

    def test_a_person_takes_over_from_a_bot(self):
        self.write("players/uuid/3.zip")
        self.round({"Abe": WILD, "Qwen": WILD}, "Qwen")
        self.assertEqual(self.commands, ["replay stop players Qwen",
                                         "replay start players Abe"])
        self.assertIn("3.zip", self.sent)
        self.assertFalse(self.city.exists())

    def test_botbuilder_is_no_person(self):
        self.round({"BotBuilder": CITY, "Qwen": WILD}, None)
        self.assertEqual(self.commands, ["replay start players Qwen"])

    def test_the_city_is_not_sent_from_the_first_to_the_last_round_away(self):
        for where, now, commands in (
                (WILD, None, ["replay start players Abe"]),
                (WILD, "Abe", []),
                (CITY, "Abe", ["replay stop players Abe"])):
            with self.subTest(where=where, now=now):
                self.city.write_text("")
                os.utime(self.city, (0, 0))
                self.commands.clear()
                self.round({"Abe": where}, now)
                self.assertEqual(self.commands, commands)
                self.assertEqual(self.sent, [])
                self.assertFalse(self.city.exists())

    def test_the_last_piece_away_goes_before_the_city(self):
        self.write("players/uuid/3.zip")
        self.round({"Abe": CITY}, None)
        self.assertIn("3.zip", self.sent)
        self.assertNotIn("1.zip", self.sent)


class ProgramsTest(unittest.TestCase):
    def test_command_drops_the_colours(self):
        with mock.patch("subprocess.run") as run:
            run.return_value.stdout = "\x1b[0;31mHi\x1b[0m\n"
            self.assertEqual(push.command("replay status"), "Hi\n")
        self.assertEqual(run.call_args[0][0][-3:],
                         ["rcon-cli", "replay", "status"])

    def test_send_copies_files_to_the_target(self):
        with mock.patch("subprocess.run") as run:
            push.send([pathlib.Path("/a"), pathlib.Path("/b")], "--option")
        words = run.call_args[0][0]
        self.assertEqual(words[-4:], ["--", "/a", "/b", push._TARGET])
        self.assertIn("--option", words)
        self.assertTrue(run.call_args[1]["check"])


if __name__ == "__main__":
    unittest.main()
