"""A tiny stand-in for the files that BlueMap keeps, for the tests."""

import io
import json
import zipfile

import PIL.Image  # pylint: disable=import-error

_SIDES = ("up", "down", "north", "south", "west", "east")


def _box(low, high, texture="#all", **more):
    return {"from": low, "to": high, "faces": {
        side: {"texture": texture, "cullface": side} for side in _SIDES},
            **more}


_CUBE = {"elements": [_box([0, 0, 0], [16, 16, 16])]}
_STAIRS = {"textures": {"all": "block/stone"}, "elements": [
    _box([0, 0, 0], [16, 8, 16]), _box([8, 8, 0], [16, 16, 16])]}
_SHAPES = ("straight", "inner_left", "inner_right", "outer_left",
           "outer_right")
_TURNS = {"east": 0, "south": 90, "west": 180, "north": 270}
_LINKS = "east=false,north=false,south=false,west=false"
_DEFAULTS = {
    "air": "", "stone": "", "grass": "", "glass": "", "water": "", "torch": "",
    "odd": "", "log": "axis=y", "barrier": "", "lidless": "",
    "oak_leaves": "distance=7,persistent=false",
    "oak_slab": "type=bottom",
    "oak_stairs": "facing=north,half=bottom,shape=straight",
    "oak_fence": _LINKS, "glass_pane": _LINKS,
    "oak_fence_gate": "facing=north",
    "stone_wall": "east=none,north=none,south=none,up=true,west=none"}
_BLOCKSTATES = {
    "air": {"variants": {"": {"model": "block/air"}}},
    "stone": {"variants": {"": [{"model": "block/stone"},
                                {"model": "block/none"}]}},
    "grass": {"variants": {"": {"model": "block/grass"}}},
    "glass": {"variants": {"": {"model": "minecraft:block/glass"}}},
    "torch": {"variants": {"": {"model": "block/torch"}}},
    "odd": {"variants": {"": {"model": "block/odd"}}},
    "barrier": {"variants": {"": {"model": "block/air"}}},
    "lidless": {"variants": {"": {"model": "block/lidless"}}},
    "oak_leaves": {"variants": {"": {"model": "block/stone"}}},
    "log": {"variants": {"axis=y": {"model": "block/log"},
                         "axis=x": {"model": "block/log", "x": 90, "y": 90}}},
    "oak_slab": {"variants": {
        "type=bottom": {"model": "block/slab"},
        "type=top": {"model": "block/slab", "x": 180, "uvlock": True}}},
    "oak_stairs": {"variants": {
        f"facing={facing},half={half},shape={shape}": {
            "model": "block/stairs", "y": turn, "x": 180 * (half == "top")}
        for facing, turn in _TURNS.items() for half in ("bottom", "top")
        for shape in _SHAPES}},
    "oak_fence_gate": {"variants": {"": {"model": "block/post"}}},
    **dict.fromkeys(("oak_fence", "glass_pane", "stone_wall"), {"multipart": [
        {"apply": {"model": "block/post"}},
        {"when": {"north": "true|low"}, "apply": {"model": "block/arm"}},
        {"when": {"OR": [{"east": "true"}, {"AND": [
            {"south": "true"}, {"west": "true"}]}]},
         "apply": {"model": "block/arm", "y": 90}}]})}
_MODELS = {
    "air": {},
    "cube": _CUBE,
    "stone": {"parent": "block/cube", "textures": {"all": "block/stone"}},
    "glass": {"parent": "block/cube", "textures": {
        "all": {"sprite": "minecraft:block/glass"}}},
    "grass": {"textures": {"all": "block/stone"}, "elements": [{
        "from": [0, 0, 0], "to": [16, 16, 16], "faces": {
            side: {"texture": "#all", "cullface": side,
                   **({"tintindex": 0} if side == "up" else {})}
            for side in _SIDES}}]},
    # Whole, but nothing beside it hides its top.
    "lidless": {"textures": {"all": "block/stone"}, "elements": [{
        "from": [0, 0, 0], "to": [16, 16, 16], "faces": {
            side: {"texture": "#all",
                   **({} if side == "up" else {"cullface": side})}
            for side in _SIDES}}]},
    "log": {"textures": {"end": "block/lamp", "side": "block/stone"},
            "elements": [{"from": [0, 0, 0], "to": [16, 16, 16], "faces": {
                side: {"texture": "#end" if side in ("up", "down")
                       else "#side", "cullface": side} for side in _SIDES}}]},
    "slab": {"textures": {"all": "block/stone"},
             "elements": [{"from": [0, 0, 0], "to": [16, 8, 16], "faces": {
                 side: {"texture": "#all",
                        **({} if side == "up" else {"cullface": side})}
                 for side in _SIDES}}]},
    "stairs": _STAIRS,
    "torch": {"textures": {"all": "block/lamp"}, "elements": [{
        "from": [8, 0, 0], "to": [8, 8, 16],
        "rotation": {"origin": [8, 8, 8], "axis": "y", "angle": 45,
                     "rescale": True},
        "faces": {"west": {"texture": "#all", "uv": [0, 0, 8, 16],
                           "rotation": 90},
                  "south": {"texture": "#all"}}}]},  # Seen edge on.
    # Without "#", and with a name that nothing defines.
    "odd": {"textures": {"all": "block/stone"}, "elements": [{
        "from": [0, 0, 0], "to": [16, 16, 16],
        "rotation": {"origin": [8, 8, 8], "x": 0, "y": 90, "z": 0},
        "faces": {"up": {"texture": "all"}, "east": {"texture": "#no"}}}]},
    "post": {"textures": {"all": "block/stone"},
             "elements": [_box([6, 0, 6], [10, 16, 10])]},
    "arm": {"textures": {"all": "block/stone"},
            "elements": [_box([7, 6, 0], [9, 9, 9])]}}


def _png(colour, size=(16, 16), dot=None):
    image = PIL.Image.new("RGBA", size, colour)
    if dot:
        image.putpixel((0, 0), dot)
    file = io.BytesIO()
    image.save(file, "png")
    return file.getvalue()


def _pack(path, files):
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content if isinstance(content, bytes)
                             else json.dumps(content))


def write(folder):
    """Write the files into a folder, as BlueMap leaves them."""
    game = "assets/minecraft/"
    _pack(folder / "minecraft-client-2.jar", {
        "version.json": {"world_version": 4903,
                         "pack_version": {"resource_major": 88}},
        **{f"{game}blockstates/{name}.json": content
           for name, content in _BLOCKSTATES.items()},
        **{f"{game}models/block/{name}.json": content
           for name, content in _MODELS.items()},
        f"{game}textures/block/stone.png": _png((100, 100, 100, 255)),
        f"{game}textures/block/glass.png": _png((0, 0, 0, 0),
                                                dot=(255, 255, 255, 255)),
        f"{game}textures/block/water.png": _png((200, 200, 200, 128)),
        # Moves: three frames, one below the other.
        f"{game}textures/block/lamp.png": _png((250, 200, 0, 255), (16, 48)),
        f"{game}textures/block/lamp.png.mcmeta": {},
    })
    water = {"variants": {"": {"model": "block/water"}}}
    _pack(folder / "resourceExtensions.zip", {
        "pack.mcmeta": {"overlays": {"entries": [
            {"formats": {"min_inclusive": 4}, "directory": "older"},
            {"formats": {"min_inclusive": 5}, "directory": "new"},
            {"formats": {"max_inclusive": 87}, "directory": "old"},
            {"formats": {"min_inclusive": 89}, "directory": "future"}]}},
        f"{game}blockColors.json": {
            "minecraft:grass": "@grass", "minecraft:water": "#0000ff"},
        f"{game}blockstates/water.json": {"variants": {"": {"model": "bad"}}},
        f"older/{game}blockstates/water.json": {},
        f"new/{game}blockstates/water.json": water,
        f"old/{game}blockstates/water.json": {},
        f"future/{game}blockstates/water.json": {},
        f"{game}models/block/water.json": {
            "textures": {"still": "block/water"}},
        "assets/bluemap/textures/block/missing.png": _png((255, 0, 255, 255)),
    })
    _pack(folder / "defaultBlockstates.zip", {
        "data/minecraft/defaultBlockstates.json": {
            f"minecraft:{name}": f"minecraft:{name}[{state}]"
            for name, state in _DEFAULTS.items()}})
