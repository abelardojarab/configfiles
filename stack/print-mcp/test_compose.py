"""Guards the settings that keep strangers and other G-code from the printer.

Run on the host, from stack/print-mcp: python3 -m unittest test_compose
"""

import unittest
from pathlib import Path

import yaml

_STACK = Path(__file__).resolve().parents[1]


class ComposeTest(unittest.TestCase):
    """What server.py relies on in docker-compose.yml."""

    def setUp(self):
        text = (_STACK / "docker-compose.yml").read_text(encoding="utf-8")
        self.services = yaml.safe_load(text)["services"]

    def test_only_print_mcp_has_the_gcode(self):
        users = [name for name, service in self.services.items()
                 if "print-gcode" in str(service.get("volumes"))]
        self.assertEqual(users, ["print-mcp"])

    def test_the_servers_without_a_login_are_on_loopback(self):
        for name in ("print-mcp", "openscad-mcp"):
            for port in self.services[name]["ports"]:
                self.assertRegex(port, r"^127\.0\.0\.1:")

    def test_openscad_sees_only_the_shared_folder(self):
        self.assertEqual(self.services["openscad-mcp"]["volumes"], [
            "~/workspace/3d-print:/home/abelardojara/workspace/3d-print"])


if __name__ == "__main__":
    unittest.main()
