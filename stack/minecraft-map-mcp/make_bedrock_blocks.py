"""Makes bedrock_blocks.json: the Java block for each state of Bedrock's.

Geyser's jar says which Bedrock block each Java state looks like, in the
order of the game's own list of states. That list comes from the server jar
of the same version of the game (mappings/README.md in Geyser's jar names
it), in an empty folder:
  java -DbundlerMainClass=net.minecraft.data.Main -jar server.jar --reports
That writes generated/reports/blocks.json.

Then, inside the image, with both files in /in:
  python make_bedrock_blocks.py /in/Geyser.jar /in/blocks.json \
      > bedrock_blocks.json
"""

import gzip
import io
import json
import sys
import zipfile

import nbtlib  # pylint: disable=import-error

# What follows from the blocks around, what Bedrock keeps elsewhere, and what
# not every version of the game has.
_LEFT_OUT = ("waterlogged", "distance", "shape", "playlist_mode")
_BEDROCK_LEFT_OUT = ("update_bit", "minecraft:corner")


def _java(name, state):
    """Return a Java state as text, without what is left out."""
    joins = name.endswith(("_fence", "_wall", "_pane", "_bars"))
    kept = [f"{key}={value}" for key, value in sorted(state.items())
            if key not in _LEFT_OUT and not joins
            or key == "shape" and "rail" in name]
    return name + (f"[{','.join(kept)}]" if kept else "")


def _bedrock(state):
    return {key.removeprefix("minecraft:"): value
            for key, value in sorted(state.items())
            if key not in _BEDROCK_LEFT_OUT and "connection" not in key}


def table(mappings, report):
    """Return {Bedrock name: [[Bedrock state, Java block], ...]}.

    Where several Java states look the same, the one most like the block's
    default wins. Another could be an open door that has power: the game
    shuts it when a block beside it changes.
    """
    java = {}
    for name, block in report.items():
        default = next(state.get("properties", {}).items()
                       for state in block["states"] if state.get("default"))
        for state in block["states"]:
            properties = state.get("properties", {})
            java[state["id"]] = (name.removeprefix("minecraft:"), properties,
                                 len(properties.items() - default))
    if len(java) != len(mappings):
        raise SystemExit(f"{len(mappings)} mappings but {len(java)} states: "
                         "the files are of different versions")
    found = {}
    for number in sorted(java, key=lambda number: (java[number][2], number)):
        name, properties, _ = java[number]
        mapping = mappings[number]
        bedrock = mapping.get("bedrock_identifier", name)
        if bedrock == "unknown":  # Bedrock has no such block.
            continue
        states = _bedrock(mapping.get("state", {}))
        found.setdefault(bedrock, {}).setdefault(
            json.dumps(states), _java(name, properties))
    return {name: [[json.loads(states), block]
                   for states, block in choices.items()]
            for name, choices in sorted(found.items())}


def main():
    """Print the table, one block a line."""
    with zipfile.ZipFile(sys.argv[1]) as jar:
        mappings = nbtlib.File.parse(io.BytesIO(
            gzip.decompress(jar.read("mappings/blocks.nbt"))))
    with open(sys.argv[2], encoding="utf-8") as file:
        rows = table(mappings["bedrock_mappings"].unpack(json=True),
                     json.load(file))
    print("{" + ",\n".join(
        f"{json.dumps(name)}:{json.dumps(choices, separators=(',', ':'))}"
        for name, choices in rows.items()) + "}")


if __name__ == "__main__":
    main()
