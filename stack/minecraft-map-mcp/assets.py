"""Reads the game's block models and textures, from the files BlueMap keeps.

BlueMap downloads the game's client, whose jar holds them, and adds models
for what the game draws in code, like chests and water.
https://minecraft.wiki/w/Model and /Blockstates_definition describe the
format. Here x points east, y up and z south, and a block is 1 wide.
"""

import collections
import functools
import io
import json
import math
import re
import zipfile
from pathlib import Path

import numpy
import PIL.Image  # pylint: disable=import-error

# A flat piece of a model. corners is 4 x 3, anticlockwise from outside, uvs
# is 4 x 2, from 0 to 1 with v down, and texture is a name and a tint. hides
# is the neighbour, as a step like (0, 1, 0), that covers it, or None.
Quad = collections.namedtuple("Quad", "corners uvs texture hides")

# For each side of a box from (0, 0, 0) to (1, 1, 1), the corners that show
# the texture's top left, bottom left, bottom right and top right.
_SIDES = {
    "up": ((0, 1, 0), (0, 1, 1), (1, 1, 1), (1, 1, 0)),
    "down": ((0, 0, 1), (0, 0, 0), (1, 0, 0), (1, 0, 1)),
    "north": ((1, 1, 0), (1, 0, 0), (0, 0, 0), (0, 1, 0)),
    "south": ((0, 1, 1), (0, 0, 1), (1, 0, 1), (1, 1, 1)),
    "west": ((0, 1, 0), (0, 0, 0), (0, 0, 1), (0, 1, 1)),
    "east": ((1, 1, 1), (1, 0, 1), (1, 0, 0), (1, 1, 0)),
}
_STEPS = {"up": (0, 1, 0), "down": (0, -1, 0), "north": (0, 0, -1),
          "south": (0, 0, 1), "west": (-1, 0, 0), "east": (1, 0, 0)}
_NAMES = {step: side for side, step in _STEPS.items()}
# The game mixes these from the biome. They are those of plains.
_TINTS = {"@grass": 0x91BD59, "@foliage": 0x77AB2F, "@dry_foliage": 0xA37546,
          "@water": 0x3F76E4, "@redstone": 0xFF0000}


class AssetsError(Exception):
    """Says what is wrong with a block's name or state, or with the files."""


def _bare(name):
    return name.removeprefix("minecraft:")


def write(name, state):
    """Return a block as text, as the game writes it."""
    pairs = ",".join(f"{key}={value}" for key, value in sorted(state.items()))
    return f"{name}[{pairs}]" if pairs else name


def _turn(axis, degrees):
    """Return the matrix that turns by degrees around axis 0, 1 or 2."""
    cos, sin = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    first, second = (axis + 1) % 3, (axis + 2) % 3
    matrix = numpy.eye(3)
    matrix[first, first] = matrix[second, second] = cos
    matrix[first, second], matrix[second, first] = -sin, sin
    return matrix


def _project(side, corners):
    """Return the uvs of a texture laid over the whole side of a block."""
    top_left, bottom_left, _, top_right = numpy.array(_SIDES[side], float)
    away = corners - top_left
    return numpy.stack([away @ (top_right - top_left),
                        away @ (bottom_left - top_left)], axis=1)


def _matches(when, state):
    """Return whether a multipart's condition holds for a state."""
    if "OR" in when:
        return any(_matches(each, state) for each in when["OR"])
    if "AND" in when:
        return all(_matches(each, state) for each in when["AND"])
    return all(state.get(key) in str(value).lower().split("|")
               for key, value in when.items())


def _twist(element, corners):
    """Return an element's corners turned as its rotation says."""
    rotation = element.get("rotation")
    if not rotation:
        return corners
    if "axis" in rotation:
        angles = {rotation["axis"]: rotation["angle"]}
    else:
        angles = {axis: rotation.get(axis, 0) for axis in "xyz"}
    origin = numpy.array(rotation["origin"]) / 16
    corners = corners - origin
    for axis, angle in angles.items():
        axis = "xyz".index(axis)
        if rotation.get("rescale"):
            stretch = numpy.full(3, 1 / math.cos(math.radians(angle)))
            stretch[axis] = 1
            corners = corners * stretch
        corners = corners @ _turn(axis, angle).T
    return corners + origin


def is_whole(quad):
    """Return whether a quad covers a whole side of a block."""
    size = numpy.ptp(quad.corners, axis=0)
    return quad.hides is not None and sorted(size.round(6)) == [0, 1, 1]


class Assets:
    """The blocks, models and textures of the newest client in a folder.

    Use it in a with statement, which closes the files at the end. Raises
    AssetsError if the folder lacks BlueMap's files.
    """

    def __init__(self, folder):
        clients = sorted(Path(folder).glob("minecraft-client-*.jar"),
                         key=lambda path: path.stat().st_mtime)
        extra, defaults = (Path(folder) / f"{name}.zip" for name in (
            "resourceExtensions", "defaultBlockstates"))
        if not clients or not extra.exists() or not defaults.exists():
            raise AssetsError("BlueMap has not downloaded the game's files")
        self._jar = zipfile.ZipFile(clients[-1])
        self._extra = zipfile.ZipFile(extra)
        version = json.loads(self._jar.read("version.json"))
        self.data_version = version["world_version"]
        pack = version["pack_version"]["resource_major"]
        overlays = json.loads(self._extra.read("pack.mcmeta"))["overlays"]
        # The last overlay for this version wins, then BlueMap, then the game.
        self._places = [
            (self._extra, f"{entry['directory']}/assets/")
            for entry in reversed(overlays["entries"])
            if entry["formats"].get("min_inclusive", 0) <= pack
            <= entry["formats"].get("max_inclusive", pack)]
        self._places += [(self._extra, "assets/"), (self._jar, "assets/")]
        self._tints = self._json("minecraft/blockColors.json")
        with zipfile.ZipFile(defaults) as file:
            self._defaults = json.loads(
                file.read("data/minecraft/defaultBlockstates.json"))
        self._definition = functools.cache(
            lambda name: self._json(f"minecraft/blockstates/{name}.json"))
        self._values = functools.cache(self._find_values)
        self._model = functools.cache(self._load_model)
        self.texture = functools.cache(self._load_texture)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._jar.close()
        self._extra.close()
        for cache in (self._definition, self._values, self._model,
                      self.texture):
            cache.cache_clear()

    def _read(self, path):
        """Return a file's bytes; KeyError if there is none."""
        for archive, folder in self._places:
            try:
                return archive.read(folder + path)
            except KeyError:
                pass
        raise KeyError(path)

    def _json(self, path):
        return json.loads(self._read(path))

    def _path(self, kind, name, suffix):
        space, _, rest = name.rpartition(":")
        return f"{space or 'minecraft'}/{kind}/{rest}{suffix}"

    def state(self, text):
        """Return a block like "oak_slab[type=top]" as (name, state).

        The state is a dict with all of the block's properties, the game's
        defaults for those not given. Raises AssetsError if the game has no
        such block or property. Leaves stay, unless the text says otherwise:
        the game's default is for those of a tree, which wither without it.
        """
        found = re.fullmatch(r"(?:minecraft:)?(\w+)(?:\[(.*)\])?", text)
        name = found[1] if found else text
        if name in ("cave_air", "void_air"):
            name = "air"
        default = self._defaults.get(f"minecraft:{name}")
        if not found or default is None:
            words = set(re.findall(r"[a-z]+", name))
            near = sorted(
                (_bare(other) for other in self._defaults),
                key=lambda other: (-len(words & set(other.split("_"))),
                                   len(other), other))[:5]
            raise AssetsError(f"no block {name!r}; maybe {', '.join(near)}")
        pairs = default[:-1].split("[")[1].split(",")
        defaults = dict(pair.split("=") for pair in pairs if pair)
        if "persistent" in defaults:
            defaults["persistent"] = "true"
        state = dict(defaults)
        for pair in filter(None, (found[2] or "").split(",")):
            key, _, value = pair.partition("=")
            if key not in state:
                raise AssetsError(f"{name} has no property {key!r}, only "
                                  f"{', '.join(state) or 'none'}")
            allowed = self._values(name, key, defaults[key])
            if allowed and value not in allowed:
                raise AssetsError(f"{name}'s {key} is one of "
                                  f"{', '.join(sorted(allowed))}")
            kind = r"\d+" if defaults[key].isdigit() else "[a-z_]+"
            if not re.fullmatch(kind, value):
                raise AssetsError(f"{name}'s {key} is like {defaults[key]}, "
                                  f"not {value!r}")
            state[key] = value
        return name, state

    def _find_values(self, name, key, default):
        """Return the values of a property; none if it changes no model.

        The game's files name the values only where a model depends on them.
        """
        if default in ("true", "false"):
            return {"true", "false"}
        definition = self._definition(name)
        pattern = rf"(?:^|,){key}=(\w+)"
        values = {value for variant in definition.get("variants", ())
                  for value in re.findall(pattern, variant)}
        conditions = [part.get("when", {})
                      for part in definition.get("multipart", ())]
        for condition in conditions:  # It grows meanwhile.
            conditions += condition.get("OR", []) + condition.get("AND", [])
            if key in condition:
                values.update(str(condition[key]).split("|"))
        return values and values | {default}

    def _variants(self, name, state):
        """Return the models, with their turns, that make up a block."""
        definition = self._definition(name)
        chosen = [part["apply"] for part in definition.get("multipart", ())
                  if _matches(part.get("when", {}), state)]
        for conditions, model in definition.get("variants", {}).items():
            pairs = [pair.split("=") for pair in conditions.split(",") if pair]
            if all(state.get(key) == value for key, value in pairs):
                chosen.append(model)
                break
        # Of several at random, the first.
        return [model[0] if isinstance(model, list) else model
                for model in chosen]

    def _load_model(self, name):
        """Return a model's elements and textures, its parents' included."""
        elements, textures = None, {}
        while name:
            model = self._json(self._path("models", name, ".json"))
            textures = {**model.get("textures", {}), **textures}
            elements = elements or model.get("elements")
            name = model.get("parent")
        if "still" in textures:  # Water or lava.
            elements = [{"from": [0, 0, 0], "to": [16, 16, 16], "faces": {
                side: {"texture": "#still", "cullface": side, "tintindex": 0}
                for side in _SIDES}}]
        return elements or [], textures

    def quads(self, name, state):
        """Return a block's Quads; none for one without a model."""
        colour = self._tints.get(f"minecraft:{name}")
        colour = _TINTS.get(colour, colour)
        if isinstance(colour, str):
            colour = int(colour.removeprefix("#"), 16)
        quads = []
        for variant in self._variants(name, state):
            turn = (_turn(1, -variant.get("y", 0))
                    @ _turn(0, -variant.get("x", 0)))
            elements, textures = self._model(variant["model"])
            for element in elements:
                for side, face in element["faces"].items():
                    quads.append(self._quad(
                        element, side, face, textures, colour, turn,
                        variant.get("uvlock")))
        return quads

    def boxes(self, name, state):
        """Return the (low, high) corners of a block's boxes, as [x, y, z].

        How a single box is tilted is not taken into account.
        """
        found = []
        for variant in self._variants(name, state):
            turn = (_turn(1, -variant.get("y", 0))
                    @ _turn(0, -variant.get("x", 0)))
            for element in self._model(variant["model"])[0]:
                ends = (numpy.array([element["from"], element["to"]]) / 16
                        - 0.5) @ turn.T + 0.5
                found.append((ends.min(axis=0), ends.max(axis=0)))
        return found

    def _quad(self, element, side, face, textures, colour, turn, uvlock):
        """Return one side of an element, turned, as a Quad."""
        low, high = (numpy.array(element[end]) / 16 for end in ("from", "to"))
        corners = low + numpy.array(_SIDES[side]) * (high - low)
        if "uv" in face:
            left, top, right, bottom = numpy.array(face["uv"]) / 16
            uvs = numpy.array([(left, top), (left, bottom),
                               (right, bottom), (right, top)])
        else:
            uvs = _project(side, corners)
        uvs = numpy.roll(uvs, -(face.get("rotation", 0) // 90), axis=0)
        corners = (_twist(element, corners) - 0.5) @ turn.T + 0.5
        if uvlock:
            step = turn @ _STEPS[side]
            uvs = _project(_NAMES[tuple(step.round().astype(int).tolist())],
                           corners)
        # A name of the model's own, though some leave out its "#".
        texture = "#" + face["texture"].removeprefix("#")
        while isinstance(texture, str) and texture.startswith("#"):
            texture = textures.get(texture[1:], "bluemap:block/missing")
        if isinstance(texture, dict):
            texture = texture["sprite"]
        hides = None
        if "cullface" in face:
            step = turn @ _STEPS[face["cullface"]]
            hides = tuple(step.round().astype(int).tolist())
        return Quad(corners, uvs, (
            texture, colour if "tintindex" in face else None), hides)

    def _load_texture(self, name, tint):
        """Return a texture as an RGBA image, its first frame if it moves."""
        path = self._path("textures", name, ".png")
        image = PIL.Image.open(io.BytesIO(self._read(path))).convert("RGBA")
        try:
            self._read(path + ".mcmeta")
            side = min(image.size)
            image = image.crop((0, 0, side, side))
        except KeyError:
            pass  # It does not move.
        if tint is not None:
            pixels = numpy.array(image, float)
            pixels[:, :, :3] *= numpy.array(
                [tint >> 16, tint >> 8 & 255, tint & 255]) / 255
            image = PIL.Image.fromarray(pixels.round().astype("u1"))
        return image

    def fills(self, name, state):
        """Return whether a block hides all that lies behind it."""
        covered = set()
        for quad in self.quads(name, state):
            alpha = self.texture(*quad.texture).getchannel("A")
            if is_whole(quad) and alpha.getextrema()[0] == 255:
                covered.add(quad.hides)
        return len(covered) == 6
