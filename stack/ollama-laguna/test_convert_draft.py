"""Tests for convert_draft, on small GGUF files built in memory."""

import io
import os
import struct
import subprocess
import sys
import tempfile
import unittest

import convert_draft

_NAMES_KEY = (struct.pack("<Q", 5) + b"names" + struct.pack("<IIQ", 9, 8, 1)
              + struct.pack("<Q", 6) + b"laguna")


def _tensor(name, offset):
    return (struct.pack("<Q", len(name)) + name
            + struct.pack("<IQIQ", 1, 4, 1, offset))


_AUX = _tensor(b"enc.aux_norm.weight", 0)
_OTHER = _tensor(b"blk.0.attn_q.weight", 512)


def _gguf(tensors=(_AUX, _OTHER), alignment=None):
    """Returns a GGUF with an array key and, if given, an alignment key."""
    keys = [_NAMES_KEY]
    if alignment:
        keys.append(struct.pack("<Q", 17) + b"general.alignment"
                    + struct.pack("<II", 4, alignment))
    data = b"GGUF" + struct.pack("<IQQ", 3, len(tensors), len(keys))
    data += b"".join(keys) + b"".join(tensors)
    return data + bytes(-len(data) % (alignment or 32)) + b"tensor data"


def _convert(data):
    output = io.BytesIO()
    convert_draft.convert(io.BytesIO(data), output)
    return output.getvalue()


def _expected(keys, key_count, alignment):
    data = b"GGUF" + struct.pack("<IQQ", 3, 2, key_count) + keys
    data += struct.pack("<Q", 23) + b"dflash.attention.causal"
    data += struct.pack("<I?", 7, True)
    data += _tensor(b"fc_norm.weight", 0) + _OTHER
    return data + bytes(-len(data) % alignment) + b"tensor data"


class ConvertTest(unittest.TestCase):

    def test_changes_only_the_name_and_the_causal_key(self):
        self.assertEqual(_convert(_gguf()), _expected(_NAMES_KEY, 2, 32))

    def test_keeps_the_alignment_the_file_sets(self):
        keys = (_NAMES_KEY + struct.pack("<Q", 17) + b"general.alignment"
                + struct.pack("<II", 4, 512))
        self.assertEqual(
            _convert(_gguf(alignment=512)), _expected(keys, 3, 512))

    def test_rejects_any_other_number_of_aux_norms(self):
        for tensors in ((_OTHER,), (_AUX, _AUX)):
            with self.subTest(count=tensors.count(_AUX)):
                with self.assertRaisesRegex(ValueError, "expected one"):
                    _convert(_gguf(tensors))

    def test_rejects_a_file_already_converted(self):
        with self.assertRaisesRegex(ValueError, "already sets"):
            _convert(_convert(_gguf()))

    def test_rejects_a_file_that_is_not_gguf(self):
        with self.assertRaisesRegex(ValueError, "not a GGUF"):
            _convert(b"other data")

    def test_command_leaves_no_output_after_an_error(self):
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, "source.gguf")
            output = os.path.join(folder, "output.gguf")
            with open(source, "wb") as source_file:
                source_file.write(b"other data")
            result = subprocess.run(
                [sys.executable, convert_draft.__file__, source, output],
                capture_output=True, check=False)
            self.assertIn(b"not a GGUF", result.stderr)
            self.assertFalse(os.path.exists(output))


if __name__ == "__main__":
    unittest.main()
