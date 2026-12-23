"""Draws blocks as text, for exact coordinates that a picture cannot give."""

import numpy
from scipy import ndimage  # pylint: disable=import-error

import model
import world

_MOST_GROUPS = 12  # More are mostly lone lamp posts and trees.
_DIGITS = ".123456789abcdefghijklmnopqrstuvwxyz"


def _span(first, last):
    """Return a range of coordinates as text, or the one it holds."""
    return f"{first}" if first == last else f"{first} to {last}"


def _runs(row, west):
    """Return the x of each unbroken run of columns in a row, as text."""
    steps = numpy.flatnonzero(numpy.diff(row > 0, prepend=False, append=False))
    return ", ".join(_span(west + first, west + end - 1)
                     for first, end in steps.reshape(-1, 2))


def _groups(heights, west, north, ground):
    """Return a line for each of the largest groups of touching columns."""
    labels, count = ndimage.label(heights)
    sizes = numpy.bincount(labels.ravel())[1:]
    boxes = ndimage.find_objects(labels)
    lines = []
    for group in numpy.argsort(-sizes, kind="stable")[:_MOST_GROUPS]:
        across, down = boxes[group]
        top = ground + heights[labels == group + 1].max()
        lines.append(f"x {_span(west + across.start, west + across.stop - 1)}"
                     f", z {_span(north + down.start, north + down.stop - 1)}"
                     f", columns: {sizes[group]}, top at y {top}")
    if count > _MOST_GROUPS:
        lines.append(f"and {count - _MOST_GROUPS} smaller ones")
    return lines


def draw(kinds, west, north, ground=None):
    """Return a map, as text, of the columns that rise above y ground.

    kinds is what world.read returns for an area with this corner. Without
    ground it is the area's lowest ground, as model.ground finds it. The map
    has the groups of touching columns and then a line for each z.
    """
    if ground is None:
        ground = model.ground(kinds) + world.BOTTOM
    heights = numpy.maximum(model.tops(kinds) + world.BOTTOM - ground, 0)
    width, depth = heights.shape
    lines = [f"Area: x {_span(west, west + width - 1)}, "
             f"z {_span(north, north + depth - 1)}",
             f"Groups of touching columns above y {ground}, largest first:",
             *(_groups(heights, west, north, ground) or ["none"]),
             "Each line: z, then a character for each x from west to east, "
             f"then the x that rise above y {ground}. A character is how many "
             "blocks its column rises: . none, 1 to 9, a is 10 to z is 35 or "
             "more."]
    for z, row in enumerate(heights.T, north):
        drawn = "".join(_DIGITS[min(height, 35)] for height in row)
        lines.append(f"{z} {drawn} {_runs(row, west)}".rstrip())
    return "\n".join(lines)
