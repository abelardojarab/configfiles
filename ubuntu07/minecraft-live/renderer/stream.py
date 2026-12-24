"""Plays the filmed shots one after the other as one RTMP stream.

New shots play in order. While there is none, a shot already shown plays
again, so the stream never ends.
"""
import os
import pathlib
import random
import shutil
import subprocess
import time

SHOTS = pathlib.Path(os.environ.get("SHOTS", "/shots"))
TARGET = os.environ.get("TARGET", "rtmp://127.0.0.1:1935/live")
KEEP = int(os.environ.get("KEEP", "60"))
# More unseen shots than this and the oldest are skipped.
UNSEEN = 30
# So many of the newest shots are new to a streamer that has just started:
# with more, it would stay that far behind.
FRESH = 4
# Seconds between two shots. Without them the last sound of one and the
# first pictures of the next overlap, as those are stored out of order.
GAP = 0.2
# MPEG-TS counts time in 33 bits, 26 hours: start again before that.
LONGEST = 20 * 3600


def choose(names, shown, last="", pick=random.choice):
    """Returns the shot to play next of names (sorted, the oldest first).

    That is the oldest one after shown, the newest that has played. When
    all have been shown it is any but last, the one that has just played,
    if there is a choice. None when there are no shots.
    """
    unseen = [name for name in names if name > shown][-UNSEEN:]
    if unseen:
        return unseen[0]
    others = [name for name in names if name != last]
    return pick(others or names) if names else None


def begin(names):
    """Returns the shot of names (sorted) to count as the newest shown.

    Empty when there are at most FRESH: all of them are new.
    """
    return names[-FRESH - 1] if len(names) > FRESH else ""


def old(names, shown):
    """Returns those of names (sorted) to delete: shown, and past KEEP."""
    return [name for name in names[:-KEEP] if name <= shown]


def seconds(path):
    """Returns how long the video at path is.

    Raises CalledProcessError or ValueError when it cannot be read.
    """
    return float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        check=True, capture_output=True, text=True).stdout)


def send(path, offset, sink):
    """Writes the video at path to sink, its times moved by offset.

    Raises RuntimeError when ffmpeg fails, BrokenPipeError when sink closes.
    """
    with subprocess.Popen(
            ["ffmpeg", "-v", "error", "-i", str(path), "-c", "copy",
             "-output_ts_offset", f"{offset:.3f}", "-muxdelay", "0",
             # each shot counts its packets from zero again
             "-mpegts_flags", "+initial_discontinuity",
             "-f", "mpegts", "pipe:1"], stdout=subprocess.PIPE) as reader:
        shutil.copyfileobj(reader.stdout, sink)
    if reader.returncode:
        raise RuntimeError(f"ffmpeg could not read {path}")


def videos():
    """Returns the names of the finished shots, the oldest first."""
    return sorted(path.name for path in SHOTS.glob("[0-9]*.mp4"))


def main():
    """Streams until the connection breaks, or for LONGEST seconds.

    Compose then starts it again. Raises what send raises.
    """
    shown = begin(videos())
    last = ""
    offset = 0.0
    # the server beside it may still be starting
    time.sleep(3)
    with subprocess.Popen(
            ["ffmpeg", "-v", "warning", "-re", "-f", "mpegts", "-i",
             "pipe:0", "-c", "copy", "-f", "flv", TARGET],
            stdin=subprocess.PIPE) as player:
        while offset < LONGEST:
            names = videos()
            name = choose(names, shown, last)
            if name is None:
                time.sleep(2)
                continue
            path = SHOTS / name
            try:
                length = seconds(path)
            except (subprocess.CalledProcessError, ValueError) as error:
                print(f"deleting {name}: {error}", flush=True)
                path.unlink(missing_ok=True)
                continue
            print(f"{'new' if name > shown else 'again'}: {name}", flush=True)
            send(path, offset, player.stdin)
            offset += length + GAP
            shown = max(shown, name)
            last = name
            for each in old(names, shown):
                (SHOTS / each).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
