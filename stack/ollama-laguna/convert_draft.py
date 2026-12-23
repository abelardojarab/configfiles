"""Rewrites poolside's Laguna draft GGUF for upstream llama.cpp.

Usage: python3 convert_draft.py SOURCE.gguf OUTPUT.gguf
"""

import os
import shutil
import struct
import sys

_OLD_NAME = b"enc.aux_norm.weight"
_NEW_NAME = b"fc_norm.weight"
_CAUSAL_KEY = b"dflash.attention.causal"
_TYPE_BOOL = 7
_TYPE_STRING = 8
_TYPE_ARRAY = 9
_SCALAR_FORMATS = {
    0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?",
    10: "Q", 11: "q", 12: "d",
}


def _read(source, layout):
    layout = "<" + layout
    return struct.unpack(layout, source.read(struct.calcsize(layout)))


def _read_string(source):
    return source.read(_read(source, "Q")[0])


def _read_value(source, kind):
    """Returns a metadata value, or None for an array, which it skips."""
    if kind == _TYPE_STRING:
        return _read_string(source)
    if kind == _TYPE_ARRAY:
        item_kind, count = _read(source, "IQ")
        for _ in range(count):
            _read_value(source, item_kind)
        return None
    return _read(source, _SCALAR_FORMATS[kind])[0]


def _pack_string(text):
    return struct.pack("<Q", len(text)) + text


def convert(source, output):
    """Copies a GGUF with the aux norm renamed and causal attention set.

    Raises ValueError when the source is not a GGUF, already sets causal
    attention, or does not have exactly one tensor to rename.
    """
    if source.read(4) != b"GGUF":
        raise ValueError("not a GGUF file")
    version, tensor_count, key_count = _read(source, "IQQ")
    keys_start = source.tell()
    alignment = 32
    for _ in range(key_count):
        key = _read_string(source)
        value = _read_value(source, _read(source, "I")[0])
        if key == _CAUSAL_KEY:
            raise ValueError("the file already sets causal attention")
        if key == b"general.alignment":
            alignment = value
    keys_size = source.tell() - keys_start
    source.seek(keys_start)
    header = bytearray(b"GGUF" + struct.pack(
        "<IQQ", version, tensor_count, key_count + 1))
    header += source.read(keys_size) + _pack_string(_CAUSAL_KEY)
    header += struct.pack("<I?", _TYPE_BOOL, True)

    renamed = 0
    for _ in range(tensor_count):
        name = _read_string(source)
        if name == _OLD_NAME:
            name = _NEW_NAME
            renamed += 1
        dimensions = _read(source, "I")[0]
        # Each dimension, then the type (4 bytes) and data offset (8).
        header += _pack_string(name) + struct.pack("<I", dimensions)
        header += source.read(8 * dimensions + 12)
    if renamed != 1:
        raise ValueError(f"expected one {_OLD_NAME.decode()}, got {renamed}")
    source.seek(-source.tell() % alignment, 1)
    output.write(header + bytes(-len(header) % alignment))
    shutil.copyfileobj(source, output, 1 << 24)


if __name__ == "__main__":
    with open(sys.argv[1], "rb") as source_file:
        with open(sys.argv[2], "xb") as output_file:
            try:
                convert(source_file, output_file)
            except BaseException:
                os.unlink(sys.argv[2])
                raise
