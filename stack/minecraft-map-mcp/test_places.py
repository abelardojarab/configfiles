"""Tests for places.py, on files laid out as ai-bots writes them.

Run inside the image, as test_server.py says.
"""

import json
import tempfile
import unittest
from pathlib import Path

import places

_FILES = {
    "places.json": {
        "science tower": {"x": 35, "y": 69, "z": 28,
                          "aliases": ["library", "planetarium"]},
        "planetarium": {"x": 1, "y": 69, "z": 1, "source": "sign"},
        "abe's house": {"x": 5, "y": 69, "z": 5, "source": "sign"},
        "abe house": {"x": -41, "y": 69, "z": 30},
        "***": {"x": 9, "y": 69, "z": 9},
        "the abe house": {"x": 6, "y": 69, "z": 6, "source": "sign"},
        "qwen house": {"x": -30, "y": 72, "z": 38, "source": "ai"},
        "house for rent": {"x": 2, "y": 69, "z": 2, "source": "sign"},
        "butcher lives here": {"x": 3, "y": 69, "z": 3, "source": "sign"},
        "titanic": {"x": 64, "y": 69, "z": 32, "aliases": ["ship"]},
        "mine": {"x": -194, "y": 69, "z": 66},
        "old mine": {"x": 7, "y": 69, "z": 7},
        "library steps": {"x": 8, "y": 69, "z": 8}},
    "config/areas.json": {
        "_about": "rooms",
        "abe house": {"aliases": ["abes house"], "areas": {}},
        "science tower": {"aliases": ["space needle"], "areas": {
            "door": {"x": 30, "y": 62, "z": 28},
            "top": {"x": 36, "y": 140, "z": 40},
            "cellar": {"x": 90, "y": 61, "z": 90}}},
        "mine": {"aliases": [], "areas": {
            "tunnel": {"x": -259, "y": 13, "z": 61}}}},
    "config/behaviors.json": {"freeRoam": [
        {"name": "Titanic", "x1": 62, "x2": 94, "z1": -22, "z2": 42}]},
    "structures.json": {"structures": [
        {"name": "Highmarch", "x": -300, "y": 62, "z": -260},
        {"name": "Trial Vaults", "x": -200, "y": 61, "z": -300},
        {"name": "village far away", "x": -704, "y": None, "z": 64}]},
    "state.json": {"playerHome": {"x": -33, "y": 69, "z": 33}},
}


class PlacesTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        (self.folder / "config").mkdir()
        for name, content in _FILES.items():
            self._write(name, content)

    def _write(self, name, content):
        (self.folder / name).write_text(json.dumps(content), encoding="utf-8")

    def test_finds_a_place_by_name_alias_or_words(self):
        for query, name in (
                ("science tower", "science tower"),
                ("The Science-Tower", "science tower"),
                ("Abe's House", "abe house"), ("abes house", "abe house"),
                ("space needle", "science tower"),
                (" (Science Tower)! ", "science tower"), ("ship", "titanic"),
                ("Sc\u00efence Tower", "science tower"),
                # A whole name or alias beats a part of another.
                ("mine", "mine"),
                ("library", "science tower"), ("tower", "science tower"),
                # An alias beats a sign that says the same.
                ("planetarium", "science tower"),
                ("butcher", "butcher lives here"),
                ("player house", "player house")):
            with self.subTest(query=query):
                self.assertEqual(places.find(self.folder, query)[0], name)

    def test_says_what_a_name_may_mean(self):
        with self.assertRaisesRegex(places.PlaceError,
                                    "may be any of: abe house, qwen house, "
                                    "player house$"):
            places.find(self.folder, "house")
        with self.assertRaisesRegex(places.PlaceError, "no place is called"):
            places.find(self.folder, "airport")
        for query in ("", " ", "***"):
            with self.subTest(query=query), \
                    self.assertRaisesRegex(places.PlaceError, "not a name"):
                places.find(self.folder, query)

    def test_moves_a_place_to_the_middle_of_its_rooms_on_the_surface(self):
        _, tower = places.find(self.folder, "science tower")
        self.assertEqual((tower.x, tower.y, tower.z), (33, 69, 34))
        self.assertEqual(tower.area, (22, 20, 23, 29))
        self.assertTrue(tower.is_building)
        _, mine = places.find(self.folder, "mine")
        self.assertEqual((mine.x, mine.z, mine.area), (-194, 66, None))

    def test_takes_a_whole_area_where_the_files_give_one(self):
        for query, area in (("titanic", (62, -22, 33, 65)),
                            ("highmarch", (-348, -308, 96, 96))):
            with self.subTest(query=query):
                _, place = places.find(self.folder, query)
                self.assertEqual(place.area, area)
                self.assertFalse(place.is_building)

    def test_skips_structures_below_the_surface_or_never_visited(self):
        for query in ("trial vaults", "village far away"):
            with self.subTest(query=query), \
                    self.assertRaises(places.PlaceError):
                places.find(self.folder, query)

    def test_works_before_the_players_have_a_home(self):
        self._write("state.json", {})
        with self.assertRaises(places.PlaceError):
            places.find(self.folder, "player house")

    def test_lists_signs_only_when_asked_for_words(self):
        self.assertEqual(places.listing(self.folder, "house"), "\n".join([
            "abe house: x -41, z 30", "qwen house: x -30, z 38",
            "house for rent: x 2, z 2", "player house: x -33, z 33"]))
        for query in ("", " "):
            everything = places.listing(self.folder, query)
            self.assertIn("highmarch: x -300, z -260", everything)
            self.assertNotIn("butcher", everything)
            self.assertNotIn("x 9", everything)
        for query in ("airport", "***"):
            self.assertEqual(places.listing(self.folder, query),
                             f"no place matches {query!r}")

    def test_cuts_a_long_list(self):
        for extra, last in ((0, "farm 59: x 0, z 0"), (1, "and 1 more")):
            self._write("places.json", {
                f"farm {i}": {"x": 0, "y": 69, "z": 0}
                for i in range(60 + extra)})
            lines = places.listing(self.folder, "farm").split("\n")
            with self.subTest(extra=extra):
                self.assertEqual((len(lines), lines[-1]), (60 + extra, last))
        with self.assertRaisesRegex(places.PlaceError, "farm 59$"):
            places.find(self.folder, "farm")


if __name__ == "__main__":
    unittest.main()
