"""Tests for qidi.py against a simulated printer on a local UDP port.

Run from this directory: python3 -m unittest test_qidi
"""

# The tests check the module's private helpers directly.
# pylint: disable=protected-access

import contextlib
import io
import os
import select
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock

import qidi


class FakePrinter(threading.Thread):
    """Answers as the i-fast does, and checks each block's checksum.

    replies maps the start of a command to what it answers instead of the
    usual, in one datagram or a list of them. A command in lost gets no
    answer once. It asks for the block at resend_at again, resends times.
    """

    def __init__(self):
        super().__init__(daemon=True)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.commands = []
        self.data = {}
        self.replies = {}
        self.lost = []
        self.resend_at = None
        self.resends = 0
        self.asks_for = None

    def _block(self, packet):
        block, offset = packet[:-6], struct.unpack("<I", packet[-6:-2])[0]
        checksum = 0
        for byte in packet[:-2]:
            checksum ^= byte
        if checksum != packet[-2]:
            return "bad checksum"
        if offset == self.resend_at and self.resends:
            self.resends -= 1
            wanted = offset if self.asks_for is None else self.asks_for
            return f"resend {wanted}"
        self.data[offset] = block
        return self.replies.get("block", "ok")

    def _answer(self, packet):
        if packet[-1] == 0x83:
            return self._block(packet)
        command = packet.decode()
        self.commands.append(command)
        usual = {"M4001": "ok X:0.01 U:'GBK'",
                 "M4000": "ok B:21/0 E1:22/0 E2:23/0 Z:1.5 D:0/0/1 T:0",
                 "M20": "Begin file list\na part.gcode 1200\n"
                        "End_cap.gcode 7\nEnd file list\nok",
                 "M30": "File deleted:a.gcode ok"}
        code = command.split(" ")[0]
        if code in self.lost:
            self.lost.remove(code)
            return []
        return self.replies.get(code, usual.get(code, "ok"))

    def run(self):
        while True:
            packet, sender = self.sock.recvfrom(4096)
            if packet == b"quit":
                self.sock.close()
                return
            reply = self._answer(packet)
            for part in [reply] if isinstance(reply, str) else reply:
                self.sock.sendto(part.encode(), sender)


class QidiTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakePrinter()
        self.fake.start()
        port = mock.patch.object(qidi, "PORT", self.fake.port)
        port.start()
        self.addCleanup(port.stop)
        self.printer = qidi.Printer("127.0.0.1")
        self.addCleanup(self._close)

    def _close(self):
        self.printer._sock.sendto(b"quit", ("127.0.0.1", self.fake.port))
        self.fake.join(5)
        self.printer.close()

    def _file(self, content):
        file = tempfile.NamedTemporaryFile(suffix=" a.gcode")
        self.addCleanup(file.close)
        file.write(content)
        file.flush()
        return file.name

    def _run(self, *argv):
        """Run the command; return its error, output and what was sent."""
        output = io.StringIO()
        with contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(io.StringIO()):
            error = qidi.main(["--ip", "127.0.0.1", *argv])
        return error, output.getvalue(), self.fake.commands

    def test_connect_takes_the_printers_encoding(self):
        self.printer.connect()
        self.assertEqual(self.fake.commands, ["M4001"])
        self.assertEqual(self.printer._encoding, "gbk")

    def test_status_of_a_print_and_of_an_idle_printer(self):
        idle = self.printer.status()
        self.assertEqual((idle["printing"], idle["idle"], idle["progress"]),
                         (False, True, "-"))
        self.fake.replies["M4000"] = "ok B:60/60 D:300/1200/0 T:90"
        busy = self.printer.status()
        self.assertEqual((busy["printing"], busy["idle"], busy["progress"]),
                         (True, False, "25%"))
        self.fake.replies["M4000"] = "ok B:30/60 D:0/1200/0 T:0"
        self.assertTrue(self.printer.status()["printing"])
        self.fake.replies["M4000"] = "ok B:60/60 D:0/0/1 T:90"
        self.assertTrue(self.printer.status()["printing"])

    def test_a_status_it_cannot_read_is_an_error_not_idle(self):
        for reply in ("Error:busy", "ok", "ok D:1/2 T:0", "ok D:0/0/1 T:x"):
            self.fake.replies["M4000"] = reply
            with self.subTest(reply), self.assertRaises(qidi.QidiError):
                self.printer.status()

    def test_a_late_reply_is_not_taken_for_the_next_one(self):
        self.fake.replies["M25"] = ["ok", "late"]
        self.printer.control("pause")
        select.select([self.printer._sock], [], [], 5)
        self.assertEqual(self.printer.request("M24"), "ok")

    def test_upload_sends_every_byte_and_repeats_a_lost_block(self):
        self.fake.resend_at, self.fake.resends = qidi.BLOCK, 1
        content = bytes(range(256)) * 12
        percents = []
        self.printer.upload(self._file(content), "part.gcode",
                            percents.append)
        self.assertEqual(b"".join(self.fake.data[key]
                                  for key in sorted(self.fake.data)), content)
        self.assertEqual(self.fake.commands,
                         ["M28 part.gcode", "M29 part.gcode"])
        self.assertEqual(percents, [41, 83, 100])

    def test_upload_gives_up_instead_of_repeating_forever(self):
        path = self._file(b"G28\n")
        with mock.patch.object(qidi, "_MAX_RESENDS", 3):
            self.fake.resend_at, self.fake.resends = 0, 3
            self.printer.upload(path, "b.gcode")
            self.assertEqual(self.fake.commands[-1], "M29 b.gcode")
            self.fake.resends = 4
            with self.assertRaisesRegex(qidi.QidiError, "resend 0"):
                self.printer.upload(path, "a.gcode")
        self.assertNotIn("M29 a.gcode", self.fake.commands)

    def test_upload_fails_on_a_bad_reply_and_never_closes_the_file(self):
        path = self._file(b"G28\n")
        self.fake.resend_at, self.fake.resends = 0, 1
        self.fake.asks_for = 4
        with self.assertRaisesRegex(qidi.QidiError, "resend 4"):
            self.printer.upload(path, "a.gcode")
        self.fake.replies["block"] = "what"
        with self.assertRaisesRegex(qidi.QidiError, "at byte 0: what"):
            self.printer.upload(path, "a.gcode")
        with self.assertRaisesRegex(qidi.QidiError, "is empty"):
            self.printer.upload(self._file(b""), "a.gcode")
        self.assertNotIn("M29 a.gcode", self.fake.commands)

    def test_files_joins_datagrams_and_keeps_any_name(self):
        expected = [("a part.gcode", 1200), ("End_cap.gcode", 7)]
        self.assertEqual(self.printer.files(), expected)
        self.fake.replies["M20"] = ["Begin file list\n", "a part.gcode 1200\n",
                                    "End_cap.gcode 7\n", "End file list\nok"]
        self.assertEqual(self.printer.files(), expected)
        self.fake.replies["M20"] = ["Begin file list\na part.gcode 12",
                                    "00\nEnd_cap.gcode 7\n",
                                    "End file list\nok"]
        self.assertEqual(self.printer.files(), expected)

    def test_half_a_file_list_is_an_error(self):
        self.fake.replies["M20"] = "Begin file list\n"
        with self.assertRaisesRegex(qidi.QidiError, "half"):
            self.printer.files()

    def test_delete_must_be_confirmed(self):
        self.printer.delete("a.gcode")
        self.fake.replies["M30"] = "ok"
        with self.assertRaisesRegex(qidi.QidiError, "did not delete"):
            self.printer.delete("a.gcode")

    def test_a_refusal_is_an_error(self):
        self.fake.replies["M33"] = "Error:not printing ok"
        with self.assertRaisesRegex(qidi.QidiError, "not printing"):
            self.printer.control("stop")

    def test_a_name_cannot_carry_a_second_command(self):
        for name in ('a" I1', "a\nM104 S300", "a\rb", ""):
            for method in (self.printer.start, self.printer.delete,
                           lambda bad: self.printer.upload(__file__, bad)):
                with self.subTest(name), self.assertRaises(qidi.QidiError):
                    method(name)
        self.assertEqual(self.fake.commands, [])

    def test_a_file_may_be_called_error(self):
        self.fake.replies["M20"] = "Error_1.gcode 5\nEnd file list\nok"
        self.assertEqual(self.printer.files(), [("Error_1.gcode", 5)])

    def test_a_lost_command_is_sent_again(self):
        self.fake.lost = ["M24", "M24"]
        self.assertEqual(self.printer.request("M24", timeout=0.2), "ok")
        self.assertEqual(self.fake.commands, ["M24"] * 3)

    def test_a_printer_that_names_no_encoding_keeps_utf_8(self):
        self.fake.replies["M4001"] = "ok"
        self.printer.connect()
        self.assertEqual(self.printer._encoding, "utf-8")

    def test_a_silent_printer_is_an_error(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as silent:
            silent.bind(("127.0.0.1", 0))
            with mock.patch.object(qidi, "PORT", silent.getsockname()[1]):
                with self.assertRaisesRegex(qidi.QidiError, "no reply"):
                    self.printer.request("M4001", timeout=0.05)

    def test_commands_reach_the_printer(self):
        for argv, sent in ((["pause"], "M25"), (["resume"], "M24"),
                           (["stop"], "M33"), (["delete", "a"], "M30 a"),
                           (["start", "a.gcode"], 'M6030 ":a.gcode" I1')):
            with self.subTest(argv):
                error, _, commands = self._run(*argv)
                self.assertIsNone(error)
                self.assertEqual(commands[-2:], ["M4001", sent])
        self.assertIn("bed        21/0", self._run("status")[1])
        self.assertIn("1,200  a part.gcode", self._run("files")[1])

    def test_print_uploads_then_starts_but_not_on_a_busy_printer(self):
        path = self._file(b"G28\n")
        self._run("upload", path, "--name", "my part")
        self.assertEqual(self.fake.commands[-1], "M29 my_part.gcode")
        self._run("print", path, "--name", "b.gcode")
        self.assertEqual(self.fake.commands[-1], 'M6030 ":b.gcode" I1')
        self.fake.replies["M4000"] = "ok D:1/2/0 T:5"
        error, _, commands = self._run("print", path, "--name", "c.gcode")
        self.assertIn("busy", error)
        self.assertEqual(commands[-1], "M4000")
        self.assertIsNone(self._run("upload", path)[0])

    def test_a_missing_file_is_an_error_message(self):
        self.assertIn("No such file", self._run("upload", "/none.gcode")[0])

    def test_a_name_gets_the_printers_suffix_once(self):
        for name, expected in (("a", "a.gcode"), ("a.GCODE", "a.GCODE"),
                               ("a.gcode.tz", "a.gcode.tz")):
            self.assertEqual(qidi._remote_name("/x/file", name), expected)
        self.assertEqual(qidi._remote_name("/x/my part", None),
                         "my_part.gcode")

    def test_the_address_may_come_from_the_environment(self):
        for environ, address in (({"QIDI_IP": "10.0.0.5"}, "10.0.0.5"),
                                 ({}, "")):
            with mock.patch.dict(os.environ, environ, clear=True):
                self.assertEqual(qidi._arguments(["status"]).ip, address)

    def test_without_an_address_the_only_printer_found_is_used(self):
        with mock.patch.object(qidi, "discover") as discover:
            discover.return_value = {"10.0.0.5": "ok MAC:1"}
            self.assertEqual(qidi._resolve(""), "10.0.0.5")
            for found, message in (({}, "no QIDI printer"),
                                   ({"a": "1", "b": "2"}, "several")):
                discover.return_value = found
                with self.assertRaisesRegex(qidi.QidiError, message):
                    qidi._resolve("")

    def test_discover_keeps_only_printers(self):
        self.fake.replies["M99999"] = "ok MAC:1 NAME:i-fast"
        with mock.patch.object(qidi, "_broadcasts",
                               return_value=["127.0.0.1"]):
            start = time.monotonic()
            self.fake.lost = ["M99999"]
            self.assertEqual(list(qidi.discover(5)), ["127.0.0.1"])
            self.assertLess(time.monotonic() - start, 3)
            self.fake.replies["M99999"] = "hello"
            self.assertEqual(qidi.discover(0.1), {})

    def test_the_discover_command_lists_printers(self):
        self.fake.replies["M99999"] = "ok MAC:1 NAME:i-fast"
        with mock.patch.object(qidi, "_broadcasts",
                               return_value=["127.0.0.1"]):
            self.assertIn("127.0.0.1 ok MAC:1", self._run("discover")[1])

    def test_discover_ends_on_time(self):
        def chatter():
            for _ in range(30):
                time.sleep(0.02)
                yield "hello"
        for addresses, reply, seconds in (
                ([], [], 2), (["127.0.0.1"], [], 0.01),
                (["127.0.0.1"], chatter(), 0.1)):
            self.fake.replies["M99999"] = reply
            start = time.monotonic()
            with mock.patch.object(qidi, "_broadcasts",
                                   return_value=addresses):
                self.assertEqual(qidi.discover(seconds), {})
            self.assertLess(time.monotonic() - start, 0.4)


if __name__ == "__main__":
    unittest.main()
