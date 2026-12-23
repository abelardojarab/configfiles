"""Tests for world.py, on region files laid out as the server writes them.

Run inside the image, as test_server.py says.
"""

import io
import tempfile
import unittest
import zlib
from pathlib import Path

import nbtlib  # pylint: disable=import-error
import numpy
from nbtlib import tag  # pylint: disable=import-error

import world


def _section(y, names, indexes=None):
    """Return a section; indexes into names run by x, then z, then y."""
    states = {"palette": tag.List[tag.Compound](
        [tag.Compound({"Name": tag.String(name)}) for name in names])}
    if indexes is not None:
        bits = max(4, (len(names) - 1).bit_length())
        each = 64 // bits
        words = [sum(index << bits * place for place, index
                     in enumerate(indexes[start:start + each]))
                 for start in range(0, 4096, each)]
        states["data"] = tag.LongArray(
            numpy.array(words, numpy.uint64).astype(numpy.int64))
    return tag.Compound({"Y": tag.Byte(y),
                         "block_states": tag.Compound(states)})


def _write_region(folder, chunks, name="r.0.0.mca", status="minecraft:full",
                  kind=2):
    """Write {(chunk x, chunk z): sections} as a region file."""
    header, body = bytearray(8192), b""
    for (chunk_x, chunk_z), sections in chunks.items():
        file = io.BytesIO()
        nbtlib.File({"Status": tag.String(status),
                     "sections": tag.List[tag.Compound](sections)}).write(file)
        data = zlib.compress(file.getvalue())
        data = (len(data) + 1).to_bytes(4, "big") + bytes([kind]) + data
        data += bytes(-len(data) % 4096)
        entry = 4 * (chunk_x % 32 + 32 * (chunk_z % 32))
        header[entry:entry + 3] = (2 + len(body) // 4096).to_bytes(3, "big")
        header[entry + 3] = len(data) // 4096
        body += data
    (Path(folder) / name).write_bytes(header + body)


class ReadTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def _kind(self, name):
        _write_region(self.folder, {(0, 0): [_section(0, [name])]})
        return world.read(self.folder, 0, 0, 1, 1)[0, 0, 64]

    # 3 names would fit in 2 bits, but 4 is the least the server uses. 17
    # need 5 bits, which leaves 4 bits of each number unused.
    def test_finds_each_block_at_its_place(self):
        for solids in (1, 15):
            names = ["air", *(f"block_{i}" for i in range(solids)),
                     "oak_leaves"]
            indexes = [0] * 4096
            indexes[3 + 16 * 5 + 256 * 7] = solids
            indexes[4095] = solids + 1
            _write_region(self.folder, {(1, 2): [_section(
                -4, [f"minecraft:{name}" for name in names], indexes)]})
            kinds = world.read(self.folder, 16, 32, 16, 16)
            with self.subTest(solids=solids):
                self.assertEqual(numpy.argwhere(kinds).tolist(),
                                 [[3, 5, 7], [15, 15, 15]])
                self.assertEqual((kinds[3, 5, 7], kinds[15, 15, 15]), (1, 2))

    def test_joins_chunks_and_regions_across_zero(self):
        stone = [_section(0, ["minecraft:stone"])]
        air = [_section(0, ["minecraft:air"])]
        _write_region(self.folder, {(0, 0): air, (0, 1): stone})
        _write_region(self.folder, {(-1, 0): stone, (-1, 1): air},
                      "r.-1.0.mca")
        kinds = world.read(self.folder, -2, 13, 5, 4)
        self.assertEqual(kinds.shape, (5, 4, world.HEIGHT))
        self.assertEqual(kinds[:, :, 64].tolist(),
                         [[1, 1, 1, 0]] * 2 + [[0, 0, 0, 1]] * 3)

    def test_leaves_out_what_is_too_thin_to_print(self):
        for name in ("air", "cave_air", "wall_torch", "oak_wall_hanging_sign",
                     "powered_rail", "red_carpet", "short_grass", "poppy",
                     "potted_poppy", "lantern", "sweet_berry_bush",
                     "soul_fire", "attached_melon_stem", "hanging_roots",
                     "open_eyeblossom", "small_dripleaf", "bamboo",
                     "big_dripleaf_stem", "pitcher_crop"):
            with self.subTest(name=name):
                self.assertEqual(self._kind(f"minecraft:{name}"), 0)

    def test_keeps_blocks_with_names_like_those(self):
        for name in ("grass_block", "snow_block", "red_mushroom_block",
                     "sea_lantern", "jack_o_lantern", "piston_head", "water",
                     "oak_stairs", "chiseled_bookshelf", "mod:poppy_wall",
                     "mangrove_roots", "muddy_mangrove_roots",
                     "bamboo_block"):
            with self.subTest(name=name):
                self.assertEqual(self._kind(f"minecraft:{name}"), 1)

    def test_skips_sections_without_blocks_or_outside_the_world(self):
        _write_region(self.folder, {(0, 0): [
            tag.Compound({"Y": tag.Byte(1)}),
            _section(-5, ["minecraft:stone"]),
            _section(20, ["minecraft:stone"])]})
        self.assertFalse(world.read(self.folder, 0, 0, 16, 16).any())

    def test_says_where_nobody_has_been(self):
        sections = [_section(0, ["minecraft:stone"])]
        _write_region(self.folder, {(0, 0): sections})
        _write_region(self.folder, {(32, 0): sections}, "r.1.0.mca",
                      "minecraft:features")
        for x, corner in ((16, "16, 0"), (512, "512, 0"), (-1, "-16, 0")):
            with self.subTest(x=x), self.assertRaisesRegex(
                    world.WorldError, f"nobody has explored {corner}"):
                world.read(self.folder, x, 0, 1, 1)

    def test_says_so_when_a_chunk_cannot_be_read(self):
        path = self.folder / "r.0.0.mca"
        chunks = {(0, 0): [_section(0, ["minecraft:stone"])]}
        _write_region(self.folder, chunks, kind=4)
        with self.assertRaisesRegex(world.WorldError, "deflate"):
            world.read(self.folder, 0, 0, 1, 1)
        _write_region(self.folder, chunks)
        whole = path.read_bytes()
        for broken in (whole[:8192], whole[:8210] + bytes(4096)):
            path.write_bytes(broken)
            with self.assertRaisesRegex(world.WorldError, "Try again"):
                world.read(self.folder, 0, 0, 1, 1)


if __name__ == "__main__":
    unittest.main()
