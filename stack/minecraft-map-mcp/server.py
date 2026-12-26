"""MCP server for pictures, maps and 3D models of the Minecraft world.

The bot of minecraft-mcp sees blocks, not pictures. BlueMap, a mod on the
server, draws the world as a web page. This server opens that page in a
browser without a screen and saves what it drew under _OUT_DIR. office-mcp then
puts the file in Nextcloud, so this container holds no password.

For a model it reads the blocks from the world save (world.py), makes a
solid of them (model.py) and has print-mcp draw it and put it in Nextcloud.
places.py finds a building by the name the town's NPCs know it by.
blockmap.py draws the same blocks as text, for their coordinates.

What is not built yet, a caller designs in steps, which design.py turns into
blocks. glb.py makes a view of them with the game's textures (assets.py),
and model.py a solid to print. bedrock.py brings in structures from the
Bedrock edition.
placing.py puts designs into the world and takes them out.
"""
# The host's pylint predates Python 3.12, which the image runs.
# pylint: disable=no-member,unsubscriptable-object

import asyncio
import base64
import contextlib
import datetime
import io
import json
import math
import re
import time
from pathlib import Path
from typing import Annotated
from typing import Literal

import mcp  # pylint: disable=import-error
import PIL.Image  # pylint: disable=import-error
import pydantic  # pylint: disable=import-error
from mcp.server.mcpserver import Image  # pylint: disable=import-error
from mcp.server.mcpserver import MCPServer  # pylint: disable=import-error
# A ToolError's message reaches the caller; any other exception shows
# only "Error executing tool <name>".
from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)
from mcp.types import ToolAnnotations  # pylint: disable=import-error
from playwright import async_api  # pylint: disable=import-error

import assets
import bedrock
import blockmap
import design
import glb
import model
import places
import placing
import world

_BLUEMAP = "http://minecraft-java:8100/"
_OFFICE = "http://office-mcp:8000/mcp"
_OUT_DIR = Path("/home/abelardojara/workspace/agent-files")
_PRINT = "http://print-mcp:8000/mcp"
_MODELS = Path("/home/abelardojara/workspace/3d-print/models")
_REGIONS = Path("/region")
_BOTS = Path("/ai-bots")
_BLUEMAP_FILES = Path("/bluemap")
_SCHEMATICS = Path("/schematics")
_MAX_STEPS = 2000  # In one call.
_MOST_SHOWN = 500  # Steps of a design, in a reply.
_MAX_SIDE = 256  # Blocks: about 650,000 triangles for the city.
_MAX_MAP_SIDE = 128  # Blocks: some 20,000 characters of text.
_SIDE = 48  # For a point with nothing to tell its size.
_REACH = 64  # How far around a point to look for its building's walls.
_MARGIN = 3  # Blocks of ground to show around a building.
_PREVIEW_S = 120  # For print-mcp to draw a model and upload it.
_FETCH_S = 130  # For print-mcp to fetch a file; its own limit is 120.
# Two lines of the printer's 0.4 mm nozzle. A thinner wall prints badly.
_THINNEST_MM = 0.8
_SIZE = {"width": 1920, "height": 1080}
_GROUND = 68  # The height of the city's streets.
# BlueMap's camera sees 75 degrees from top to bottom.
_BLOCKS_PER_DISTANCE = 2 * math.tan(math.radians(75 / 2))
# From distance 1000 (1535 blocks) BlueMap drops its detailed tiles, and
# _IS_DRAWN would wait for them in vain.
_MAX_BLOCKS = 1500
# The end of BlueMap's address: rotation, angle, tilt, ortho and controls.
_VIEWS = {"angled": "0:0.8:0:0:perspective", "top": "0:0:0:1:flat"}
# There is no GPU here, so Chromium draws WebGL on the CPU.
_CHROMIUM_ARGS = ["--use-angle=swiftshader", "--enable-unsafe-swiftshader"]
# For one picture, and again for its link. The browser holds the lock
# meanwhile, so this keeps a stuck one from blocking the calls after it.
_TIMEOUT_S = 60
# These two scripts use fields of BlueMap's own, which an update may rename.
# They stop then: the picture could be coarse or half drawn otherwise.
#
# Draw blocks, not the coarse map, this far from the middle: all of the
# city. BlueMap's default is 100.
_SHOW_DETAIL = """() => {
  const viewer = window.bluemap?.mapViewer;
  if (!viewer?.map?.hiresTileManager) return false;
  if (!("loadedHiresViewDistance" in viewer.data))
    throw new Error("this version of BlueMap needs a change in _SHOW_DETAIL");
  viewer.data.loadedHiresViewDistance = 200;
  viewer.updateLoadedMapArea();
  return true;
}"""
# True once no part of the map has been loading for four checks in a row.
_IS_DRAWN = """() => {
  const map = window.bluemap.mapViewer.map;
  const parts = [map.hiresTileManager, ...map.lowresTileManager];
  if (!parts.every(part => "currentlyLoading" in part && "loadTimeout" in part))
    throw new Error("this version of BlueMap needs a change in _IS_DRAWN");
  const busy = parts.some(
      part => part.currentlyLoading || part.loadTimeout || !part.tiles.size);
  window.idleChecks = busy ? 0 : (window.idleChecks || 0) + 1;
  return window.idleChecks >= 4;
}"""
# Only the canvas: buttons and the names and heads of players lie over it.
_PICTURE = """() => window.bluemap.mapViewer.renderer.domElement
    .toDataURL("image/jpeg", 0.85)"""
# LibreChat drops a picture over its limit for a tool's reply, counted in
# base64: 240,000 characters for a model with a context of 200,000 tokens and
# 157,284 for one of 131,072. This leaves room for the text beside it.
_MOST_BASE64 = 150_000
_COPY_WIDTH = 1280  # To start with; its height follows.
_COPY_QUALITY = 70
# One browser at a time: each uses several cores and a gigabyte.
_BROWSER_LOCK = asyncio.Lock()

server = MCPServer("minecraft-map", instructions=(
    "Takes pictures of the family Minecraft server from above, of the city "
    "or of any coordinates, and exports a building, by name, or an area as "
    "a 3D model to view or print. Designs new buildings, boats or anything "
    "else in blocks with design_model, brings in Bedrock's structure files "
    "with import_structure, and makes them printable with "
    "print_design. Always give the user the links they return. "
    "place_design builds a design in the world, and unplace_design takes it "
    "out again. "
    "For exact coordinates, like a building's edges, use read_block_map. "
    "The print server slices and prints a model."))


def _address(x, z, blocks, view):
    """Return BlueMap's address for a view with its middle at x, z."""
    distance = round(blocks / _BLOCKS_PER_DISTANCE)
    return (f"{_BLUEMAP}#world:{x}:{_GROUND}:{z}:{distance}:"
            f"{_VIEWS[view]}")


async def _draw(address):
    """Return a JPEG of the map at address; ToolError if it does not load."""
    async with async_api.async_playwright() as playwright:
        try:
            async with asyncio.timeout(_TIMEOUT_S), \
                    await playwright.chromium.launch(
                        args=_CHROMIUM_ARGS) as browser:
                page = await browser.new_page(viewport=_SIZE)
                page.set_default_timeout(0)  # The limit above covers all.
                await page.goto(address)
                await page.wait_for_function(_SHOW_DETAIL)
                await page.wait_for_function(_IS_DRAWN, polling=250)
                data_url = await page.evaluate(_PICTURE)
        except (async_api.Error, TimeoutError) as err:
            raise ToolError(f"BlueMap did not draw the map: {err!r}") from err
    return base64.b64decode(data_url.partition(",")[2])


def _small_copy(picture):
    """Return a JPEG shrunk until its base64 fits in _MOST_BASE64."""
    image = PIL.Image.open(io.BytesIO(picture)).convert("RGB")
    width = min(_COPY_WIDTH, image.width)
    while True:
        copy = io.BytesIO()
        image.resize((width, round(image.height * width / image.width))).save(
            copy, "jpeg", quality=_COPY_QUALITY)
        data = copy.getvalue()
        if len(base64.b64encode(data)) <= _MOST_BASE64:
            return data
        width = width * 4 // 5


async def _share(path):
    """Return office-mcp's link line for a file in _OUT_DIR.

    Never raises: the picture is already saved, so the line says why there
    is no link instead.
    """
    try:
        async with asyncio.timeout(_TIMEOUT_S), \
                mcp.Client(_OFFICE) as office:
            result = await office.call_tool("share_file", {"path": str(path)})
        text = result.content[0].text
    except Exception as err:  # pylint: disable=broad-except
        return f"Link: none (office-mcp failed: {err!r})"
    return f"Link: none ({text})" if result.is_error else text


@server.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, openWorldHint=False))
async def take_map_picture(
        x: int = -40, z: int = 92,
        blocks: Annotated[int, pydantic.Field(ge=30, le=_MAX_BLOCKS)] = 300,
        view: Literal["angled", "top"] = "angled") -> list:
    """Take a picture of the Minecraft world from above, by daylight.

    Without arguments it shows the whole city, Wolf Ridge. x and z are the
    middle of the picture and blocks is how much of the world it spans from
    top to bottom: about 60 for one building. "angled" looks north and
    down, like a drone; "top" looks straight down, with north up.

    It shows the overworld's surface as BlueMap last drew it; black parts
    are not drawn yet or did not load. Players are left out. It takes about
    20 seconds.

    Returns the saved path, a link for the user or the reason there is
    none, and a smaller copy of the picture. Fails if BlueMap does not draw
    the map.
    """
    async with _BROWSER_LOCK:
        picture = await _draw(_address(x, z, blocks, view))
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        path = _OUT_DIR / f"{stamp}-minecraft-map.jpg"
        path.write_bytes(picture)
    small = await asyncio.to_thread(_small_copy, picture)
    return [f"Saved: {path}\n{await _share(path)}",
            Image(data=small, format="jpeg")]


def _area_of(place):
    """Return a places.Place's area as (west, north, width, depth)."""
    if place.is_building:
        west, north = place.x - _REACH, place.z - _REACH
        side = 2 * _REACH + 1
        found = model.outline(
            world.read(_REGIONS, west, north, side, side), _REACH, _REACH,
            place.y - 1 - world.BOTTOM)
        if found:
            return (west + found[0] - _MARGIN, north + found[1] - _MARGIN,
                    found[2] + 2 * _MARGIN, found[3] + 2 * _MARGIN)
    return place.area or (place.x - _SIDE // 2, place.z - _SIDE // 2,
                          _SIDE, _SIDE)


def _export(area, size_mm, bottom_y, stem):
    """Write a model of an area to _MODELS; return its path and a summary.

    Raises ToolError if the area is too big, and what world.read does.
    """
    west, north, width, depth = area
    if max(width, depth) > _MAX_SIDE:
        raise ToolError(f"that place is {width} by {depth} blocks, over "
                        f"{_MAX_SIDE}: give x, z, width and depth")
    kinds = world.read(_REGIONS, west, north, width, depth)
    bottom = (model.ground(kinds) if bottom_y is None
              else bottom_y - world.BOTTOM)
    solid = model.solidify(kinds, bottom)
    path = _MODELS / f"{_stamped(stem)}.stl"
    scale = size_mm / max(solid.shape)
    model.write_stl(solid, scale, path)
    return path, "\n".join([
        f"Model: {path}",
        f"Area: x {west} to {west + width - 1}, z {north} to "
        f"{north + depth - 1}, from y {bottom + world.BOTTOM} up",
        *_scale_lines(scale, "a larger size_mm or a smaller area")])


def _stamped(stem):
    """Return a new file name, without its ending, made of stem and time."""
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    return f"{stem}-{stamp}"


def _scale_lines(scale, remedy):
    """Return lines on the mm per block, with a warning if that is thin."""
    lines = [f"Scale: {scale:.2f} mm per block"]
    if round(scale, 6) < _THINNEST_MM:
        lines.append(f"Walls one block thick are under {_THINNEST_MM} mm and "
                     f"may not print: use {remedy}")
    return lines


async def _preview(path):
    """Return print-mcp's text, with links, and picture of a model.

    A picture too large for LibreChat is made smaller.

    Never raises: the model is already saved, so a line says why there is
    no preview instead.
    """
    try:
        async with asyncio.timeout(_PREVIEW_S), mcp.Client(_PRINT) as printer:
            result = await printer.call_tool("preview_model",
                                             {"path": str(path)})
        if result.is_error:
            return [f"Preview: none ({result.content[0].text})"]
        return [Image(data=await asyncio.to_thread(
            _small_copy, base64.b64decode(part.data)), format="jpeg")
                if part.type == "image" and len(part.data) > _MOST_BASE64
                else part for part in result.content]
    except Exception as err:  # pylint: disable=broad-except
        return [f"Preview: none (print-mcp failed: {err!r})"]


@server.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, openWorldHint=False))
async def export_model(
        place: str = "", x: int | None = None, z: int | None = None,
        width: Annotated[int | None, pydantic.Field(
            ge=1, le=_MAX_SIDE)] = None,
        depth: Annotated[int | None, pydantic.Field(
            ge=1, le=_MAX_SIDE)] = None,
        size_mm: Annotated[float, pydantic.Field(ge=10, le=300)] = 120,
        bottom_y: Annotated[int | None, pydantic.Field(
            ge=world.BOTTOM, lt=world.BOTTOM + world.HEIGHT)] = None) -> list:
    """Export a building or area of the Minecraft world as a 3D model.

    Give the name of a place, as find_places lists them, or x and z, the
    middle of the area. width is its blocks from west to east and depth from
    north to south. Without them a named building's outline is found from
    its walls, else a place gets its known area, and any other point 48 by
    48. Neighbours that touch come out together: if the picture shows too
    much or too little, call again with x, z, width and depth, starting from
    the area in the reply.

    size_mm is the model's longest side. The model starts at the area's
    lowest ground, or at height bottom_y, on a plate two blocks thick.

    Every block becomes a full cube, also stairs, slabs and fences. Torches,
    signs, plants, rails and the like are left out, closed rooms are filled
    and whatever hangs free is dropped, so that it can be printed. It shows
    the overworld as last saved, up to five minutes ago.

    Returns the STL file, for the print server's slice_model, with its area
    and scale, a picture, and links for the user to the picture and to the
    model in a 3D viewer. Printing is a separate step.
    """
    if (x is None) != (z is None) or bool(place) == (x is not None):
        raise ToolError("give either a place or both x and z")
    try:
        stem = "minecraft"
        if place:
            name, found = await asyncio.to_thread(places.find, _BOTS, place)
            stem = f"{stem}-{name.replace(' ', '-')}"
            x, z = found.x, found.z
        if place and width is None and depth is None:
            area = await asyncio.to_thread(_area_of, found)
        else:
            width, depth = width or _SIDE, depth or _SIDE
            area = (x - width // 2, z - depth // 2, width, depth)
        path, summary = await asyncio.to_thread(
            _export, area, size_mm, bottom_y, stem)
    except (places.PlaceError, world.WorldError) as err:
        raise ToolError(str(err)) from err
    return [summary, *await _preview(path)]


@server.tool(annotations=ToolAnnotations(
    readOnlyHint=True, openWorldHint=False))
def find_places(query: str = "") -> str:
    """List named places in the Minecraft world, with their coordinates.

    query keeps those whose name or other names hold all of its words. With
    one, places known only from the text of a sign are listed too.
    """
    return places.listing(_BOTS, query)


@server.tool(annotations=ToolAnnotations(
    readOnlyHint=True, openWorldHint=False))
def read_block_map(
        x: int, z: int,
        width: Annotated[int, pydantic.Field(ge=1, le=_MAX_MAP_SIDE)] = 64,
        depth: Annotated[int, pydantic.Field(ge=1, le=_MAX_MAP_SIDE)] = 64,
        ground_y: Annotated[int | None, pydantic.Field(
            ge=world.BOTTOM, lt=world.BOTTOM + world.HEIGHT)] = None) -> str:
    """Read which blocks stand where, in a text map with exact coordinates.

    Use it to find a building's edges, for example before export_model. x
    and z are the middle of the area, width its blocks from west to east
    and depth from north to south.

    The map shows how far each column rises above ground_y, or above the
    area's lowest ground without it. Raise ground_y to leave out low things,
    like a pier beside a ship. First come the groups of touching columns
    with their edges, then a line for each z with the x that rise.

    Water is a block here. Torches, signs, plants, rails and the like are
    left out. It shows the overworld as last saved, up to five minutes ago.
    """
    west, north = x - width // 2, z - depth // 2
    try:
        kinds = world.read(_REGIONS, west, north, width, depth)
    except world.WorldError as err:
        raise ToolError(str(err)) from err
    return blockmap.draw(kinds, west, north, ground_y)


def _load_steps(name):
    """Return the steps of a saved design; ToolError if there is none."""
    # Any other character could lead out of the folder.
    if re.fullmatch(r"[\w-]+", name):
        try:
            text = (_MODELS / f"{name}.json").read_text(encoding="utf-8")
            return json.loads(text)["steps"]
        except FileNotFoundError:
            pass
    raise ToolError(f"there is no design {name!r}; read_design lists them")


@contextlib.contextmanager
def _built(steps):
    """Give the design.Design of steps, and the assets.Assets it uses.

    Raises ToolError if a step is wrong, or for what else design.py, glb.py
    and assets.py refuse meanwhile.
    """
    try:
        with assets.Assets(_BLUEMAP_FILES) as blocks:
            yield design.Design(steps, blocks), blocks
    except (assets.AssetsError, design.DesignError) as error:
        raise ToolError(str(error)) from error


def _clean(name):
    """Return a name made of small letters, digits and hyphens."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "design"


def _save_design(name, steps):
    """Write a design's files; return its GLB's path and a summary.

    Raises ToolError if a step is wrong or there is nothing to see.
    """
    path = _MODELS / f"{_stamped(_clean(name))}.glb"
    with _built(steps) as (built, blocks):
        glb.write(built, blocks, path)
    path.with_suffix(".json").write_text(
        json.dumps({"steps": steps}, indent=0), encoding="utf-8")
    width, depth, height = built.cells.shape
    counts = built.counts()
    used = ", ".join(f"{number} {block}" for block, number in counts[:12])
    if len(counts) > 12:
        used += f" and {len(counts) - 12} other kinds"
    return path, "\n".join([
        f"Design: {path.stem}",
        f"Size: {width} east to west, {depth} north to south, {height} high; "
        "lowest northwest corner at {} {} {}".format(*built.origin),
        f"Blocks: {used}"])


@server.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, openWorldHint=False))
async def design_model(
        name: Annotated[str, pydantic.Field(min_length=1, max_length=40)],
        steps: Annotated[list[str], pydantic.Field(
            min_length=1, max_length=_MAX_STEPS)],
        change: str = "") -> list:
    """Design a house, boat or anything else in Minecraft blocks, in 3D.

    You are the designer: turn the user's wish into steps, done in order,
    each a line of text in the way of the game's commands:

      fill x1 y1 z1 x2 y2 z2 BLOCK          a box, both corners included
      cylinder x1 y1 z1 x2 y2 z2 BLOCK      upright, as wide as its box
      cylinder_x, cylinder_z                the same, lying along x or z
      ellipsoid x1 y1 z1 x2 y2 z2 BLOCK     a ball or egg that fills the box
      line x1 y1 z1 x2 y2 z2 BLOCK          a straight or slanted line
      setblock x y z BLOCK                  one block

    After BLOCK may follow "hollow", a shell with air inside, or "replace
    OTHER", which changes only blocks of that name. Fill with air to cut
    openings. x grows to the east, y up and z to the south; negative numbers
    are fine. No side may be over 128 blocks.

    BLOCK is a name of the game, with its state if needed:
    oak_stairs[facing=north,half=top], oak_log[axis=x], oak_slab[type=top].
    Stairs face the way one climbs them, so a roof's south slope has
    facing=north. A door needs two blocks, [half=lower] and [half=upper], a
    bed [part=foot] and [part=head]. Fences, walls and panes join and stairs
    turn corners by themselves.

    To make it good: use a palette of 4 to 8 blocks that go together, a base,
    corner posts, a roof that hangs over, windows set in, and depth in every
    wall. A house needs a floor, a door 2 high, rooms at least 3 high and
    light. Shape a boat's hull layer by layer, narrower at the bow and lower
    down. Look at the picture that comes back, and correct what is wrong
    before you show it.

    To change an earlier design, give its name from the reply as change:
    steps are then added after its own, and it is saved as a new design.

    Returns the design's name, its size and blocks, a picture from the
    southeast, and links for the user to the picture and to a 3D view with
    the game's textures. Nothing is built in the world.
    """
    if change:
        steps = _load_steps(change) + steps
    path, summary = await asyncio.to_thread(_save_design, name, steps)
    return [summary, *await _preview(path)]


@server.tool(annotations=ToolAnnotations(
    readOnlyHint=True, openWorldHint=False))
def read_design(name: str = "") -> str:
    """List the saved designs, or return the steps of one.

    A design can have thousands of steps: the first 500 are returned.
    """
    if name:
        steps = _load_steps(name)
        if len(steps) > _MOST_SHOWN:
            steps = [*steps[:_MOST_SHOWN],
                     f"and {len(steps) - _MOST_SHOWN} more"]
        return "\n".join(steps)
    saved = sorted(_MODELS.glob("*.json"),
                   key=lambda path: path.stat().st_mtime, reverse=True)
    return "\n".join(path.stem for path in saved) or "No designs yet"


@server.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, openWorldHint=False))
async def print_design(
        name: str,
        size_mm: Annotated[float, pydantic.Field(ge=10, le=300)] = 120
        ) -> list:
    """Make a design of design_model ready for the 3D printer.

    name is the design's, from design_model's reply or read_design. size_mm
    is the model's longest side; print time grows fast with it.

    The design becomes one closed solid on a plate one block thick. Stairs
    and slabs keep their shape and any other block becomes a full cube.
    Torches, signs, plants, rails and the like are left out, closed rooms
    are filled and whatever hangs free is dropped. It has one colour.

    Returns the STL file, for the print server's slice_model, with its
    scale, a picture, and links for the user to the picture and to the model
    in a 3D viewer. Slicing and printing are separate steps.
    """
    def export():
        with _built(_load_steps(name)) as (built, _):
            solid = model.solidify(built.halves(), 1)
        scale = size_mm / max(solid.shape)
        path = _MODELS / f"{_stamped(name + '-print')}.stl"
        model.write_stl(solid, scale, path)
        return path, "\n".join([f"Model: {path}", *_scale_lines(
            2 * scale, "a larger size_mm")])

    path, summary = await asyncio.to_thread(export)
    return [summary, *await _preview(path)]


@server.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, openWorldHint=True))
async def import_structure(source: str, name: str = "") -> list:
    """Bring in a structure from Minecraft Bedrock, as a design, in 3D.

    source is a .mcstructure file, which a structure block exports in
    Bedrock on Windows, or a zip with one: its name in the "3D Prints" folder
    in Nextcloud, where the user puts it, or a direct link. name is what to
    call the design; without it, the file's name.

    It becomes a design like those of design_model, and every tool that
    takes a design's name takes its name too. What is written on signs, what
    is in chests, and creatures are left out. No side may be over 128 blocks.

    Returns what design_model does, and which blocks the server's version
    of the game does not have. Nothing is built in the world.
    """
    try:
        async with asyncio.timeout(_FETCH_S), mcp.Client(_PRINT) as printer:
            result = await printer.call_tool("fetch_model",
                                             {"source": source})
    except Exception as error:  # pylint: disable=broad-except
        raise ToolError(f"print-mcp, which fetches it, failed: {error!r}"
                        ) from error
    text = result.content[0].text
    if result.is_error:
        raise ToolError(text)
    found = [Path(line.removeprefix("Saved: ")) for line in text.splitlines()
             if line.endswith(".mcstructure")]
    if len(found) != 1:
        raise ToolError(f"{source} holds {len(found)} .mcstructure files, "
                        "not one")

    def convert():
        with assets.Assets(_BLUEMAP_FILES) as blocks:
            steps, missing = bedrock.steps(found[0], blocks)
        left_out = "Left out, as the server has no such blocks: " + (
            ", ".join(f"{number} {block}" for block, number
                      in missing.most_common()))
        if not steps and missing:
            raise ToolError(f"nothing is left of it. {left_out}")
        path, summary = _save_design((name or Path(source).stem)[:40], steps)
        if missing:
            summary += f"\n{left_out}"
        return path, summary

    try:
        path, summary = await asyncio.to_thread(convert)
    except (assets.AssetsError, bedrock.BedrockError) as error:
        raise ToolError(str(error)) from error
    return [summary, *await _preview(path)]


def _placements():
    """Return {name: record} of what stands in the world, the oldest first."""
    records = {path.stem.removeprefix("placed-"): json.loads(
        path.read_text(encoding="utf-8"))
               for path in _SCHEMATICS.glob("placed-*.json")}
    return dict(sorted(records.items(), key=lambda item: item[1]["made"]))


def _overlaps(one, other):
    """Return whether two records of _placements share a block."""
    return all(one["low"][axis] < other["low"][axis] + other["size"][axis]
               and other["low"][axis] < one["low"][axis] + one["size"][axis]
               for axis in range(3))


@server.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, openWorldHint=False))
async def place_design(
        name: str, x: int, y: int, z: int, turn: Literal[0, 90, 180, 270] = 0,
        clear_space: bool = False, replace_blocks: bool = False) -> str:
    """Build a design in the family's Minecraft world, at once.

    Call it only when the user asked to place this design, at a place the
    user knows of. x, y and z are where its lowest northwest corner goes: y
    is the height of its lowest layer, so a floor in place of the grass goes
    where the grass is. read_block_map shows heights and free ground, and
    find_places what is near. turn is in degrees, clockwise from above.

    Air in the design changes nothing, unless clear_space empties the whole
    box, for example inside a hill. If blocks are in the way, it changes
    nothing and says which. Tell the user, and set replace_blocks only when
    the user agrees: the family builds there too.

    What stood there is saved first, so unplace_design can take the design
    out again at any time. BotBuilder, whom others may be using, flies there
    for some seconds and back.

    Returns the placement's name, for unplace_design, and its box.
    """
    def prepare():
        with _built(_load_steps(name)) as (built, _):
            built.turn(turn // 90)
        east, south, height = built.cells.shape
        if y < world.BOTTOM or y + height > world.BOTTOM + world.HEIGHT:
            raise ToolError(f"the world goes from y {world.BOTTOM} to "
                            f"{world.BOTTOM + world.HEIGHT - 1}, and the "
                            f"design is {height} high")
        # The design's name ends in the time it was made.
        placement = _stamped(re.sub(r"(-\d+){3}$", "", name))
        source = _SCHEMATICS / f"placed-{placement}.schem"
        built.write_schematic(source, (x, y, z))
        return placement, source, built.names(), (east, height, south)

    async with placing.LOCK:
        placement, source, names, size = await asyncio.to_thread(prepare)
        record = source.with_suffix(".json")
        # Before the change, so that it is known if this stops halfway.
        record.write_text(json.dumps(
            {"design": name, "low": [x, y, z], "size": size,
             "made": time.time_ns()}), encoding="utf-8")
        backup = _SCHEMATICS / f"before-{placement}.schem"
        try:
            count = await placing.place(
                source, backup, (x, y, z), names, clear=clear_space,
                force=replace_blocks)
        except placing.PlacingError as error:
            if not backup.exists():
                record.unlink()
                source.unlink()
                raise ToolError(str(error)) from error
            raise ToolError(f"{error}. If a part of it stands there, "
                            f"unplace_design takes out {placement}") from error
    return "\n".join([
        f"Placed: {placement}, {count} blocks changed",
        f"Box: x {x} to {x + size[0] - 1}, y {y} to {y + size[1] - 1}, "
        f"z {z} to {z + size[2] - 1}"])


@server.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, openWorldHint=False))
async def unplace_design(placement: str = "") -> str:
    """Take a placed design out of the world and put back what stood there.

    placement is the name that place_design returned. Without one it changes
    nothing and lists what is placed. Anything built, changed or put into
    chests in its box since then goes too: ask the user first. It is saved
    in a file, which the reply names.
    """
    async with placing.LOCK:
        placed = _placements()
        if not placement:
            return "\n".join(
                f"{name}: {record['design']} at "
                f"{' '.join(map(str, record['low']))}, size "
                f"{' by '.join(map(str, record['size']))}"
                for name, record in placed.items()) or "Nothing is placed"
        if placement not in placed:
            raise ToolError(f"nothing called {placement!r} is placed; without "
                            "a name, unplace_design lists what is")
        record, names = placed[placement], list(placed)
        for later in names[names.index(placement) + 1:]:
            if _overlaps(record, placed[later]):
                raise ToolError(f"{later} was placed over it later: take that "
                                "out first")
        copy = _SCHEMATICS / f"{_stamped('removed-' + placement)}.schem"
        try:
            count = await placing.restore(
                _SCHEMATICS / f"before-{placement}.schem", copy, record["low"])
        except placing.PlacingError as error:
            raise ToolError(str(error)) from error
        path = _SCHEMATICS / f"placed-{placement}.json"
        path.rename(path.with_name(f"removed-{placement}.json"))
    return (f"Took out {placement}, {count} blocks changed. An operator can "
            f"bring back what was there with //schem load {copy.name} and "
            "//paste -o")


if __name__ == "__main__":
    server.run("streamable-http", host="0.0.0.0", port=8000)
