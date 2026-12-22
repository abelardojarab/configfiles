#!/usr/bin/python3
"""Send G-code to a QIDI printer (i-fast, X-series) over WiFi.

It is a command, ~/.local/bin/qidi-send, and a module. It speaks the
printer's UDP protocol on port 3000, as QIDI's own slicer and the QidiPrint
Cura plugin (github.com/alkaes/QidiPrint) do:
  M99999 broadcast  discovery       M4000  status
  M4001  machine config; the printer answers nothing else before it
  M20    list files                 M30 <name>  delete a file
  M28 <name> / data blocks / M29 <name>    upload
  M6030 ":<name>" I1                       start printing
  M25 pause    M24 resume    M33 stop

Usage:
  qidi-send discover
  qidi-send status
  qidi-send upload FILE.gcode [--name NAME]
  qidi-send print  FILE.gcode [--name NAME]   upload, then start
  qidi-send start  NAME                       start a file on the printer
  qidi-send files                             list files on the printer
  qidi-send delete NAME                       delete a file on the printer
  qidi-send pause | resume | stop             control the running print

The printer address comes from --ip, else $QIDI_IP, else discovery.
"""
import argparse
import os
import re
import socket
import struct
import subprocess
import sys
import time

PORT = 3000
BLOCK = 1280
CONTROLS = {"pause": "M25", "resume": "M24", "stop": "M33"}
# Blocks one upload may send again before it gives up on the connection.
_MAX_RESENDS = 200
_MAX_DATAGRAM = 8192


class QidiError(Exception):
    """The printer cannot do what was asked; the message says why."""


def _broadcasts():
    """Return the broadcast address of each of this host's networks."""
    listing = subprocess.run(
        ["ip", "-4", "-o", "addr", "show", "scope", "global"],
        capture_output=True, text=True, check=False).stdout
    return sorted(set(re.findall(r"brd (\d+\.\d+\.\d+\.\d+)", listing)))


def discover(seconds=4):
    """Return {address: reply} for the printers that answer a broadcast."""
    found = {}
    addresses = _broadcasts()
    if not addresses:
        return found
    end = time.monotonic() + seconds
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        while not found and time.monotonic() < end:
            for address in addresses:
                try:
                    sock.sendto(b"M99999", (address, PORT))
                except OSError:
                    pass  # A network that is down; the others may answer.
            try:
                while (left := end - time.monotonic()) > 0:
                    sock.settimeout(min(0.5, left))
                    data, sender = sock.recvfrom(2048)
                    reply = data.decode("utf-8", "ignore").strip()
                    if "ok MAC:" in reply:
                        found[sender[0]] = reply
            except socket.timeout:
                pass
    return found


def _checked(name):
    """Return a file name, or raise QidiError if it could end a command."""
    if not name or re.search(r'[\r\n"]', name):
        raise QidiError(f"not a file name for the printer: {name!r}")
    return name


class Printer:
    """One printer.

    A method raises QidiError if the printer refuses or does not answer, and
    OSError if the network or a local file fails.
    """

    def __init__(self, address):
        self._address = address
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._encoding = "utf-8"

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self.close()

    def close(self):
        """Let go of the network socket."""
        self._sock.close()

    def _drain(self):
        """Drop late replies, so the next one belongs to the next request."""
        self._sock.setblocking(False)
        try:
            while True:
                self._sock.recvfrom(4096)
        except (BlockingIOError, ConnectionError):
            pass
        finally:
            self._sock.setblocking(True)

    def request(self, payload, timeout=2.0, retries=3):
        """Send a command or a data block and return the printer's reply.

        Sends again when there is no answer. Raises QidiError after retries
        times, and if the reply is an error.
        """
        if isinstance(payload, str):
            payload = payload.encode(self._encoding, "ignore")
        self._drain()
        for _ in range(retries):
            self._sock.sendto(payload, (self._address, PORT))
            self._sock.settimeout(timeout)
            try:
                data = self._sock.recvfrom(_MAX_DATAGRAM)[0]
            except socket.timeout:
                continue
            reply = data.decode(self._encoding, "ignore")
            # With the colon: a file may be called Error.
            if "Error:" in reply:
                raise QidiError(f"printer refused {payload[:40]!r}: "
                                f"{reply.strip()}")
            return reply
        raise QidiError(f"no reply from {self._address} to {payload[:40]!r}")

    def connect(self):
        """Register with the printer and take on its text encoding."""
        match = re.search(r"U:'([^']+)'", self.request("M4001"))
        if match:
            self._encoding = match.group(1).lower()

    def status(self):
        """Return what the printer is doing.

        "bed", "nozzle1", "nozzle2" and "z" are its own text, or None if it
        left them out; "progress" is "-" without a print. "printing" and
        "idle" are bools and "elapsed_s" a number. Raises QidiError if it
        cannot tell whether the printer is printing.
        """
        reply = self.request("M4000")
        fields = dict(field.split(":", 1) for field in reply.split()
                      if ":" in field)
        try:
            # Bytes printed, bytes in the file, 1 when idle.
            done, total, idle = (int(number)
                                 for number in fields["D"].split("/"))
            elapsed = int(fields["T"])
        except (KeyError, ValueError):
            raise QidiError(
                f"cannot read the status: {reply.strip()}") from None
        return {
            "bed": fields.get("B"), "nozzle1": fields.get("E1"),
            "nozzle2": fields.get("E2"), "z": fields.get("Z"),
            # Either sign counts: the time may still be 0 at the start.
            "printing": elapsed != 0 or idle != 1,
            "progress": f"{100 * done // total}%" if total else "-",
            "elapsed_s": elapsed, "idle": idle == 1,
        }

    def upload(self, path, name, progress=None):
        """Copy a file to the printer, calling progress(percent) if given.

        Raises QidiError for an empty file, a bad name, an answer that is
        neither "ok" nor a block to send again, a block outside the file,
        and more than _MAX_RESENDS blocks sent again.
        """
        size = os.path.getsize(path)
        if size == 0:
            raise QidiError(f"{path} is empty")
        self.request(f"M28 {_checked(name)}")
        resends = 0
        with open(path, "rb") as gcode:
            while True:
                offset = gcode.tell()
                data = gcode.read(BLOCK)
                if not data:
                    break
                reply = self.request(self._block(data, offset))
                match = re.search(r"resend (\d+)", reply)
                if match:
                    resends += 1
                    offset = int(match.group(1))
                    if resends > _MAX_RESENDS or offset >= size:
                        raise QidiError(
                            f"upload of {name} failed: {reply.strip()}")
                    gcode.seek(offset)
                elif "ok" not in reply:
                    raise QidiError(
                        f"upload of {name} failed at byte {offset}: "
                        f"{reply.strip()}")
                elif progress:
                    progress(100 * gcode.tell() // size)
        self.request(f"M29 {name}")

    @staticmethod
    def _block(data, offset):
        """Return data as the printer takes it: offset, checksum, end mark."""
        block = data + struct.pack("<I", offset)
        checksum = 0
        for byte in block:
            checksum ^= byte
        return block + bytes([checksum, 0x83])

    def files(self):
        """Return [(name, size)] for the files on the printer.

        Raises QidiError if the list does not arrive whole.
        """
        listing = self.request("M20")
        self._sock.settimeout(1.5)
        try:
            # The list comes in as many datagrams as it needs.
            while "End file list" not in listing:
                data = self._sock.recvfrom(_MAX_DATAGRAM)[0]
                listing += data.decode(self._encoding, "ignore")
        except socket.timeout:
            raise QidiError("the printer sent half its file list") from None
        matches = (re.match(r"(.+) (\d+)$", line.strip())
                   for line in listing.splitlines())
        return [(match.group(1), int(match.group(2)))
                for match in matches if match]

    def delete(self, name):
        """Delete a file on the printer."""
        reply = self.request(f"M30 {_checked(name)}")
        if "deleted" not in reply:
            raise QidiError(f"printer did not delete {name}: "
                            f"{reply.strip()}")

    def control(self, action):
        """Do one of CONTROLS to the running print; KeyError for another."""
        self.request(CONTROLS[action])

    def start(self, name):
        """Start printing a file that is on the printer."""
        self.request(f'M6030 ":{_checked(name)}" I1')


def _resolve(address):
    """Return the given address, or the one printer that discovery finds.

    Raises QidiError if it finds none or several.
    """
    if address:
        return address
    found = discover()
    if not found:
        raise QidiError("no QIDI printer answered; pass --ip or set QIDI_IP")
    if len(found) > 1:
        raise QidiError("several printers found, pick one with --ip:\n"
                        + "\n".join(f"  {key}  {reply}"
                                    for key, reply in found.items()))
    return next(iter(found))


def _remote_name(path, name):
    """Return the name a file gets on the printer: .gcode, no spaces."""
    name = name or os.path.basename(path)
    if not name.lower().endswith((".gcode", ".gcode.tz")):
        name += ".gcode"
    return name.replace(" ", "_")


def _send(printer, path, name, start):
    """Upload a file and, if asked, print it.

    Raises QidiError, before it uploads, if it cannot print it now.
    """
    if start and printer.status()["printing"]:
        raise QidiError("the printer is busy; not uploading")
    name = _remote_name(path, name)
    printer.upload(path, name, lambda percent: print(
        f"\r  uploading {name}: {percent:3d}%", end="", file=sys.stderr,
        flush=True))
    print(file=sys.stderr)
    print(f"uploaded {name}")
    if start:
        printer.start(name)
        print(f"printing {name}")


def _arguments(argv):
    """Return the parsed command line."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--ip", default=os.environ.get("QIDI_IP", ""),
                        help="printer address")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("discover", "status", "files", *CONTROLS):
        commands.add_parser(command)
    for command in ("upload", "print"):
        subparser = commands.add_parser(command)
        subparser.add_argument("file")
        subparser.add_argument("--name", help="file name on the printer")
    for command in ("start", "delete"):
        commands.add_parser(command).add_argument("name")
    return parser.parse_args(argv)


def main(argv):
    """Run one command; return an error message, or None."""
    args = _arguments(argv)
    try:
        if args.command == "discover":
            for address, reply in discover().items():
                print(address, reply)
            return None
        with Printer(_resolve(args.ip)) as printer:
            printer.connect()
            if args.command == "status":
                for key, value in printer.status().items():
                    print(f"{key:10} {value}")
            elif args.command == "files":
                for name, size in printer.files():
                    print(f"{size:>12,}  {name}")
            elif args.command in CONTROLS:
                printer.control(args.command)
            elif args.command in ("start", "delete"):
                getattr(printer, args.command)(args.name)
            else:
                _send(printer, args.file, args.name, args.command == "print")
    except (QidiError, OSError) as error:
        return f"qidi-send: {error}"
    return None


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
