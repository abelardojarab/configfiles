"""Tests for blockmap.py. Run inside the image, as test_server.py says."""

import unittest

import numpy

import blockmap
import world


def _land(width, depth, towers):
    """Return ground at y 62 with {(x, z): top y} on it."""
    kinds = numpy.zeros((width, depth, world.HEIGHT), numpy.uint8)
    kinds[:, :, :62 - world.BOTTOM + 1] = 1
    for (x, z), top in towers.items():
        kinds[x, z, :top - world.BOTTOM + 1] = 1
    return kinds


class DrawTest(unittest.TestCase):
    def test_gives_groups_heights_and_edges_in_world_coordinates(self):
        # A group of three with a bend and two columns apart from it.
        kinds = _land(6, 3, {(1, 0): 63, (2, 0): 71, (2, 1): 72, (4, 0): 97,
                             (3, 2): 98})
        lines = blockmap.draw(kinds, -3, 10).splitlines()
        self.assertEqual(lines[:5], [
            "Area: x -3 to 2, z 10 to 12",
            "Groups of touching columns above y 62, largest first:",
            "x -2 to -1, z 10 to 11, columns: 3, top at y 72",
            "x 0, z 12, columns: 1, top at y 98",
            "x 1, z 10, columns: 1, top at y 97"])
        self.assertEqual(lines[6:], ["10 .19.z. -2 to -1, 1", "11 ..a... -1",
                                     "12 ...z.. 0"])

    def test_leaves_out_what_is_not_above_the_asked_height(self):
        kinds = _land(3, 1, {(0, 0): 65, (2, 0): 66})
        text = blockmap.draw(kinds, 0, 0, 65)
        self.assertIn("above y 65, largest first:\nx 2, z 0, columns: 1", text)
        self.assertTrue(text.endswith("\n0 ..1 2"))

    def test_says_so_when_nothing_rises(self):
        text = blockmap.draw(_land(2, 1, {}), 0, 0)
        self.assertIn("largest first:\nnone\n", text)
        self.assertTrue(text.endswith("\n0 .."))

    def test_lists_the_twelve_largest_groups_and_counts_the_rest(self):
        for count, rest in ((12, []), (13, ["and 1 smaller ones"])):
            towers = {(2 * i, 0): 63 for i in range(count)}
            towers[2 * count - 2, 1] = 63  # Makes the last one the largest.
            with self.subTest(count=count):
                lines = blockmap.draw(_land(80, 2, towers), 0, 0).splitlines()
                self.assertEqual(
                    lines[2],
                    f"x {2 * count - 2}, z 0 to 1, columns: 2, top at y 63")
                self.assertEqual(
                    sum("top at y" in line for line in lines), 12)
                self.assertEqual(
                    [line for line in lines if "smaller" in line], rest)


if __name__ == "__main__":
    unittest.main()
