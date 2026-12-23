"""Finds places in the world by the names the town's NPCs use for them.

ai-bots (~/containers/ai-bots) keeps the names. It replaces its files when it
saves, so its whole folder is mounted, not the files.
"""

import json
import re
import typing
import unicodedata
from pathlib import Path

_SEA = 62  # What is below here does not show on the surface.
_VILLAGE = 96  # Blocks to a side: a structure's record gives only its middle.
_MARGIN = 8  # From the rooms noted in a building to its outside.
_LISTED = 60


class PlaceError(Exception):
    """Says why a name does not lead to one place."""


class Place(typing.NamedTuple):
    """A named place: a point in or at it, and roughly its area if known."""

    x: int
    y: int
    z: int
    area: tuple[int, int, int, int] | None = None  # West, north, width, depth.
    is_building: bool = True  # Else area is all of it, and may hold several.
    aliases: tuple[str, ...] = ()
    is_sign: bool = False  # A sign's text, noted by a passing NPC.


def _plain(name):
    """Strip case, accents, punctuation, "'s" and a leading "the "."""
    name = "".join(letter for letter in unicodedata.normalize("NFKD", name)
                   if not unicodedata.combining(letter))
    name = re.sub(r"'s\b|[^a-z0-9]+", " ", name.lower())
    name = re.sub(" +", " ", name)
    return name.strip().removeprefix("the ")


def _among(rooms, place):
    """Return place moved to the middle of its rooms on the surface."""
    rooms = [room for room in rooms if room["y"] >= _SEA]
    if not rooms:
        return place
    west, east = (pick(room["x"] for room in rooms) for pick in (min, max))
    north, south = (pick(room["z"] for room in rooms) for pick in (min, max))
    return place._replace(
        x=(west + east) // 2, z=(north + south) // 2,
        area=(west - _MARGIN, north - _MARGIN, east - west + 2 * _MARGIN + 1,
              south - north + 2 * _MARGIN + 1))


def _load(folder):
    """Return {plain name: Place} from the files of ai-bots in folder."""
    def read(name):
        return json.loads((Path(folder) / name).read_text(encoding="utf-8"))

    found = {}
    inside = read("config/areas.json")
    for name, record in read("places.json").items():
        aliases = record.get("aliases", [])
        place = Place(record["x"], record["y"], record["z"],
                      is_sign=record.get("source") == "sign")
        if name in inside:
            place = _among(inside[name]["areas"].values(), place)
            aliases = aliases + inside[name]["aliases"]
        place = place._replace(aliases=tuple(map(_plain, aliases)))
        # A signpost to "Abe's House" is not that house.
        if not place.is_sign or _plain(name) not in found:
            found[_plain(name)] = place

    def replace(name, place):
        known = found.get(_plain(name), place)
        found[_plain(name)] = place._replace(aliases=known.aliases)

    home = read("state.json").get("playerHome")
    if home:
        replace("player house", Place(home["x"], home["y"], home["z"]))
    for record in read("structures.json")["structures"]:
        x, y, z = record["x"], record["y"], record["z"]
        if y is not None and y >= _SEA:  # None: nobody has been there.
            half = _VILLAGE // 2
            replace(record["name"], Place(
                x, y, z, (x - half, z - half, _VILLAGE, _VILLAGE), False))
    for record in read("config/behaviors.json")["freeRoam"]:
        west, north = record["x1"], record["z1"]
        width, depth = record["x2"] - west + 1, record["z2"] - north + 1
        replace(record["name"], Place(
            west + width // 2, _SEA, north + depth // 2,
            (west, north, width, depth), False))
    found.pop("", None)  # A name of punctuation only cannot be asked for.
    return found


def _matching(places, query):
    """Return the names that, with their aliases, hold every word of query.

    All of them if query is blank, none if it is only punctuation.
    """
    if query.strip() and not _plain(query):
        return []
    words = set(_plain(query).split())
    return [name for name, place in places.items()
            if words <= set(" ".join((name, *place.aliases)).split())]


def listing(folder, query):
    """Return lines of name and coordinates that match query.

    Without a query, texts of signs are left out: there are hundreds.
    """
    places = _load(folder)
    names = [name for name in _matching(places, query)
             if query.strip() or not places[name].is_sign]
    lines = [f"{name}: x {places[name].x}, z {places[name].z}"
             for name in names[:_LISTED]]
    if len(names) > _LISTED:
        lines.append(f"and {len(names) - _LISTED} more")
    return "\n".join(lines) or f"no place matches {query!r}"


def find(folder, query):
    """Return the name and Place that query means.

    That is the place of that name, else the one with that alias, else the
    only one whose name and aliases hold every word. Signs count only where
    nothing else does. Raises PlaceError if query is only punctuation or
    blank, or if there is no such place or more than one.
    """
    places = _load(folder)
    wanted = _plain(query)
    if not wanted:
        raise PlaceError(f"{query!r} is not a name: try find_places")
    for signs in (False, True):
        known = {name: place for name, place in places.items()
                 if place.is_sign == signs}
        if wanted in known:
            return wanted, known[wanted]
        names = ([name for name, place in known.items()
                  if wanted in place.aliases] or _matching(known, query))
        if len(names) == 1:
            return names[0], known[names[0]]
        if names:
            raise PlaceError(f"{query!r} may be any of: "
                             + ", ".join(names[:_LISTED]))
    raise PlaceError(f"no place is called {query!r}: try find_places")
