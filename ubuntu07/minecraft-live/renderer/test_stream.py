"""Tests of which shot the streamer plays next, and which it deletes.

Run in this folder: python3 -m unittest test_stream
"""
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import stream


def shots(count):
    return [f"{number:03}.mp4" for number in range(count)]


def first(names):
    return names[0]


class StreamTest(unittest.TestCase):
    def test_new_shots_play_in_order(self):
        self.assertEqual(stream.choose(shots(5), "001.mp4"), "002.mp4")

    def test_far_behind_skips_the_oldest(self):
        self.assertEqual(stream.choose(shots(50), "001.mp4"), "020.mp4")

    def test_nothing_new_repeats_another_shot(self):
        names = shots(3)
        self.assertEqual(stream.choose(names, "002.mp4", "002.mp4", first),
                         "000.mp4")
        # the newest again, but not the one that has just been repeated
        self.assertEqual(stream.choose(names, "002.mp4", "000.mp4", first),
                         "001.mp4")
        self.assertEqual(stream.choose(names, "002.mp4", "000.mp4",
                                       lambda some: some[-1]), "002.mp4")

    def test_the_only_shot_repeats(self):
        self.assertEqual(stream.choose(shots(1), "000.mp4", "000.mp4"),
                         "000.mp4")

    def test_no_shots_yet(self):
        self.assertIsNone(stream.choose([], ""))

    def test_a_restart_goes_on_with_the_newest(self):
        self.assertEqual(stream.begin(shots(50)), "045.mp4")
        self.assertEqual(stream.begin(shots(4)), "")

    def test_old_shots_go_once_shown(self):
        names = shots(stream.KEEP + 3)
        self.assertEqual(stream.old(names, "001.mp4"),
                         ["000.mp4", "001.mp4"])
        self.assertEqual(stream.old(names, "050.mp4"), names[:3])

    def test_unfinished_shots_are_left_out(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ("2.mp4", "1.mp4", ".part-3.mp4", "4.txt"):
                pathlib.Path(folder, name).touch()
            with mock.patch.object(stream, "SHOTS", pathlib.Path(folder)):
                self.assertEqual(stream.videos(), ["1.mp4", "2.mp4"])

    def play(self, names, lengths, sent=None):
        """Runs main() on shots until sent or the pauses run out.

        Returns the calls of send, the pauses and the shots that are left.
        """
        send = mock.Mock(side_effect=sent)
        pause = mock.Mock(side_effect=[None] * 3 + [InterruptedError])
        with tempfile.TemporaryDirectory() as folder:
            for name in names:
                pathlib.Path(folder, name).touch()
            with mock.patch.object(stream, "SHOTS", pathlib.Path(folder)), \
                    mock.patch.object(stream, "seconds",
                                      side_effect=lengths), \
                    mock.patch.object(stream, "send", send), \
                    mock.patch("time.sleep", pause), \
                    mock.patch("subprocess.Popen"), \
                    mock.patch("builtins.print"):
                try:
                    stream.main()
                except InterruptedError:
                    pass
            left = sorted(os.listdir(folder))
        played = [(call[0][0].name, call[0][1])
                  for call in send.call_args_list]
        return played, pause.call_count, left

    def test_shots_that_cannot_be_read_are_deleted(self):
        played, _, left = self.play(
            ["1.mp4", "2.mp4", "3.mp4"],
            [subprocess.CalledProcessError(1, "ffprobe"), ValueError, 5.0],
            [InterruptedError])
        self.assertEqual(played, [("3.mp4", 0)])
        self.assertEqual(left, ["3.mp4"])

    def test_each_shot_starts_after_the_last_and_none_repeats_at_once(self):
        played, _, _ = self.play(["1.mp4", "2.mp4"], [5.0] * 5,
                                 [None] * 4 + [InterruptedError])
        self.assertEqual([name for name, _ in played],
                         ["1.mp4", "2.mp4"] * 2 + ["1.mp4"])
        for index, (_, offset) in enumerate(played):
            self.assertAlmostEqual(offset, index * (5 + stream.GAP))

    def test_without_shots_it_waits(self):
        played, pauses, _ = self.play([], [])
        self.assertEqual((played, pauses), ([], 4))

    def test_it_ends_before_the_clock_of_the_stream_wraps(self):
        played, _, _ = self.play(["1.mp4"], [stream.LONGEST / 2] * 3)
        self.assertEqual(len(played), 2)

    def test_old_shots_are_deleted_while_it_plays(self):
        names = shots(stream.KEEP + 2)
        _, _, left = self.play(names, [5.0] * 2, [None, InterruptedError])
        self.assertEqual(left, names[2:])


if __name__ == "__main__":
    unittest.main()
