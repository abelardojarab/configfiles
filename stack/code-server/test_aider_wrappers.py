"""Tests for the aider-* wrappers here and in stack/hermes.

Runs each script with a stub aider that records how it was called and
the endpoints it got.
Run from stack/code-server: python3 -m unittest test_aider_wrappers
"""
import itertools
import os
import pathlib
import subprocess
import tempfile
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
_STUB = """#!/bin/sh
{ echo "$0 $*"
  echo "openai=$OPENAI_API_BASE key=$OPENAI_API_KEY ollama=$OLLAMA_API_BASE"
} >> "$LOG"
"""
_ARCHITECT = ("aider --architect --yes-always --no-show-model-warnings "
              "--no-detect-urls")
_LITELLM = "http://litellm-claude-proxy:4000/v1"
_HERMES = _HERE.parent / "hermes"


class AiderWrapperTest(unittest.TestCase):

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.bin = pathlib.Path(scratch.name)
        self.log = self.bin / "log"
        (self.bin / "aider").write_text(_STUB)
        (self.bin / "aider").chmod(0o755)

    def run_as(self, name, *args, folder=_HERE, **env):
        """Runs folder's script as name; returns (exit code, the stub's log).

        An aider-orchestrator* name runs aider-orchestrator through a
        symlink of that name. env None values unset the variable.
        """
        script = ("aider-orchestrator"
                  if name.startswith("aider-orchestrator") else name)
        link = self.bin / name
        if link.is_symlink():  # perhaps another folder's script
            link.unlink()
        link.symlink_to(folder / script)
        environ = dict(os.environ, PATH=f"{self.bin}:/usr/bin:/bin",
                       LOG=str(self.log), LITELLM_MASTER_KEY="k")
        for key in ("OPENAI_API_BASE", "OPENAI_API_KEY", "OLLAMA_API_BASE"):
            environ.pop(key, None)
        for key, value in env.items():
            if value is None:
                environ.pop(key, None)
            else:
                environ[key] = value
        if self.log.exists():  # each run starts from an empty log
            self.log.unlink()
        code = subprocess.run([str(link), *args], env=environ, check=False,
                              stderr=subprocess.DEVNULL).returncode
        log = self.log.read_text() if self.log.exists() else ""
        return code, log

    def test_each_wrapper_runs_its_models_on_their_endpoints(self):
        editor = "--editor-model openai/qwen3.8-27b"
        cases = (
            ("aider-orchestrator-astra",
             f"{_ARCHITECT} --model openai/gpt-6.2-astra "
             "--editor-model openai/gemini-4-neon-xhigh hi",
             f"openai={_LITELLM} key=k ollama="),
            ("aider-orchestrator-glimmer",
             f"{_ARCHITECT} --model openai/muse-glimmer-1.5 {editor} hi",
             f"openai={_LITELLM} key=k ollama="),
            ("aider-orchestrator-mistral5",
             f"{_ARCHITECT} --model openai/mistral-5-nano {editor} hi",
             f"openai={_LITELLM} key=k ollama="),
            ("aider-orchestrator-qwen",
             f"{_ARCHITECT} --model openai/qwen4-35b-a3b {editor} hi",
             f"openai={_LITELLM} key=k ollama="),
            ("aider-deepseek",
             "aider --model openai/deepseek-v4-pro "
             "--no-show-model-warnings --no-detect-urls hi",
             f"openai={_LITELLM} key=k ollama="),
            ("aider-glimmer",
             "aider --model openai/muse-glimmer-1.5 "
             "--no-show-model-warnings --no-detect-urls hi",
             f"openai={_LITELLM} key=k ollama="),
            ("aider-mistral5",
             "aider --model openai/mistral-5-nano "
             "--no-show-model-warnings --no-detect-urls hi",
             f"openai={_LITELLM} key=k ollama="),
            ("aider-gemini",
             "aider --alias pro:openai/gemini-3.1-pro-preview "
             "--alias neon:openai/gemini-4-neon-xhigh "
             "--alias carbon:openai/gemini-4-carbon-high --model pro "
             "--no-show-model-warnings --no-detect-urls hi",
             f"openai={_LITELLM} key=k ollama="),
            ("aider-sonnet",
             "aider --model openai/sonnet-5.5 "
             "--no-show-model-warnings --no-detect-urls hi",
             f"openai={_LITELLM} key=k ollama="),
            ("aider-opus",
             "aider --model openai/opus-5.5 "
             "--no-show-model-warnings --no-detect-urls hi",
             f"openai={_LITELLM} key=k ollama="),
            ("aider-qwen",
             "aider --model openai/qwen4-35b-a3b "
             "--no-show-model-warnings --no-detect-urls hi",
             f"openai={_LITELLM} key=k ollama="),
        )
        for name, command, endpoints in cases:
            with self.subTest(name=name):
                code, log = self.run_as(name, "hi")
                self.assertEqual(code, 0)
                self.assertEqual(log, f"{self.bin}/{command}\n{endpoints}\n")

    def test_hermes_copies_differ_only_in_the_address(self):
        for name in ("aider-gemini", "aider-opus", "aider-sonnet"):
            with self.subTest(name=name):
                _, here = self.run_as(name, "hi")
                code, log = self.run_as(name, "hi", folder=_HERMES)
                self.assertEqual(code, 0)
                self.assertEqual(log, here.replace(
                    _LITELLM, "http://127.0.0.1:4001/v1"))
                self.assertNotEqual(log, here)

    def test_hermes_copies_need_the_master_key(self):
        names = ("aider-gemini", "aider-opus", "aider-sonnet")
        for name, key in itertools.product(names, (None, "")):
            with self.subTest(name=name, key=key):
                code, log = self.run_as(name, folder=_HERMES,
                                        LITELLM_MASTER_KEY=key)
                self.assertNotEqual(code, 0)
                self.assertEqual(log, "")

    def test_the_litellm_wrappers_need_the_master_key(self):
        names = ("aider-orchestrator-astra", "aider-orchestrator-glimmer",
                 "aider-orchestrator-mistral5", "aider-deepseek",
                 "aider-glimmer", "aider-mistral5", "aider-gemini",
                 "aider-opus", "aider-sonnet", "aider-qwen",
                 "aider-orchestrator-qwen")
        for name, key in itertools.product(names, (None, "")):
            with self.subTest(name=name, key=key):
                code, log = self.run_as(name, LITELLM_MASTER_KEY=key)
                self.assertNotEqual(code, 0)
                self.assertEqual(log, "")

    def test_another_orchestrator_name_exits_2_without_running_aider(self):
        code, log = self.run_as("aider-orchestrator")
        self.assertEqual((code, log), (2, ""))


if __name__ == "__main__":
    unittest.main()
