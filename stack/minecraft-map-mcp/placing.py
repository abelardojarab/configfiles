"""Puts designs into the world and takes them out again.

BotBuilder, the player of minecraft-mcp, is an operator and types the
commands of WorldEdit, a mod on the server. Its tools do not show what
WorldEdit answers, so this looks at the files and blocks that come of it.

What stood in a place is saved to a schematic first, with what is in its
chests. Pasting that takes a design out again, also after a restart, which
//undo does not survive.
"""

import asyncio
import collections
import contextlib
import math
import os
import re
import zlib

import mcp  # pylint: disable=import-error
import nbtlib  # pylint: disable=import-error
import numpy
from mcp.client import streamable_http  # pylint: disable=import-error

_BOT = "http://minecraft-mcp:8080/mcp"
_TOKEN = os.environ.get("MINECRAFT_MCP_TOKEN", "")
_WAIT_S = 30  # For WorldEdit to save a file, or to paste.
_STEP_S = 0.5
_SAMPLES = 8  # Blocks to look at after a paste.
_LOAD_S = 3  # For a schematic to load, if no block can tell.
# What grows or falls by itself. All else may be somebody's.
_IN_NO_WAY = re.compile(
    r"((cave|void)_)?air|(short|tall)(_dry)?_grass|(large_)?fern|dead_bush"
    r"|snow|leaf_litter|vine")
# What a file that is not there, or not whole, raises when read.
_BROKEN = (OSError, EOFError, KeyError, ValueError, IndexError, zlib.error)
# For the caller to hold, from before it reads what is placed until it has
# written what changed: there is one bot, with one clipboard.
LOCK = asyncio.Lock()


class PlacingError(Exception):
    """Says why a design was not placed or taken out."""


def read(path):
    """Return the names of the blocks in a schematic, by [x, z, y]."""
    root = nbtlib.load(path)
    root = root.get("Schematic", root)
    # Version 3, which WorldEdit writes, keeps the two in "Blocks".
    blocks = root.get("Blocks", root)
    names = {int(index): name.partition("[")[0].removeprefix("minecraft:")
             for name, index in blocks["Palette"].items()}
    # An index takes a byte for each 7 bits, the lowest first.
    data = numpy.asarray(blocks["Data" if "Data" in blocks else "BlockData"]
                         ).view("u1").astype(int)
    starts = numpy.flatnonzero(numpy.append(True, data[:-1] < 128))
    places = numpy.arange(len(data)) - numpy.repeat(
        starts, numpy.diff(numpy.append(starts, len(data))))
    indexes = numpy.add.reduceat((data & 127) << 7 * places, starts)
    width, height, length = (int(root[side]) for side in (
        "Width", "Height", "Length"))
    table = numpy.array([names.get(index, "air")
                         for index in range(max(names) + 1)], object)
    return table[indexes].reshape(height, length, width).transpose(2, 1, 0)


@contextlib.asynccontextmanager
async def _connected():
    """Give a client of minecraft-mcp; PlacingError for all that fails."""
    try:
        async with streamable_http.create_mcp_http_client(
                headers={"Authorization": f"Bearer {_TOKEN}"}) as web, \
                mcp.Client(streamable_http.streamable_http_client(
                    _BOT, http_client=web) if isinstance(_BOT, str)
                           else _BOT) as bot:
            yield bot
    except Exception as error:  # pylint: disable=broad-except
        # The client wraps what is raised while it is open in groups.
        while isinstance(error, ExceptionGroup):
            error = error.exceptions[0]  # pylint: disable=no-member
        if isinstance(error, PlacingError):
            raise error from None
        raise PlacingError(f"minecraft-mcp failed: {error!r}") from error


class _Builder:
    """The bot, while it hangs over a place as a spectator."""

    def __init__(self, bot):
        self._bot = bot

    async def ask(self, tool, **arguments):
        """Return a tool's answer; PlacingError if it fails."""
        result = await self._bot.call_tool(tool, arguments)
        text = result.content[0].text
        if result.is_error:
            raise PlacingError(f"BotBuilder: {text}")
        return text

    async def say(self, *commands):
        """Type commands."""
        for command in commands:
            await self.ask("send-chat", message=command)

    async def where(self):
        """Return the bot's x, y and z; PlacingError if it is not there."""
        text = await self.ask("get-position")
        found = re.search(r"\((-?\d+), (-?\d+), (-?\d+)\)", text)
        if not found:
            raise PlacingError(f"BotBuilder is not in the game: {text}")
        return tuple(map(int, found.groups()))

    async def go(self, spot):
        """Move the bot; PlacingError if it does not arrive."""
        await self.say("/execute in minecraft:overworld run tp @s "
                       + " ".join(map(str, spot)))

        async def is_there():
            # Not the height: the bot sinks, though it is a spectator.
            here = await self.where()
            return math.dist(here[::2], spot[::2]) < 4
        await _until(is_there, "BotBuilder could not go there")

    async def shows(self, spot):
        """Return the name of the block the bot sees at x, y, z, or None."""
        text = await self.ask("get-block-info", **dict(zip("xyz", spot)))
        found = re.match(r"Found (\w+)", text)
        return found and found[1]


async def _until(check, failure):
    """Wait until check returns something true, and return that.

    Raises PlacingError with the text failure if it never does.
    """
    for _ in range(math.ceil(_WAIT_S / _STEP_S)):
        result = await check()
        if result:
            return result
        await asyncio.sleep(_STEP_S)
    raise PlacingError(failure)


@contextlib.asynccontextmanager
async def _over(low, high):
    """Give a _Builder over a box; the bot goes back afterwards.

    Raises PlacingError if the bot cannot go there or back.
    """
    async with _connected() as bot:
        builder = _Builder(bot)
        home = await builder.where()
        text = await builder.ask("detect-gamemode")
        mode = re.search(r'"(\w+)"', text)
        if not mode:
            raise PlacingError(f"BotBuilder's game mode is unknown: {text}")

        async def go_back():
            # First the place, as it would fall from up here.
            await builder.go(home)
            await builder.say(f"/gamemode {mode[1]}")

        await builder.say("/gamemode spectator")
        try:
            await builder.go(((low[0] + high[0]) // 2, high[1] + 2,
                              (low[2] + high[2]) // 2))
            yield builder
        except BaseException:
            with contextlib.suppress(Exception):  # The first says more.
                await go_back()
            raise
        await go_back()


async def _save(builder, low, high, path):
    """Have WorldEdit save a box to path; return the names of its blocks.

    Raises PlacingError, and leaves no file, if that is not what it saved.
    """
    await builder.say("//pos1 " + ",".join(map(str, low)),
                      "//pos2 " + ",".join(map(str, high)),
                      "//copy", f"//schem save {path.stem}")

    async def saved():
        try:
            return [read(path)]
        except _BROKEN:
            return None  # Not there yet, or half written.
    try:
        names, = await _until(saved, "WorldEdit saved no copy of the place, "
                              "so nothing was changed")
        size = [end - start + 1 for start, end in zip(low, high)]
        if names.shape != (size[0], size[2], size[1]):
            raise PlacingError("WorldEdit saved another place, so nothing "
                               "was changed")
    except PlacingError:
        path.unlink(missing_ok=True)
        raise
    return names


async def _paste(builder, name, low, changes, options=""):
    """Paste a schematic where it says, and check it in the world.

    changes is {x, z, y in the box: the name of the block to find there}.
    Raises PlacingError if most of those it looks at are not there.
    """
    # Until it is loaded, the clipboard holds what _save copied, and to paste
    # that changes nothing.
    await builder.say(f"//schem load {name}")
    middle = numpy.mean(list(changes) or [(0, 0, 0)], axis=0)
    nearest = sorted(changes, key=lambda spot: math.dist(spot, middle))
    # Some near the bot, spread over the nearest.
    samples = nearest[:512][::max(1, min(len(nearest), 512) // _SAMPLES)]
    if not changes:  # Blocks may still differ in what way they face.
        await asyncio.sleep(_LOAD_S)

    async def pasted():
        # The schematic loads meanwhile, so a first try may find nothing.
        await builder.say(f"//paste -o{options}")
        await asyncio.sleep(_STEP_S)
        right = [await builder.shows(
            (low[0] + east, low[1] + height, low[2] + south))
                 == changes[east, south, height]
                 for east, south, height in samples]
        return not right or 2 * sum(right) > len(right)
    await _until(pasted, "the blocks did not change: WorldEdit may not have "
                 "pasted them")


def _differences(before, after):
    """Return {(x, z, y): after's name} where the two are not the same."""
    return {tuple(spot): after[tuple(spot)]
            for spot in numpy.argwhere(before != after).tolist()}


async def place(source, backup, low, names, *, clear, force):
    """Paste a schematic into the world; return how many blocks changed.

    source is the schematic, which must hold its place, and backup where to
    save what stood there. low is the lowest corner x, y, z of the place and
    names the blocks to put there, by [x, z, y]. With clear, the rest of the
    box is emptied.

    Raises PlacingError, before anything is changed, if it would put a block
    in the place of others than those of _IN_NO_WAY, unless force. That goes
    for the same kind of block too: a chest may be full.
    """
    high = tuple(start + side - 1 for start, side in zip(
        low, (names.shape[0], names.shape[2], names.shape[1])))
    async with _over(low, high) as builder:
        before = await _save(builder, low, high, backup)
        after = names if clear else numpy.where(names == "air", before, names)
        changes = _differences(before, after)
        in_the_way = collections.Counter(
            name for name in before[(names != "air") | clear].tolist()
            if not _IN_NO_WAY.fullmatch(name))
        if in_the_way and not force:
            backup.unlink()
            raise PlacingError(
                f"{sum(in_the_way.values())} blocks are in the way: "
                + ", ".join(f"{number} {name}" for name, number
                            in in_the_way.most_common(8))
                + ". Nothing was changed. Show the user what they are, and "
                "only when the user agrees call again with "
                "replace_blocks=true")
        await _paste(builder, source.name, low, changes,
                     "" if clear else "a")
    return len(changes)


async def restore(backup, copy, low):
    """Paste back what stood in a place, saving what is there now to copy.

    Returns how many blocks changed. Raises PlacingError.
    """
    try:
        names = read(backup)
    except _BROKEN as error:
        raise PlacingError(f"cannot read {backup.name}, which holds what "
                           f"stood there: {error!r}") from error
    high = tuple(start + side - 1 for start, side in zip(
        low, (names.shape[0], names.shape[2], names.shape[1])))
    async with _over(low, high) as builder:
        changes = _differences(await _save(builder, low, high, copy), names)
        await _paste(builder, backup.name, low, changes)
    return len(changes)
