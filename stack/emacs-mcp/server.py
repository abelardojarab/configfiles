# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "fastmcp==4.2.11",
#   "pyyaml==6.0.3",
#   "uvicorn==0.58.0",
# ]
# ///
"""HTTP front for the MCP server inside the user's Emacs.

github.com/rhblind/emacs-mcp-server runs in the Emacs daemon (setup-emacs-mcp
in the emacs-config repository) and listens on a Unix socket, which an agent
in a container cannot reach. This serves it as http://$BIND:$PORT/mcp, as
systemd/emacs-mcp.service, on the Docker bridge address.

Every request opens the socket anew, so Emacs may restart in between.
Nothing here starts it.

eval-elisp can run anything as the user, on the host. So every request must
carry "Authorization: Bearer $EMACS_MCP_TOKEN"; the server reads that token
from the file EMACS_MCP_ENV_FILE names (stack/.env) and will not start
without it.
"""

import os
import pathlib
import socket
import sys

# The host's pylint lacks fastmcp; uv installs it for this script.
from fastmcp.client import transports  # pylint: disable=import-error
from fastmcp.server import middleware  # pylint: disable=import-error
from fastmcp.server.auth.providers import jwt  # pylint: disable=import-error
from fastmcp.server.providers import proxy  # pylint: disable=import-error
from mcp.shared import exceptions  # pylint: disable=import-error
from mcp_types import jsonrpc  # pylint: disable=import-error

sys.path.insert(0, str(
    pathlib.Path(__file__).resolve().parent.parent / "mcp-groups"))
import mcp_sync  # noqa: E402  pylint: disable=C0413,E0401

_SOCKET = pathlib.Path.home() / ".emacs.cache/mcp/emacs-mcp-server.sock"
# Emacs gives up on a call after 30 seconds itself, but not on Lisp that
# never waits for anything: that hangs it until the user types C-g.
_TIMEOUT = 45


class _Running(middleware.Middleware):
    """Says when Emacs is down, where the proxy would show no tools."""

    def __init__(self, path):
        self._path = path

    async def on_request(self, context, call_next):
        """Pass a request on; raise MCPError if Emacs does not listen.

        Only requests about tools need Emacs: a client may connect without.
        """
        if context.method in ("tools/list", "tools/call"):
            with socket.socket(socket.AF_UNIX) as probe:
                probe.setblocking(False)
                try:
                    probe.connect(str(self._path))
                except BlockingIOError:
                    pass  # Emacs is there, with a queue: _TIMEOUT applies.
                except OSError as err:
                    raise exceptions.MCPError(
                        jsonrpc.INTERNAL_ERROR,
                        "the user's Emacs is not running, or its MCP server "
                        "is off (M-x mcp-server-start-unix)") from err
        return await call_next(context)


def _server(token, path, timeout):
    """Return the server, which passes requests on to the socket at path.

    A request without an answer after timeout seconds fails. Raises
    ValueError when token is empty, so the server never runs open.
    """
    if not token:
        raise ValueError("EMACS_MCP_TOKEN is not set")

    def client():
        # keep_alive=False ends socat at once, not when Python cleans up.
        return proxy.ProxyClient(
            transports.StdioTransport(
                "socat", ["-", f"UNIX-CONNECT:{path}"], keep_alive=False),
            timeout=timeout, init_timeout=timeout)

    return proxy.FastMCPProxy(
        client_factory=client, name="emacs",
        instructions=(
            "The user's own running Emacs, with their open files, on their "
            "computer. eval-elisp runs Lisp in it, as the user, not in a "
            "sandbox; get-diagnostics lists errors and warnings; the org "
            "tools read and change their Org notes. While a call runs, the "
            "user cannot type: keep it short, never loop or wait, and never "
            "call what asks a question. The user may have unsaved work: "
            "change, save or close a buffer only when they asked for it. "
            "Read a buffer with (save-current-buffer (set-buffer \"NAME\") "
            "(buffer-substring-no-properties (point-min) (point-max))); "
            "(buffer-name (window-buffer (selected-window))) is the one they "
            "look at. Some functions are blocked, such as find-file and "
            "shell-command: do not work around that, use your own tools or "
            "tell the user. Edit files with your own tools."),
        # FastMCP means this for tests because the token is in plain text, as
        # it is in stack/.env anyway.
        auth=jwt.StaticTokenVerifier({token: {"client_id": "stack",
                                              "scopes": []}}),
        middleware=[_Running(path)])


if __name__ == "__main__":
    secrets = mcp_sync.env_secrets(os.environ["EMACS_MCP_ENV_FILE"])
    _server(secrets.get("EMACS_MCP_TOKEN"), _SOCKET, _TIMEOUT).run(
        "http", host=os.environ.get("BIND", "127.0.0.1"),
        port=int(os.environ.get("PORT", "18118")), show_banner=False)
