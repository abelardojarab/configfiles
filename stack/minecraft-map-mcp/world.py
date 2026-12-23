"""Reads blocks from a Minecraft world save (Java 1.20 and later).

https://minecraft.wiki/w/Region_file_format and /Chunk_format describe the
files. Arrays here are indexed [x, z, y], as Minecraft names its axes: x
points east, z south and y up.
"""

import io
import math
import re
import zlib
from pathlib import Path

import nbtlib  # pylint: disable=import-error
import numpy

BOTTOM = -64  # The overworld's lowest block, and how many are above it.
HEIGHT = 384
_SECTOR = 4096
_ZLIB = 2  # What region-file-compression=deflate in server.properties writes.
# Too thin to print, or nothing to print. Everything else counts as a full
# block: also stairs, fences and panes, and water, which gives a flat sea.
_LEFT_OUT = re.compile(
    r"(?!sea_l|jack_|piston_|(muddy_)?mangrove_roots)(.*_)?(air|torch"
    r"|sign|banner|button|carpet|rail|pressure_plate|sapling|tulip|candle"
    r"|head|skull|chain|lantern|lichen"
    r"|vines?|vines_plant|roots|petals|propagule|rod|wire|tripwire"
    r"|tripwire_hook|bush|bluet|daisy|orchid|mushroom|fern|cobweb)"
    r"|potted_.*|short_.*grass|tall_.*grass|lever|ladder|snow|light|barrier"
    r"|structure_void|allium|poppy|dandelion|cornflower|lily_of_the_valley"
    r"|lily_pad|sunflower|lilac|peony|wither_rose|wildflowers|leaf_litter"
    r"|wheat|carrots|potatoes|beetroots|nether_wart|sugar_cane|(soul_)?fire"
    r"|(attached_)?(melon|pumpkin)_stem|repeater|comparator|flower_pot"
    r"|sculk_vein|resin_clump|torchflower(_crop)?|cactus_flower"
    r"|pitcher_(plant|crop)|spore_blossom|(open|closed)_eyeblossom"
    r"|big_dripleaf(_stem)?|small_dripleaf|bamboo|cocoa")


class WorldError(Exception):
    """Says why the blocks asked for cannot be read."""


def _kind(name):
    """Return 0 for a block left out, 2 for leaves and 1 for any other."""
    name = name.removeprefix("minecraft:")
    if _LEFT_OUT.fullmatch(name):
        return 0
    return 2 if name.endswith("_leaves") else 1


def _section(states):
    """Return a section's kinds of block, 16 to a side, as [x, z, y]."""
    kinds = numpy.array([_kind(str(state["Name"]))
                         for state in states["palette"]], numpy.uint8)
    if "data" not in states:  # All one block.
        return numpy.full((16, 16, 16), kinds[0])
    # Each 64-bit number holds whole indexes into the palette, lowest first.
    bits = max(4, math.ceil(math.log2(len(kinds))))
    numbers = numpy.asarray(states["data"]).astype(numpy.uint64)
    shifts = numpy.arange(64 // bits, dtype=numpy.uint64) * numpy.uint64(bits)
    indexes = (numbers[:, None] >> shifts) & numpy.uint64((1 << bits) - 1)
    # Stored by y, then z, then x.
    return kinds[indexes.ravel()[:4096]].reshape(16, 16, 16).transpose(2, 1, 0)


def _chunk(region, chunk_x, chunk_z):
    """Return a chunk's kinds of block, or None if it was never made.

    Raises WorldError if it is compressed in another way, and zlib.error or
    IndexError if it is damaged.
    """
    entry = 4 * (chunk_x % 32 + 32 * (chunk_z % 32))
    start = _SECTOR * int.from_bytes(region[entry:entry + 3], "big")
    if not start:
        return None
    size = int.from_bytes(region[start:start + 4], "big")
    if region[start + 4] != _ZLIB:
        raise WorldError("a chunk is not in the region file as deflate")
    chunk = nbtlib.File.parse(io.BytesIO(
        zlib.decompress(region[start + 5:start + 4 + size])))
    if chunk["Status"] != "minecraft:full":
        return None
    kinds = numpy.zeros((16, 16, HEIGHT), numpy.uint8)
    for section in chunk["sections"]:
        low = 16 * int(section["Y"]) - BOTTOM
        if "block_states" in section and 0 <= low < HEIGHT:
            kinds[:, :, low:low + 16] = _section(section["block_states"])
    return kinds


def read(folder, west, north, width, depth):
    """Return the kinds of block in an area, from the region files in folder.

    The array is [x, z, y] from (west, north, BOTTOM): 0 is empty or left
    out, 2 is leaves and 1 any other block. Raises WorldError if a part of
    the area was never explored or cannot be read.
    """
    kinds = numpy.zeros((width, depth, HEIGHT), numpy.uint8)
    regions = {}
    for chunk_x in range(west // 16, (west + width - 1) // 16 + 1):
        for chunk_z in range(north // 16, (north + depth - 1) // 16 + 1):
            name = f"r.{chunk_x // 32}.{chunk_z // 32}.mca"
            region = regions.get(name)
            if region is None:
                path = Path(folder) / name
                region = path.read_bytes() if path.exists() else b""
                regions[name] = region
            try:
                chunk = _chunk(region, chunk_x, chunk_z)
            except (zlib.error, IndexError) as error:
                # The server may be writing this very chunk.
                raise WorldError(f"cannot read the chunk at {16 * chunk_x}, "
                                 f"{16 * chunk_z}: {error!r}. Try again"
                                 ) from error
            if chunk is None:
                raise WorldError(f"nobody has explored {16 * chunk_x}, "
                                 f"{16 * chunk_z} yet")
            left, top = 16 * chunk_x - west, 16 * chunk_z - north
            from_x, from_z = max(0, -left), max(0, -top)
            part = chunk[from_x:width - left, from_z:depth - top]
            kinds[left + from_x:left + from_x + part.shape[0],
                  top + from_z:top + from_z + part.shape[1]] = part
    return kinds
