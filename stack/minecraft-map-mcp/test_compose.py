"""Guards minecraft-map-mcp's ports and folders, as it asks for no login.

It does not check which networks the container can reach.

Run on the host, from stack/minecraft-map-mcp:
  python3 -m unittest test_compose
"""

import unittest
from pathlib import Path

import yaml

_STACK = Path(__file__).resolve().parents[1]


class ComposeTest(unittest.TestCase):
    def setUp(self):
        text = (_STACK / "docker-compose.yml").read_text(encoding="utf-8")
        self.service = yaml.safe_load(text)["services"]["minecraft-map-mcp"]

    def test_is_on_loopback_only(self):
        self.assertTrue(self.service["ports"])
        for port in self.service["ports"]:
            self.assertRegex(port, r"^127\.0\.0\.1:")

    def test_gets_the_token_for_the_bot_and_no_other_secret(self):
        self.assertEqual([line for line in self.service["environment"]
                          if "$" in line],
                         ["MINECRAFT_MCP_TOKEN=${MINECRAFT_MCP_TOKEN:-}"])

    def test_sees_only_its_own_folders_the_blocks_and_the_bots_folder(self):
        self.assertEqual(self.service["volumes"], [
            "~/workspace/agent-files:"
            "/home/abelardojara/workspace/agent-files",
            "~/workspace/3d-print/models:"
            "/home/abelardojara/workspace/3d-print/models",
            "~/containers/minecraft-java/world/dimensions/minecraft/"
            "overworld/region:/region:ro",
            "~/containers/ai-bots:/ai-bots:ro",
            "~/containers/minecraft-java/bluemap:/bluemap:ro",
            "~/containers/minecraft-java/config/worldedit/schematics:"
            "/schematics"])


if __name__ == "__main__":
    unittest.main()
