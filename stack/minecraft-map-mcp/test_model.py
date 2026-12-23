"""Tests for model.py, on small groups of blocks.

Run inside the image, as test_server.py says.
"""

import collections
import tempfile
import unittest
from pathlib import Path

import numpy

import model


def _field(side=7, height=12, ground=4):
    """Return flat ground: every block up to and including layer ground."""
    kinds = numpy.zeros((side, side, height), numpy.uint8)
    kinds[:, :, :ground + 1] = 1
    return kinds


class GroundTest(unittest.TestCase):
    def test_is_the_lowest_top_but_for_a_few_holes(self):
        kinds = _field(side=10)
        kinds[5:, :, :8] = 2
        self.assertEqual(model.ground(kinds), 4)
        kinds[0, 0, 1:] = 0  # 1 column of 100: a well.
        self.assertEqual(model.ground(kinds), 4)
        kinds[0, :5, 2:] = 0
        self.assertEqual(model.ground(kinds), 1)
        kinds[0, :5] = 0  # Nothing at all, down to the void.
        self.assertEqual(model.ground(kinds), 0)


class OutlineTest(unittest.TestCase):
    def setUp(self):
        self.kinds = _field(side=40, height=20)
        self.kinds[10:20, 12:19, 5:12] = 1  # A house, 7 high...
        self.kinds[14:16, :, 5:10] = 1  # on a wall, 5 high and 2 wide.

    def test_finds_the_building_without_the_wall_it_touches(self):
        for x, z in ((15, 15), (15, 10), (21, 20)):
            with self.subTest(x=x, z=z):
                self.assertEqual(model.outline(self.kinds, x, z, 4),
                                 (10, 12, 10, 7))

    def test_finds_nothing_far_from_a_building(self):
        for x, z in ((15, 9), (22, 15), (15, 35)):
            with self.subTest(x=x, z=z):
                self.assertIsNone(model.outline(self.kinds, x, z, 4))

    def test_finds_a_low_house_but_no_trees(self):
        self.kinds[30:36, 30:35, 5:8] = 1
        self.assertEqual(model.outline(self.kinds, 32, 29, 4),
                         (30, 30, 6, 5))
        self.kinds[30:36, 30:35, 5:8] = 2
        self.assertIsNone(model.outline(self.kinds, 32, 29, 4))

    def test_leaves_out_a_low_shed_beside_a_high_building(self):
        self.kinds[20:28, 12:19, 5:10] = 1
        self.assertEqual(model.outline(self.kinds, 15, 15, 4),
                         (10, 12, 10, 7))

    def test_takes_the_nearer_of_two(self):
        self.kinds[21:27, 12:19, 5:12] = 1
        self.assertEqual(model.outline(self.kinds, 21, 15, 4), (21, 12, 6, 7))


class SolidifyTest(unittest.TestCase):
    def test_stands_on_a_plate_of_two_layers(self):
        kinds = _field()
        kinds[3, 3, 3:5] = 0  # A hole through the plate.
        kinds[2, 2, 5:8] = 1
        solid = model.solidify(kinds, 4)
        self.assertEqual(solid.shape, (7, 7, 5))
        self.assertTrue(solid[:, :, :2].all())
        self.assertEqual(numpy.argwhere(solid[:, :, 2:]).tolist(),
                         [[2, 2, 0], [2, 2, 1], [2, 2, 2]])

    def test_starts_at_the_bottom_of_the_world_at_the_lowest(self):
        self.assertEqual(model.solidify(_field(), 0).shape, (7, 7, 5))

    def test_fills_a_closed_room_but_not_an_open_one(self):
        kinds = _field()
        kinds[1:6, 1:6, 5:10] = 1
        kinds[2:5, 2:5, 5:9] = 0
        self.assertTrue(model.solidify(kinds, 4)[3, 3].all())
        kinds[1, 3, 5] = 0  # The door.
        self.assertEqual(model.solidify(kinds, 4)[3, 3].tolist(),
                         [True] * 2 + [False] * 4 + [True])

    def test_leaves_open_what_lies_under_a_roof_over_the_whole_area(self):
        kinds = _field()
        kinds[:, :, 5:] = 1
        kinds[2:, 3, 5:8] = 0  # A passage from the east side.
        self.assertEqual(model.solidify(kinds, 4)[3, 3].tolist(),
                         [True] * 2 + [False] * 3 + [True] * 4)

    def test_leaves_a_courtyard_open_to_the_sky(self):
        kinds = _field()
        kinds[:, :, 5:] = 1
        kinds[2:5, 2:5, 5:] = 0
        self.assertEqual(model.solidify(kinds, 4)[3, 3].tolist(),
                         [True] * 2 + [False] * 7)

    # Joining the two blocks beside the shaft's top closes the shaft.
    def test_fills_a_room_whose_last_way_in_was_at_a_corner(self):
        kinds = _field()
        kinds[1:6, 1:6, 5:9] = 1
        kinds[3, 3, 5:9] = kinds[4, 4, 8] = 0
        self.assertTrue(model.solidify(kinds, 4)[3, 3].all())

    def test_drops_what_hangs_free(self):
        kinds = _field()
        kinds[3, 3, 8] = 1
        self.assertEqual(model.solidify(kinds, 4).shape[2], 2)

    # Random blocks touch in every way, also after one gap was filled.
    def test_leaves_no_two_blocks_that_touch_at_an_edge_alone(self):
        kinds = _field(side=12, height=16)
        kinds[:, :, 5:] = numpy.random.default_rng(1).random(
            (12, 12, 11)) < 0.3
        solid = model.solidify(kinds, 4)
        self.assertFalse(solid.all())
        for axis in range(3):
            plane = numpy.moveaxis(solid, axis, 0)
            near, far = plane[:, :-1, :-1], plane[:, 1:, 1:]
            left, right = plane[:, 1:, :-1], plane[:, :-1, 1:]
            with self.subTest(axis=axis):
                self.assertFalse((near & far & ~left & ~right).any())
                self.assertFalse((left & right & ~near & ~far).any())


class WriteStlTest(unittest.TestCase):
    def _write(self, solid, scale):
        """Return the normals and corners of the triangles written."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "model.stl"
            count = model.write_stl(solid, scale, path)
            data = path.read_bytes()
        self.assertEqual(int.from_bytes(data[80:84], "little"), count)
        self.assertEqual(len(data), 84 + 50 * count)
        rows = numpy.frombuffer(data[84:], numpy.uint8).reshape(count, 50)
        numbers = numpy.frombuffer(rows[:, :48].tobytes(), "<f4")
        numbers = numbers.reshape(count, 4, 3)
        return numbers[:, 0], numbers[:, 1:]

    def test_is_closed_and_faces_out_at_the_asked_scale(self):
        solid = numpy.zeros((3, 4, 5), bool)
        solid[:, :, 0] = solid[1, 2, :3] = True
        normals, corners = self._write(solid, 2)
        edges = collections.Counter()
        for one, two, three in corners.tolist():
            for ends in ((one, two), (two, three), (three, one)):
                edges[tuple(map(tuple, ends))] += 1
        # Each edge is shared by two triangles that run along it in opposite
        # directions: no hole, and none turned inside out.
        self.assertEqual(set(edges.values()), {1})
        self.assertTrue(all((end, start) in edges for start, end in edges))
        crosses = numpy.cross(corners[:, 1] - corners[:, 0],
                              corners[:, 2] - corners[:, 0])
        numpy.testing.assert_allclose(crosses, 4 * normals)
        volume = (corners[:, 0] * numpy.cross(
            corners[:, 1], corners[:, 2])).sum() / 6
        self.assertAlmostEqual(volume, 8 * solid.sum(), places=3)

    def test_puts_north_at_the_back(self):
        solid = numpy.zeros((2, 5, 3), bool)
        solid[:, :, 0] = True
        solid[1, 0, 1:] = True  # A tower in the northeast corner.
        _, corners = self._write(solid, 1)
        corners = corners.reshape(-1, 3)
        self.assertEqual(corners.min(axis=0).tolist(), [0, 0, 0])
        self.assertEqual(corners.max(axis=0).tolist(), [2, 5, 3])
        tower = corners[corners[:, 2] > 1]
        self.assertEqual(tower.min(axis=0).tolist(), [1, 4, 2])


if __name__ == "__main__":
    unittest.main()
