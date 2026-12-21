"""Tests for claude-agents-json: the --agents entry built from an agent file.

Run from stack/code-server: python3 -m unittest test_claude_agents_json
"""
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_PATH = str(pathlib.Path(__file__).resolve().parent / "claude-agents-json")
_LOADER = importlib.machinery.SourceFileLoader("claude_agents_json", _PATH)
_SPEC = importlib.util.spec_from_loader(_LOADER.name, _LOADER)
agents_json = importlib.util.module_from_spec(_SPEC)
_LOADER.exec_module(agents_json)


class AgentTest(unittest.TestCase):

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.agents = pathlib.Path(home.name) / ".claude" / "agents"
        self.agents.mkdir(parents=True)
        patcher = mock.patch.dict(os.environ, HOME=home.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, front):
        (self.agents / "ops.md").write_text(
            f"---\n{front}---\n\nWatch the servers.\n")

    def test_string_tools_are_split_and_empty_names_dropped(self):
        self.write("description: d\ntools: Read, mcp__x__*,\n")
        self.assertEqual(agents_json.agent("ops"), {
            "description": "d", "prompt": "Watch the servers.",
            "tools": ["Read", "mcp__x__*"]})

    def test_list_tools_model_and_servers_pass_through(self):
        self.write("description: d\ntools: [Read, '', null]\n"
                   "model: inherit\n"
                   "mcpServers:\n- x: {type: http, url: 'http://x/mcp'}\n")
        self.assertEqual(agents_json.agent("ops"), {
            "description": "d", "prompt": "Watch the servers.",
            "tools": ["Read"], "model": "inherit",
            "mcpServers": [{"x": {"type": "http", "url": "http://x/mcp"}}]})

    def test_no_tools_leave_tools_out(self):
        for front in ("description: d\n", "description: d\ntools:\n",
                      "description: d\ntools: [null, '']\n"):
            with self.subTest(front=front):
                self.write(front)
                self.assertEqual(agents_json.agent("ops"), {
                    "description": "d", "prompt": "Watch the servers."})

    def test_the_command_prints_each_named_agent_as_json(self):
        self.write("description: d\ntools: Read\n")
        (self.agents / "mail.md").write_text(
            "---\ndescription: m\n---\nRead mail.\n")
        result = subprocess.run([sys.executable, _PATH, "ops", "mail"],
                                stdout=subprocess.PIPE, check=True,
                                env=dict(os.environ))
        self.assertEqual(json.loads(result.stdout), {
            "ops": {"description": "d", "prompt": "Watch the servers.",
                    "tools": ["Read"]},
            "mail": {"description": "m", "prompt": "Read mail."}})

    def test_empty_model_and_servers_are_left_out(self):
        for front in ("model:\nmcpServers:\n", "model: ''\nmcpServers: []\n"):
            with self.subTest(front=front):
                self.write(f"description: d\n{front}")
                self.assertEqual(agents_json.agent("ops"), {
                    "description": "d", "prompt": "Watch the servers."})

    def test_only_whole_dash_lines_delimit_the_frontmatter(self):
        (self.agents / "ops.md").write_text(
            "---\ndescription: d\n# ---\ntools: Read\n---\nWatch.\n---\n")
        self.assertEqual(agents_json.agent("ops"), {
            "description": "d", "prompt": "Watch.\n---",
            "tools": ["Read"]})

    def test_a_file_without_frontmatter_raises(self):
        for text, message in (("Watch.\n---\n---\n", "no frontmatter"),
                              ("--- x\ndescription: d\n---\n",
                               "no frontmatter"),
                              ("", "no frontmatter"),
                              ("---\ndescription: d\n", "no closing")):
            (self.agents / "ops.md").write_text(text)
            with self.subTest(text=text):
                with self.assertRaisesRegex(ValueError, message):
                    agents_json.agent("ops")


if __name__ == "__main__":
    unittest.main()
