"""Tests for launch.py and the jupyter-mcp service in docker-compose.yml.

Run in the image, from stack/:
docker run --rm -v "$PWD:/stack:ro" -w /stack/jupyter-mcp
  -e PYTHONDONTWRITEBYTECODE=1 stack-jupyter-mcp
  /opt/tools/jupyter-mcp-server/bin/python -m unittest
"""
import re
import unittest
from pathlib import Path
from unittest import mock

import launch

_HERE = Path(__file__).resolve().parent


def _service(name):
    """The lines of one service's block in docker-compose.yml."""
    text = (_HERE.parent / "docker-compose.yml").read_text()
    block = re.search(rf"\n  {name}:\n(.*?)(?=\n  \S)", text, re.S).group(1)
    return [line.strip() for line in block.splitlines()
            if line.strip() and not line.strip().startswith("#")]


class LaunchTest(unittest.TestCase):
    def test_host_check_uses_only_the_given_names(self):
        launch.allow_hosts(["jupyter-mcp:*"])
        security = launch.mcp.settings.transport_security
        self.assertTrue(security.enable_dns_rebinding_protection)
        self.assertEqual(security.allowed_hosts, ["jupyter-mcp:*"])
        self.assertEqual(security.allowed_origins, [])

    def test_listens_on_the_given_address_not_all(self):
        run = mock.Mock()
        with mock.patch.object(launch.uvicorn, "run", run):
            launch.bind_to("172.17.0.1")
            launch.uvicorn.run("app", host="0.0.0.0", port=18106)
        run.assert_called_once_with("app", host="172.17.0.1", port=18106)

    def test_main_applies_the_environment_then_serves(self):
        run = mock.Mock()
        env = {"ALLOWED_HOSTS": "a:1,,b:*", "BIND": "172.17.0.1"}
        with mock.patch.dict("os.environ", env), \
                mock.patch.object(launch.uvicorn, "run", run), \
                mock.patch.object(launch, "serve", return_value=0) as serve:
            self.assertEqual(launch.main(), 0)
            launch.uvicorn.run("app", host="0.0.0.0")
        serve.assert_called_once_with()
        self.assertEqual(
            launch.mcp.settings.transport_security.allowed_hosts,
            ["a:1", "b:*"])
        run.assert_called_once_with("app", host="172.17.0.1")


class ComposeTest(unittest.TestCase):
    def test_bridge_only_and_token_required(self):
        lines = _service("jupyter-mcp")
        self.assertIn("network_mode: host", lines)
        self.assertIn("- BIND=172.17.0.1", lines)
        self.assertNotIn("ports:", lines)
        self.assertIn("- MCP_TOKEN=${OPS_JUPYTER_MCP_TOKEN:?}", lines)


if __name__ == "__main__":
    unittest.main()
