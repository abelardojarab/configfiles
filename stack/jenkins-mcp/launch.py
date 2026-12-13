"""Start mcp-jenkins without its direct ways to run code on the controller.

run_groovy_script runs any code there, and a node's config.xml
(set_node_config) can name a command the controller runs to launch the
node. mcp-jenkins 3.6.0 accepts --tool-regex but ignores it, so they are
disabled here. It also puts job names into URLs as they are, so a crafted
name could reach the same pages: names are percent-encoded here, and a
URL that would still leave its job is refused.
This does not limit what a job does: a Pipeline script, or a job that
Jenkins schedules there, can still run on the controller.

Requests must name a Host in _HOSTS, so that a web page cannot reach the
published port by DNS rebinding; mcp-jenkins has no such check.
"""
import asyncio
import re
import sys
import urllib.parse

import mcp_jenkins
from mcp_jenkins import jenkins
from mcp_jenkins import server
from starlette.middleware import trustedhost

_BLOCKED = {"run_groovy_script", "set_node_config"}
_HOSTS = ["jenkins-mcp", "127.0.0.1"]  # on any port


async def block_tools(mcp, names):
    """Disable the named tools; raise ValueError if one is not offered.

    disable() ignores unknown names, so a tool that a new image renames
    would otherwise come back unnoticed.
    """
    offered = {tool.name for tool in await mcp.list_tools()}
    if names - offered:
        raise ValueError("no such tool: %s" % sorted(names - offered))
    mcp.disable(names=names, components={"tool"})


def check_endpoint(endpoint):
    """Raise ValueError if a URL path could leave the job it names.

    That takes a "." or ".." segment, or a ";" path parameter, however
    often it is percent-encoded.
    """
    decoded = urllib.parse.unquote(endpoint)
    while decoded != endpoint:
        endpoint, decoded = decoded, urllib.parse.unquote(decoded)
    if ";" in decoded or {".", ".."} & set(re.split(r"[/\\?#]", decoded)):
        raise ValueError("refused Jenkins path: %s" % decoded)


def main():
    """Apply the limits, then run mcp-jenkins with this command line."""
    asyncio.run(block_tools(server.mcp, _BLOCKED))
    job_path = jenkins.Jenkins._job_path
    endpoint_url = jenkins.Jenkins.endpoint_url

    def quoted_job_path(self, fullname):
        # "=" and "," stay: matrix configurations are named with them.
        return job_path(self, urllib.parse.quote(fullname, safe="/=,"))

    def checked_endpoint_url(self, endpoint):
        check_endpoint(endpoint)
        return endpoint_url(self, endpoint)

    jenkins.Jenkins._job_path = quoted_job_path
    jenkins.Jenkins.endpoint_url = checked_endpoint_url
    http_app = server.JenkinsMCP.http_app

    def checked_http_app(self, *args, **kwargs):
        app = http_app(self, *args, **kwargs)
        app.add_middleware(trustedhost.TrustedHostMiddleware,
                           allowed_hosts=_HOSTS)
        return app

    server.JenkinsMCP.http_app = checked_http_app
    return mcp_jenkins.main()


if __name__ == "__main__":
    sys.exit(main())
