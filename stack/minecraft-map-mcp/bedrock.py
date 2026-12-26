"""Reads structures that a structure block of Bedrock exported.

https://learn.microsoft.com/minecraft/creator/documents/structures/ has
the format. bedrock_blocks.json, from Geyser (make_bedrock_blocks.py),
gives the Java block for each of Bedrock.
"""

import collections
import io
import itertools
import json
import re
import struct
from pathlib import Path

import nbtlib  # pylint: disable=import-error
import numpy

import assets

_TABLE = Path(__file__).with_name("bedrock_blocks.json")
_COLOURS = ("white", "orange", "magenta", "light_blue", "yellow", "lime",
            "pink", "gray", "light_gray", "cyan", "purple", "blue", "brown",
            "green", "red", "black")

# Older files have other names. Where the colour or the wood was a property,
# _today puts it before the name.
_OLD_NAMES = {"chain": "iron_chain", "grass": "grass_block",
              "log2": "log", "leaves2": "leaves", "wooden_slab": "slab",
              "double_wooden_slab": "double_slab",
              "stained_hardened_clay": "terracotta"}
# The same for kinds of one block, by the value of a property.
_OLD_KINDS = {
    "stone": {"granite": "granite", "granite_smooth": "polished_granite",
              "diorite": "diorite", "diorite_smooth": "polished_diorite",
              "andesite": "andesite", "andesite_smooth": "polished_andesite"},
    "dirt": {"coarse": "coarse_dirt"}, "sand": {"red": "red_sand"},
    **{name: {"cut": f"cut_{name}", "smooth": f"smooth_{name}",
              "heiroglyphs": f"chiseled_{name}"}
       for name in ("sandstone", "red_sandstone")},
    "prismarine": {"dark": "dark_prismarine", "bricks": "prismarine_bricks"},
    "stonebrick": {"default": "stone_bricks", "mossy": "mossy_stone_bricks",
                   "cracked": "cracked_stone_bricks",
                   "chiseled": "chiseled_stone_bricks"},
    "quartz_block": {"chiseled": "chiseled_quartz_block",
                     "lines": "quartz_pillar", "smooth": "smooth_quartz"},
    "purpur_block": {"lines": "purpur_pillar"}}
_PLAIN = ("default", "normal", "stone", "dry")  # A kind without a name.
# What the numbers of old meant.
_DIRECTIONS = ("south", "west", "north", "east")
_FACINGS = {2: "north", 3: "south", 4: "west", 5: "east"}


class BedrockError(Exception):
    """Says why a structure cannot be read."""


def _load(path):
    """Return a structure's size, layers, palette and block entities.

    The last are a dict by the number of the block, from 0. Raises
    BedrockError if the file is something else.
    """
    try:
        file = nbtlib.File.parse(io.BytesIO(path.read_bytes()), "little")
        size = [int(side) for side in file["size"]]
        if len(size) != 3 or min(size) < 1:
            raise ValueError(f"its size is {size}")
        structure = file["structure"]
        layers = [numpy.array(layer, int).reshape(size)
                  for layer in structure["block_indices"]]
        palette = structure["palette"]["default"]
        blocks = [(str(block["name"]).removeprefix("minecraft:"),
                   {key.removeprefix("minecraft:"): value for key, value
                    in block["states"].unpack(json=True).items()})
                  for block in palette["block_palette"]]
        entities = {
            int(number): dict(entry.get("block_entity_data", {}))
            for number, entry
            in palette.get("block_position_data", {}).items()}
        if len(layers) != 2 or max(map(numpy.max, layers)) >= len(blocks):
            raise ValueError("its blocks do not fit its palette")
    except (KeyError, IndexError, TypeError, ValueError, AttributeError,
            struct.error) as error:
        raise BedrockError(f"{path.name} is not a structure of Bedrock: "
                           f"{error!r}") from None
    return size, layers, blocks, entities


def _numbered(values, number):
    """Return one of values; BedrockError if there is none of that number."""
    if number not in range(len(values)):
        raise BedrockError(f"the structure has {number!r} where one of "
                           f"{', '.join(values)} belongs")
    return values[int(number)]


def _today(name, state, choices):
    """Return a block's name and state as Bedrock has them today.

    The name is None if choices has none for it. Raises BedrockError if its
    direction is none.
    """
    state = dict(state)
    # What does not count for a block keeps any value, so it goes.
    if state.get("fill_level") == 0:
        state.pop("cauldron_liquid", None)
    if name.endswith("_hanging_sign"):
        if not state.get("hanging"):  # On a wall.
            ignored = ("ground_sign_direction", "attached_bit")
        elif state.get("attached_bit"):  # Its chains meet.
            ignored = ("facing_direction",)
        else:
            ignored = ("ground_sign_direction",)
        for key in ignored:
            state.pop(key, None)
    if "top_slot_bit" in state:
        state["vertical_half"] = "top" if state["top_slot_bit"] else "bottom"
    if "direction" in state:
        state.setdefault("cardinal_direction",
                         _numbered(_DIRECTIONS, state["direction"]))
    elif state.get("facing_direction") in _FACINGS:
        state.setdefault("cardinal_direction",
                         _FACINGS[state["facing_direction"]])
    words = [value for value in state.values() if isinstance(value, str)]
    kinds = _OLD_KINDS.get(name, {})
    for word in words:
        kind = kinds.get(word)
        if kind:
            return kind, state
    if name not in choices:
        name = _OLD_NAMES.get(name, name)
        stripped = "stripped_" if state.get("stripped_bit") else ""
        names = [f"{stripped}{word}_{name}".replace("silver_", "light_gray_")
                 for word in words]
        return next((new for new in (*names, name) if new in choices),
                    None), state
    known = choices[name][0][0]
    for key, value in state.items():
        if key.endswith("_type") and value not in _PLAIN and (
                key not in known and value not in name):
            return None, state  # A kind that nobody has told us of.
    return name, state


def _java(name, state, choices):
    """Return the Java block whose Bedrock state is the closest.

    Other versions of Bedrock may have other properties, so only those that
    both have count. The table lacks some numbers, like a cauldron's level
    of 5, so words count first and near numbers last. Returns None
    if there is no such block. Raises BedrockError if its direction is none.
    """
    name, state = _today(name, state, choices)
    if name is None:
        return None

    def difference(choice):
        """Return how many words and properties differ, and how far numbers."""
        pairs = [(state.get(key, value), value)
                 for key, value in choice[0].items()]
        far = [abs(one - other) for one, other in pairs
               if isinstance(one, int) and isinstance(other, int)]
        count = sum(one != other for one, other in pairs)
        return count - sum(map(bool, far)), count, sum(far)

    return min(choices[name], key=difference)[1]


def _colour(name, entity):
    """Return the colour of a bed or banner, which Bedrock keeps aside.

    Returns None for another block. Raises BedrockError if it is no colour.
    """
    if name == "bed":
        return _numbered(_COLOURS, entity.get("color", 14))
    if name in ("standing_banner", "wall_banner"):
        return _numbered(_COLOURS[::-1], entity.get("Base", 15))
    return None


def _boxes(names):
    """Return [(low, high, name)]: boxes of one block that cover names.

    names is an array of a block or None by [x, y, z].
    """
    boxes = []
    for south, height in itertools.product(range(names.shape[2]),
                                           range(names.shape[1])):
        east = 0
        for name, run in itertools.groupby(names[:, height, south].tolist()):
            start, east = east, east + len(list(run))
            if name is not None:
                boxes.append(((start, height, south),
                              (east - 1, height, south), name))
    for axis in (2, 1):  # Join equal boxes that lie side by side.
        joined = {}
        boxes.sort(key=lambda box, axis=axis: box[0][axis])
        for low, high, name in boxes:
            key = (name, low[:axis] + low[axis + 1:],
                   high[:axis] + high[axis + 1:])
            before = joined.setdefault(key, [])
            if before and before[-1][1][axis] == low[axis] - 1:
                before[-1] = (before[-1][0], high, name)
            else:
                before.append((low, high, name))
        boxes = [box for row in joined.values() for box in row]
    return boxes


def steps(path, blocks):
    """Return a structure as design.py's steps, and the blocks left out.

    blocks is the assets.Assets of the game. The second is a Counter of the
    Bedrock names that the game on the server does not have. Raises
    BedrockError.
    """
    size, layers, palette, entities = _load(path)
    choices = json.loads(_TABLE.read_text(encoding="utf-8"))
    names = numpy.full(size, None, object)
    missing = collections.Counter()
    found = {}
    for number, (index, second, spot) in enumerate(zip(
            *(layer.ravel().tolist() for layer in layers),
            itertools.product(*map(range, size)))):
        if index < 0:  # A structure void: nothing there.
            continue
        name, state = palette[index]
        colour = _colour(name, entities.get(number, {}))
        wet = second >= 0 and "water" in palette[second][0]
        key = (index, wet, colour)
        block = found.get(key, "")
        if block == "":
            block = _java(name, state, choices)
            if block and colour:
                block = re.sub(r"^[a-z]+_", f"{colour}_", block)
            block = found[key] = block and _checked(block, wet, blocks)
        if block is None:
            missing[name] += 1
        elif block != "air":
            names[spot] = block
    return [f"fill {' '.join(map(str, low + high))} {name}"
            for low, high, name in _boxes(names)], missing


def _checked(java, wet, blocks):
    """Return a block, with water in it if wet; None if there is no such."""
    try:
        name, state = blocks.state(java)
    except assets.AssetsError:
        return None
    if wet and "waterlogged" in state:
        state = {**state, "waterlogged": "true"}
    return assets.write(name, state)
