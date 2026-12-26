"""A stand-in for minecraft-mcp and WorldEdit on a tiny world, for tests."""

import itertools
import re

import nbtlib  # pylint: disable=import-error
from mcp.server.mcpserver import MCPServer  # pylint: disable=import-error


class FakeBot:
    """A world of {(x, y, z): name} and the bot's tools over it.

    broken names commands that do nothing; slow is how many pastes come
    before the schematic is loaded, and sunk how far the bot sinks.
    lost holds places where the bot sees something else than there is.
    """

    def __init__(self, folder, blocks):
        self.folder = folder
        self.blocks = blocks
        self.typed = []
        self.spot = (5, 70, 5)
        self.mode = "survival"
        self.broken = ()
        self.slow = 0
        self.sunk = 0
        self.lost = ()
        self.seen = []
        self.corners = {}
        self._clipboard = None
        self.server = MCPServer("minecraft")
        for name, function in (
                ("send-chat", self._chat), ("get-position", self._position),
                ("detect-gamemode", self._gamemode),
                ("get-block-info", self._look)):
            self.server.tool(name=name)(function)

    def _position(self) -> str:
        return "Current position: ({}, {}, {})".format(
            self.spot[0], self.spot[1] - self.sunk, self.spot[2])

    def _gamemode(self) -> str:
        return f'Bot gamemode: "{self.mode}"'

    def _look(self, x: int, y: int, z: int) -> str:
        self.seen.append((x, y, z))
        name = ("bedrock" if (x, y, z) in self.lost
                else self.blocks.get((x, y, z), "air"))
        return f"Found {name} (type: 1) at position ({x}, {y}, {z})"

    def _chat(self, message: str) -> str:
        """Do what the server and WorldEdit do for a command."""
        self.typed.append(message)
        command, _, rest = message.partition(" ")
        if message.startswith(self.broken):
            return "Sent"
        if "tp @s" in message:
            self.spot = tuple(map(int, message.split()[-3:]))
        elif command == "/gamemode":
            self.mode = rest
        elif command in ("//pos1", "//pos2"):
            self.corners[command] = tuple(map(int, rest.split(",")))
        elif command == "//copy":
            low, high = self.corners["//pos1"], self.corners["//pos2"]
            self._clipboard = (low, {spot: self.blocks.get(spot, "air")
                                     for spot in itertools.product(*(
                                         range(start, end + 1) for start, end
                                         in zip(low, high)))}, high)
        elif message.startswith("//schem save"):
            self._save(self.folder / f"{message.split()[-1]}.schem")
        elif message.startswith("//schem load"):
            self._load(self.folder / message.split()[-1])
        elif command == "//paste":
            self._paste(rest)
        return "Sent"

    def _paste(self, options):
        assert "o" in options
        if self.slow:
            self.slow -= 1
        elif self._clipboard:
            self.blocks.update({
                spot: name for spot, name in self._clipboard[1].items()
                if name != "air" or "a" not in options})

    def _save(self, path):
        """Write the clipboard as WorldEdit does: version 3, in a compound."""
        low, blocks, high = self._clipboard
        width, height, length = (
            end - start + 1 for start, end in zip(low, high))
        names = sorted(set(blocks.values()))
        nbtlib.File({"Schematic": nbtlib.Compound({
            "Version": nbtlib.Int(3), "Width": nbtlib.Short(width),
            "Height": nbtlib.Short(height), "Length": nbtlib.Short(length),
            "Offset": nbtlib.IntArray(low),
            "Blocks": nbtlib.Compound({
                "Palette": nbtlib.Compound({
                    f"minecraft:{name}": nbtlib.Int(index)
                    for index, name in enumerate(names)}),
                "Data": nbtlib.ByteArray([
                    names.index(blocks[low[0] + x, low[1] + y, low[2] + z])
                    for y in range(height) for z in range(length)
                    for x in range(width)])})})}, gzipped=True).save(path)

    def _load(self, path):
        """Read a schematic of either version into the clipboard."""
        root = nbtlib.load(path)
        root = root.get("Schematic", root)
        blocks = root.get("Blocks", root)
        names = {int(index): re.match(r"minecraft:(\w+)", name)[1]
                 for name, index in blocks["Palette"].items()}
        low = tuple(map(int, root["Offset"]))
        width, length = int(root["Width"]), int(root["Length"])
        found = {}
        # The tests keep to fewer than 128 kinds, so each takes one byte.
        for index, number in enumerate(
                blocks.get("Data", blocks.get("BlockData"))):
            found[low[0] + index % width,
                  low[1] + index // (width * length),
                  low[2] + index // width % length] = names[int(number)]
        self._clipboard = (low, found, None)
