"""Turns the steps of a design into blocks.

A step is a line of text much like the game's own /fill command. That keeps
a design short, and nothing in it is run as a program.
"""

import math
import re

import nbtlib  # pylint: disable=import-error
import numpy
from scipy import ndimage  # pylint: disable=import-error

import assets
import world

MAX_SIDE = 128  # Blocks.
_FAR = 30_000_000  # The game's own limit for a coordinate.
_AIR = ("air", {})
_MIDDLES = numpy.array([0.25, 0.75])  # Of the halves of a block.
_AROUND = {"north": (0, -1), "east": (1, 0), "south": (0, 1), "west": (-1, 0)}
_CLOCKWISE = list(_AROUND)
# What joins its neighbours of the same kind and full blocks.
_JOINS = {"fence": re.compile(r".*_fence"),
          "wall": re.compile(r".*_wall|.*_pane|.*_bars")}


class DesignError(Exception):
    """Says which step of a design is wrong, and how."""


def _turned(state):
    """Return a block's state after a quarter turn clockwise."""
    def side(word):
        if word in _CLOCKWISE:
            return _CLOCKWISE[(_CLOCKWISE.index(word) + 1) % 4]
        return word

    turned = {}
    for key, value in state.items():
        words = [side(word) for word in value.split("_")]
        if key == "axis":
            words = [{"x": "z", "z": "x"}.get(value, value)]
        elif key == "rotation":
            words = [str((int(value) + 4) % 16)]
        elif key == "shape" and words[0] in ("east", "west", "south"):
            # A rail's name starts with north or south, or is east_west.
            words.sort(key=("north", "south", "east", "west").index)
        turned[side(key)] = "_".join(words)
    return turned


def _ball(size, flat=None):
    """Return the cells of the ellipsoid that fills a box.

    flat is an axis along which it does not get thinner: a cylinder.
    """
    away = numpy.zeros(size)
    for axis, side in enumerate(size):
        if axis != flat:
            middle = (numpy.arange(side) + 0.5) / side * 2 - 1
            shape = [1, 1, 1]
            shape[axis] = side
            away = away + middle.reshape(shape) ** 2
    return away <= 1


# Each returns the cells of its shape in a box of a size [x, z, y].
_SHAPES = {
    "fill": lambda size: numpy.ones(size, bool),
    "ellipsoid": _ball,
    "cylinder": lambda size: _ball(size, 2),
    "cylinder_x": lambda size: _ball(size, 0),
    "cylinder_z": lambda size: _ball(size, 1),
}


def _parse(step, blocks):
    """Return a step as (shape, start, end, block, hollow, replaced).

    start and end are [x, z, y], and replaced is a block's name or None.
    Raises DesignError or assets.AssetsError.
    """
    # Some write a space after the commas in a block's state.
    words = re.sub(r"\[[^]]*\]", lambda found: found[0].replace(" ", ""),
                   step).strip().removeprefix("/").split()
    shape = words[0] if words else ""
    count = 3 if shape == "setblock" else 6
    if shape not in ("setblock", "line", *_SHAPES):
        raise DesignError("it must start with setblock, line, "
                          f"{', '.join(_SHAPES)}")
    try:
        numbers = [int(word) for word in words[1:count + 1]]
    except ValueError:
        numbers = []
    if len(numbers) < count or len(words) < count + 2:
        raise DesignError(f"{shape} needs {count} whole numbers and a block")
    if max(map(abs, numbers)) > _FAR:
        raise DesignError("it is too far away")
    # Air may reach outside the design, but takes memory there too.
    sides = [abs(one - other) + 1
             for one, other in zip(numbers[:3], numbers[-3:])]
    if max(sides) > 2 * MAX_SIDE or math.prod(sides) > MAX_SIDE ** 3:
        raise DesignError(f"it is over {2 * MAX_SIDE} blocks long or "
                          f"{MAX_SIDE ** 3} in all")
    options = words[count + 2:]
    replaced = None
    if options[:1] == ["replace"] and len(options) == 2 and (
            "[" not in options[1]):
        replaced = blocks.state(options[1])[0]
    elif options not in ([], ["hollow"]):
        raise DesignError("after the block only hollow or replace and a "
                          "block's name, without a state, may follow")
    start, end = (numpy.array(corner)[[0, 2, 1]]
                  for corner in (numbers[:3], numbers[-3:]))
    return (shape, start, end, blocks.state(words[count + 1]),
            options == ["hollow"], replaced)


class Design:
    """The blocks of a design.

    cells holds indexes into palette, by [x, z, y] as in world.py; palette
    lists (name, state), the first of them air.
    """

    def __init__(self, steps, blocks):
        """Build a design; DesignError says what is wrong, and where."""
        parsed = []
        for number, step in enumerate(steps, 1):
            try:
                parsed.append(_parse(step, blocks))
            except (DesignError, assets.AssetsError) as error:
                raise DesignError(f"step {number}, {step!r}: {error}"
                                  ) from None
        self.palette = [_AIR]
        self._blocks = blocks
        solid = [each for each in parsed if each[3] != _AIR]
        if not solid:
            raise DesignError("the design has no blocks")
        corners = numpy.array([each[1:3] for each in solid]).reshape(-1, 3)
        self._origin = corners.min(axis=0)
        size = corners.max(axis=0) - self._origin + 1
        if size.max() > MAX_SIDE:
            raise DesignError(f"the design is {size[0]} by {size[1]} and "
                              f"{size[2]} high; no side may be over "
                              f"{MAX_SIDE}")
        self.cells = numpy.zeros(size, numpy.int32)
        for each in parsed:
            self._place(*each)
        # Steps may cut away what others built.
        filled = numpy.argwhere(self.cells)
        if not len(filled):
            raise DesignError("the design has no blocks left")
        low, high = filled.min(axis=0), filled.max(axis=0) + 1
        self.cells = self.cells[tuple(map(slice, low, high))]
        self._origin = self._origin + low
        self._join()

    @property
    def origin(self):
        """The coordinates x, y, z of the lowest northwest corner."""
        east, south, height = self._origin.tolist()
        return east, height, south

    def _index(self, block):
        """Return a block's index in palette, where it is added if new."""
        try:
            return self.palette.index(block)
        except ValueError:
            self.palette.append(block)
            return len(self.palette) - 1

    def _place(self, shape, start, end, block, hollow, replaced):
        """Put one step's blocks into cells, those outside left out."""
        if shape in ("setblock", "line"):
            count = abs(end - start).max() + 1
            spots = numpy.linspace(start, end, count).round().astype(int)
            inside = None
        else:
            low = numpy.minimum(start, end)
            mask = _SHAPES[shape](abs(end - start) + 1)
            spots = numpy.argwhere(mask) + low
            inside = None
            if hollow:
                core = ndimage.binary_erosion(mask)
                inside = numpy.argwhere(core) + low
        self._write(spots, self._index(block), replaced)
        if inside is not None:
            self._write(inside, 0, None)

    def _write(self, spots, index, replaced):
        spots = spots - self._origin
        spots = spots[((spots >= 0) & (spots < self.cells.shape)).all(axis=1)]
        if replaced is not None:
            names = numpy.array([name == replaced for name, _ in self.palette])
            spots = spots[names[self.cells[tuple(spots.T)]]]
        self.cells[tuple(spots.T)] = index

    def _at(self, spot):
        """Return the (name, state) at a spot, air outside."""
        if min(spot) < 0 or any(numpy.array(spot) >= self.cells.shape):
            return _AIR
        return self.palette[self.cells[tuple(spot)]]

    def _join(self):
        """Join fences, walls and panes, and bend stairs, as the game does."""
        full = {index for index, block in enumerate(self.palette)
                if self._blocks.fills(*block)}
        changes = {}
        for index, (name, state) in enumerate(list(self.palette)):
            joins = next((pattern for pattern in _JOINS.values()
                          if pattern.fullmatch(name)),
                         None)
            if not joins and not name.endswith("_stairs"):
                continue
            for spot in map(tuple, numpy.argwhere(self.cells == index)):
                changes[spot] = (name, {**state, **(
                    self._links(spot, joins, full) if joins
                    else {"shape": self._bend(spot, state)})})
        for spot, block in changes.items():
            self.cells[spot] = self._index(block)

    def _links(self, spot, joins, full):
        """Return the state that joins a fence, wall or pane at spot."""
        east, south, height = spot
        is_wall = self._at(spot)[0].endswith("_wall")
        above = self._at((east, south, height + 1))
        state = {}
        for side, (step_x, step_z) in _AROUND.items():
            beside = (east + step_x, south + step_z, height)
            name, other = self._at(beside)
            gate = name.endswith("_fence_gate") and (
                (side in ("north", "south"))
                == (other["facing"] in ("east", "west")))
            linked = bool(joins.fullmatch(name)) or gate or (
                name != "air" and self.cells[beside] in full)
            state[side] = str(linked).lower()
        if is_wall:
            sides = [state[side] == "true" for side in _CLOCKWISE]
            straight = sides in ([True, False] * 2, [False, True] * 2)
            state = {side: "low" if linked == "true" else "none"
                     for side, linked in state.items()}
            state["up"] = str(not straight or above[0] != "air").lower()
        return state

    def _bend(self, spot, state):
        """Return the shape that stairs at spot take beside other stairs."""
        def beside(side):
            step_x, step_z = _AROUND[side]
            name, other = self._at((spot[0] + step_x, spot[1] + step_z,
                                    spot[2]))
            if name.endswith("_stairs") and other["half"] == state["half"]:
                return other["facing"]
            return None

        def turned(side, quarters):
            return _CLOCKWISE[(_CLOCKWISE.index(side) + quarters) % 4]

        facing = state["facing"]
        # Behind them, higher up, an outer corner; before them an inner one.
        for bend, side, blocked in (("outer", facing, 2),
                                    ("inner", turned(facing, 2), 0)):
            other = beside(side)
            if other in (turned(facing, 1), turned(facing, 3)) and (
                    beside(turned(other, blocked)) != facing):
                hand = "left" if other == turned(facing, 3) else "right"
                return f"{bend}_{hand}"
        return "straight"

    def counts(self):
        """Return [(block's name, how many)], the most used first."""
        totals = {}
        numbers = numpy.bincount(self.cells.ravel(),
                                 minlength=len(self.palette))
        for (name, _), number in zip(self.palette, numbers.tolist()):
            if number and name != "air":
                totals[name] = totals.get(name, 0) + number
        return sorted(totals.items(), key=lambda item: -item[1])

    def halves(self):
        """Return the blocks to print, in cells half a block wide.

        They are kinds of block as world.kind returns them, for
        model.solidify: only stairs and slabs keep their shape, any other
        block is whole or left out. Two empty layers lie below, for a plate.
        """
        kinds = numpy.zeros((len(self.palette), 2, 2, 2), numpy.uint8)
        for index, (name, state) in enumerate(self.palette):
            if name.endswith(("_stairs", "_slab")):
                for low, high in self._blocks.boxes(name, state):
                    # From x, y, z to x, z, y; a cell counts by its middle.
                    spans = [(low[axis] < _MIDDLES) & (_MIDDLES < high[axis])
                             for axis in (0, 2, 1)]
                    kinds[index][numpy.ix_(*spans)] = 1
            else:
                kinds[index] = world.kind(name)
        east, south, height = self.cells.shape
        cells = kinds[self.cells].transpose(0, 3, 1, 4, 2, 5)
        cells = cells.reshape(2 * east, 2 * south, 2 * height)
        return numpy.pad(cells, ((0, 0), (0, 0), (2, 0)))

    def names(self):
        """Return the names of the blocks, by [x, z, y]."""
        return numpy.array([name for name, _ in self.palette],
                           object)[self.cells]

    def turn(self, quarters):
        """Turn the design clockwise, seen from above."""
        for _ in range(quarters):
            self.cells = self.cells.transpose(1, 0, 2)[::-1]
            self.palette = [(name, _turned(state))
                            for name, state in self.palette]

    def write_schematic(self, path, corner):
        """Write the design to a .schem file, which WorldEdit can paste.

        https://github.com/SpongePowered/Schematic-Specification describes
        it, version 2. "//paste" puts the lowest northwest corner at the
        player, and "//paste -o" at corner, given as x, y, z.
        """
        names = [assets.write(*block) for block in self.palette]
        data = bytearray()
        for index in self.cells.transpose(2, 1, 0).ravel().tolist():
            while index > 127:  # Seven bits a byte, the lowest first.
                data.append(index & 127 | 128)
                index >>= 7
            data.append(index)
        width, length, height = self.cells.shape
        nbtlib.File({
            "Version": nbtlib.Int(2),
            "DataVersion": nbtlib.Int(self._blocks.data_version),
            "Width": nbtlib.Short(width), "Height": nbtlib.Short(height),
            "Length": nbtlib.Short(length),
            "Offset": nbtlib.IntArray(corner),
            "PaletteMax": nbtlib.Int(len(names)),
            "Palette": nbtlib.Compound({
                f"minecraft:{name}": nbtlib.Int(index)
                for index, name in enumerate(names)}),
            "BlockData": nbtlib.ByteArray(
                numpy.frombuffer(bytes(data), "i1")),
            "BlockEntities": nbtlib.List[nbtlib.Compound]([]),
        }, gzipped=True, root_name="Schematic").save(path)
