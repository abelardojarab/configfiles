"""Docker healthcheck for ops-mcp: exit 0 only when every server is up.

mcp-proxy skips a server that fails at startup and keeps serving the
rest, so the process being alive says nothing; /status does.
"""
import json
import os
import pathlib
import sys
import urllib.request

_HERE = pathlib.Path(__file__).parent


def failures(status, expected):
    """The expected servers that /status does not report as running."""
    states = status.get("server_instances", {})
    return sorted(name for name in expected
                  if states.get(name) != "configured")


def main():
    expected = json.loads((_HERE / "servers.json").read_text())["mcpServers"]
    url = f"http://{os.environ['BIND']}:{os.environ['PORT']}/status"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            status = json.load(response)
    except OSError as error:
        print("gateway not answering:", error)
        return 1
    bad = failures(status, expected)
    if bad:
        print("not running:", ", ".join(bad))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
