"""Start jupyter-mcp-server on BIND:PORT for the Host names it is called by.

1.3.0 listens on 0.0.0.0 with no option to change it, which with host
networking would mean every interface; it is started on BIND instead.
Its MCP app also keeps the SDK's default Host check, which accepts only
loopback names, so ALLOWED_HOSTS (comma-separated host:port,
* for any port) replaces that list. The bearer token (MCP_TOKEN) is
still required on every request to /mcp. This launcher also adds
export_notebook (export.py) to the server's tools.
"""
import os
import sys

import uvicorn
from jupyter_mcp_server.cli.cli import serve
from jupyter_mcp_server.server import mcp
from mcp.server.transport_security import TransportSecuritySettings

from export import export_notebook


def allow_hosts(hosts):
    """Make mcp accept exactly these Host headers and no browser Origin."""
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=[],
    )


def bind_to(address):
    """Make uvicorn.run listen on address, whatever host it is asked for."""
    run = uvicorn.run

    def run_on_address(app, **kwargs):
        kwargs["host"] = address
        return run(app, **kwargs)

    uvicorn.run = run_on_address


def main():
    """Configure the server from the environment, then run its CLI."""
    allow_hosts([host for host in os.environ["ALLOWED_HOSTS"].split(",")
                 if host])
    bind_to(os.environ["BIND"])
    mcp.tool()(export_notebook)
    return serve()


if __name__ == "__main__":
    sys.exit(main())
