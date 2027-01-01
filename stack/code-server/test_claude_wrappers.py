"""Tests for claude-orchestrator, claude-qwen and claude-mistral5.

Runs each script with stub claude, timeout and claude-agents-json
commands that record how they were called and the environment they got.
Run from stack/code-server: python3 -m unittest test_claude_wrappers
"""
import os
import pathlib
import subprocess
import tempfile
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
_STUB = """#!/bin/sh
{ echo "$0 $*"
  echo "tokens=$CLAUDE_CODE_MAX_CONTEXT_TOKENS"
  echo "proxy=$ANTHROPIC_BASE_URL auth=$ANTHROPIC_AUTH_TOKEN"; } >> "$LOG"
[ "${0##*/}" = claude-agents-json ] && echo '{"ops": {}}'
exit "${STUB_EXIT:-0}"
"""
_SCRIPTS = ("claude-orchestrator-qwen", "claude-qwen", "claude-mistral5")


class WrapperTest(unittest.TestCase):

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.bin = pathlib.Path(scratch.name)
        self.log = self.bin / "log"
        for stub in ("claude", "timeout", "claude-agents-json"):
            (self.bin / stub).write_text(_STUB)
            (self.bin / stub).chmod(0o755)

    def run_as(self, name, *args, **env):
        """Runs the script as name; returns (exit code, the stubs' log).

        A claude-orchestrator* name runs claude-orchestrator through a
        symlink of that name. env None values unset the variable.
        """
        script = ("claude-orchestrator"
                  if name.startswith("claude-orchestrator") else name)
        link = self.bin / name
        if not link.exists():
            link.symlink_to(_HERE / script)
        environ = dict(os.environ, PATH=f"{self.bin}:/usr/bin:/bin",
                       LOG=str(self.log), LITELLM_MASTER_KEY="k",
                       HOME=str(self.bin))
        environ.pop("CLAUDE_ORCHESTRATOR_TIMEOUT", None)
        for key, value in env.items():
            if value is None:
                environ.pop(key, None)
            else:
                environ[key] = value
        code = subprocess.run([str(link), *args], env=environ, check=False,
                              stderr=subprocess.DEVNULL).returncode
        log = ""
        if self.log.exists():
            log = self.log.read_text()
            self.log.unlink()
        return code, log

    def command(self, name, *args):
        """Returns the whole claude command line name should run, args last."""
        agents = """--agents {"ops": {}}"""
        config = f"--mcp-config {self.bin}/.claude/local-mcp-servers"
        if name.startswith("claude-orchestrator-"):
            line = (f"claude --agent {name[len('claude-'):]} "
                    f"{config}-orchestrator.json --strict-mcp-config "
                    f"{agents} --settings "
                    f"{self.bin}/.claude/orchestrator-permissions.json "
                    "--permission-mode dontAsk")
        elif name == "claude-qwen":
            line = (f"claude --model qwen4-35b-a3b --bare {config}.json "
                    f"--strict-mcp-config {agents} --permission-mode manual")
        else:
            line = (f"claude --model mistral-5-nano {config}.json "
                    f"--strict-mcp-config {agents} --tools default "
                    "--permission-mode manual")
        return " ".join((f"{self.bin}/{line}", *args))

    def claude_runs(self, log):
        return [line for line in log.splitlines()
                if line.startswith(str(self.bin / "claude "))]

    def test_each_orchestrator_name_picks_its_agent_and_window(self):
        for planner, tokens in (("astra", 272000), ("deepseek", 262144),
                                ("glimmer", 262144),
                                ("mistral5", 262144), ("qwen", 131072),
                                ("sonnet", 200000)):
            with self.subTest(planner=planner):
                code, log = self.run_as(f"claude-orchestrator-{planner}")
                self.assertEqual(code, 0)
                self.assertEqual(
                    self.claude_runs(log),
                    [self.command(f"claude-orchestrator-{planner}")])
                self.assertIn(f"tokens={tokens}", log)
                self.assertIn(
                    "claude-agents-json repos-ci ops mail minecraft "
                    "nextcloud browser 3d-print live-data documents\n",
                    log)

    def test_qwen_and_mistral5_pick_their_model(self):
        for name in ("claude-qwen", "claude-mistral5"):
            with self.subTest(name=name):
                code, log = self.run_as(name, "hi")
                self.assertEqual(code, 0)
                self.assertEqual(self.claude_runs(log),
                                 [self.command(name, "hi")])
                self.assertIn("claude-agents-json repos-ci ops mail\n", log)
                self.assertIn("tokens=262144", log)

    def test_every_wrapper_uses_the_proxy_with_the_master_key(self):
        for name in _SCRIPTS:
            with self.subTest(name=name):
                _, log = self.run_as(name)
                self.assertIn(
                    "proxy=http://litellm-claude-proxy:4000 auth=k", log)

    def test_a_missing_key_stops_before_any_command(self):
        for name in _SCRIPTS:
            for key in (None, ""):
                with self.subTest(name=name, key=key):
                    code, log = self.run_as(name, LITELLM_MASTER_KEY=key)
                    self.assertNotEqual(code, 0)
                    self.assertEqual(log, "")

    def test_another_orchestrator_name_exits_2_without_running_claude(self):
        for name in ("claude-orchestrator", "claude-orchestrator-copilot"):
            with self.subTest(name=name):
                code, log = self.run_as(name)
                self.assertEqual((code, log), (2, ""))

    def test_print_mode_runs_under_timeout(self):
        for flag, duration, env in (
                ("-p", "600", {}), ("--print", "600", {}),
                ("-p", "10m", {"CLAUDE_ORCHESTRATOR_TIMEOUT": "10m"})):
            with self.subTest(flag=flag, env=env):
                code, log = self.run_as("claude-orchestrator-qwen", flag,
                                        "hi", **env)
                self.assertEqual(code, 0)
                runs = [line for line in log.splitlines()
                        if line.startswith(f"{self.bin}/timeout ")]
                whole = self.command("claude-orchestrator-qwen", flag, "hi")
                self.assertEqual(runs, [
                    f"{self.bin}/timeout -k 10s -- {duration} "
                    + whole[len(f"{self.bin}/"):]])
                # Only through timeout, never again after it.
                self.assertEqual(self.claude_runs(log), [])

    def test_interactive_or_p_after_dashes_runs_claude_directly(self):
        for args in ((), ("--", "-p")):
            with self.subTest(args=args):
                code, log = self.run_as("claude-orchestrator-qwen", *args)
                self.assertEqual(code, 0)
                self.assertNotIn("/timeout ", log)
                self.assertEqual(
                    self.claude_runs(log),
                    [self.command("claude-orchestrator-qwen", *args)])

    def test_a_failed_agents_json_stops_before_claude(self):
        for name in _SCRIPTS:
            with self.subTest(name=name):
                code, log = self.run_as(name, STUB_EXIT="3")
                self.assertEqual(code, 1)
                self.assertEqual(self.claude_runs(log), [])
                self.assertIn("claude-agents-json repos-ci ops mail", log)


if __name__ == "__main__":
    unittest.main()
