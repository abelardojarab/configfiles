"""Turns blocks into a closed solid that a 3D printer can make."""

import numpy
from scipy import ndimage  # pylint: disable=import-error

# Layers of blocks under the lowest ground, as the model's plate.
_PLATE = 2
# What outline takes for a building: see there. Heights to try in turn: the
# city wall, 5 blocks high, would join its neighbours at the lower one.
_WALLS = (6, 3)
_THICK = 5
_REACH = 2  # Places are noted at a building's door, or inside.
_TRIANGLE = numpy.dtype([("normal", "<f4", 3), ("corners", "<f4", (3, 3)),
                         ("unused", "<u2")])


def tops(kinds):
    """Return the index of each column's highest block, 0 if it has none."""
    filled = kinds > 0
    highest = kinds.shape[2] - 1 - numpy.argmax(filled[:, :, ::-1], axis=2)
    highest[~filled.any(axis=2)] = 0  # argmax finds nothing there.
    return highest


def ground(kinds):
    """Return the index of the lowest ground, ignoring a few deep holes."""
    return int(numpy.percentile(tops(kinds), 2))


def outline(kinds, x, z, floor):
    """Return the building at x, z as (west, north, width, depth), or None.

    All are indexes into kinds. A building is a group of touching columns
    that rise at least _WALLS blocks above floor, leaves aside, and is at
    least _THICK blocks wide. It may be _REACH blocks away from x, z.
    """
    for wall in _WALLS:
        tall = (kinds[:, :, floor + wall:] == 1).any(axis=2)
        thick = ndimage.binary_opening(tall, numpy.ones((_THICK, _THICK)))
        columns = numpy.argwhere(thick)
        away = abs(columns - (x, z)).max(axis=1)
        if away.min(initial=_REACH + 1) <= _REACH:
            groups, _ = ndimage.label(thick)
            building = columns[
                groups[thick] == groups[tuple(columns[away.argmin()])]]
            west, north = building.min(axis=0)
            width, depth = numpy.ptp(building, axis=0) + 1
            return int(west), int(north), int(width), int(depth)
    return None


def _join_corners(solid):
    """Fill blocks until no two touch at an edge alone.

    Such an edge has no width to print, and a mesh with one is not closed.
    """
    planes = [numpy.moveaxis(solid, axis, 0) for axis in range(3)]
    changed = True
    while changed:
        changed = False
        for plane in planes:  # Views: filling one fills solid.
            near, right = plane[:, :-1, :-1], plane[:, 1:, :-1]
            up, far = plane[:, :-1, 1:], plane[:, 1:, 1:]
            falling = near & far & ~right & ~up
            rising = right & up & ~near & ~far
            if falling.any() or rising.any():
                right |= falling
                near |= rising
                changed = True


def solidify(kinds, bottom):
    """Return the blocks to print: layer bottom, those above and a plate.

    The plate takes the place of bottom and the layer below it, or of the
    world's two lowest layers. Rooms and caves the outside air does not
    reach are filled, and what hangs free is dropped: neither can be
    printed.
    """
    low = max(0, bottom - _PLATE + 1)
    solid = kinds[:, :, low:] > 0
    solid[:, :, :_PLATE] = True
    # First, as it can close the last way into a room.
    _join_corners(solid)
    # Air around the model, so all air that reaches a side is one piece.
    around = numpy.pad(~solid, ((1, 1), (1, 1), (0, 1)), constant_values=True)
    pieces, _ = ndimage.label(around)
    solid = pieces[1:-1, 1:-1, :-1] != pieces[0, 0, -1]
    pieces, _ = ndimage.label(solid)
    solid = pieces == pieces[0, 0, 0]
    return solid[:, :, :numpy.flatnonzero(solid.any(axis=(0, 1)))[-1] + 1]


def write_stl(solid, scale, path):
    """Write blocks to a binary STL file, scale mm each, standing on z = 0.

    North, which is -z in Minecraft, is the model's +y. Returns how many
    triangles the file holds.
    """
    padded = numpy.pad(solid[:, ::-1], 1)
    faces = []
    for axis in range(3):
        # A corner of a face plus one step along each of the other two axes,
        # in the order that makes the corners run anticlockwise from outside.
        first, second = numpy.eye(3)[[(axis + 1) % 3, (axis + 2) % 3]]
        inside = numpy.moveaxis(padded, axis, 0)
        for sign, (here, there) in ((1, (inside[:-1], inside[1:])),
                                    (-1, (inside[1:], inside[:-1]))):
            cells = numpy.argwhere(here & ~there).astype("f4")
            cells[:, 1:] -= 1  # The padding.
            corner = numpy.zeros(cells.shape, "f4")
            order = [axis] + [other for other in range(3) if other != axis]
            corner[:, order] = cells
            if sign < 0:
                first, second = second, first
            for turn in ((0 * first, first, first + second),
                         (0 * first, first + second, second)):
                triangles = numpy.zeros(len(corner), _TRIANGLE)
                triangles["corners"] = scale * (
                    corner[:, None] + numpy.array(turn))
                triangles["normal"][:, axis] = sign
                faces.append(triangles)
    faces = numpy.concatenate(faces)
    with open(path, "wb") as file:
        file.write(bytes(80) + len(faces).to_bytes(4, "little"))
        file.write(faces.tobytes())
    return len(faces)
