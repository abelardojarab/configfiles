"""Tests for aider-orchestrator, aider-glimmer, -laguna and -qwen.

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
_UBUNTU03 = "http://192.168.3.13:11434"
_THUNDERX2 = "http://100.93.48.70:11434"
_LITELLM = "http://litellm-claude-proxy:4000/v1"
_VLLM = "http://vllm:8000/v1"


class AiderWrapperTest(unittest.TestCase):

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.bin = pathlib.Path(scratch.name)
        self.log = self.bin / "log"
        (self.bin / "aider").write_text(_STUB)
        (self.bin / "aider").chmod(0o755)

    def run_as(self, name, *args, **env):
        """Runs the script as name; returns (exit code, the stub's log).

        An aider-orchestrator* name runs aider-orchestrator through a
        symlink of that name. env None values unset the variable.
        """
        script = ("aider-orchestrator"
                  if name.startswith("aider-orchestrator") else name)
        link = self.bin / name
        if not link.exists():
            link.symlink_to(_HERE / script)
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
             "--editor-model openai/gemini-3.8-flash-high hi",
             f"openai={_LITELLM} key=k ollama="),
            ("aider-orchestrator-glimmer",
             f"{_ARCHITECT} --model openai/muse-glimmer-1.5 {editor} hi",
             f"openai={_LITELLM} key=k ollama="),
            ("aider-orchestrator-laguna",
             f"{_ARCHITECT} {editor} "
             "--model ollama_chat/laguna-s-2.1:ud-q4_k_xl hi",
             f"openai={_VLLM} key=not-needed ollama={_UBUNTU03}"),
            ("aider-orchestrator-qwen",
             f"{_ARCHITECT} {editor} --model ollama_chat/qwen4:35b-a3b hi",
             f"openai={_VLLM} key=not-needed ollama={_THUNDERX2}"),
            ("aider-glimmer",
             "aider --model openai/muse-glimmer-1.5 "
             "--no-show-model-warnings --no-detect-urls hi",
             f"openai={_LITELLM} key=k ollama="),
            ("aider-laguna",
             "aider --model ollama_chat/laguna-s-2.1:ud-q4_k_xl "
             "--no-show-model-warnings --no-detect-urls hi",
             f"openai= key= ollama={_UBUNTU03}"),
            ("aider-qwen",
             "aider --model ollama_chat/qwen4:35b-a3b "
             "--no-show-model-warnings --no-detect-urls hi",
             f"openai= key= ollama={_THUNDERX2}"),
        )
        for name, command, endpoints in cases:
            with self.subTest(name=name):
                code, log = self.run_as(name, "hi")
                self.assertEqual(code, 0)
                self.assertEqual(log, f"{self.bin}/{command}\n{endpoints}\n")

    def test_the_litellm_wrappers_need_the_master_key(self):
        names = ("aider-orchestrator-astra", "aider-orchestrator-glimmer",
                 "aider-glimmer")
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
