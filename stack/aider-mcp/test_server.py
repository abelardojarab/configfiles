"""Tests for aider-mcp: input checks, the aider command line and results.

Run from stack/aider-mcp:
  uv run --no-project --python 3.12 --with mcp==2.3.0 \
      python -m unittest test_server
"""

# The tests check the module's private helpers and limits directly.
# pylint: disable=protected-access

import contextlib
import fcntl
import importlib
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)

# The tests expect the default model, whatever the caller's shell sets.
os.environ.pop("AIDER_MCP_MODEL", None)
import server  # noqa: E402  pylint: disable=wrong-import-position

# What aider 0.86.2 prints when the model answers 429 (cut to two
# tries): an error, a retry, and after the last try no retry line.
_RATE_LIMITED = (
    "litellm.RateLimitError: RateLimitError: OpenAIException - quota\n"
    "Retrying in 0.2 seconds...\n"
    "litellm.RateLimitError: RateLimitError: OpenAIException - quota\n")


class AiderCodeTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = pathlib.Path(scratch.name).resolve()
        (self.root / "app.py").write_text("x = 1\n")
        which = mock.patch.object(server.shutil, "which",
                                  return_value="/bin/aider-gemini")
        which.start()
        self.addCleanup(which.stop)
        lock = mock.patch.object(server, "_LOCK_FILE", self.root / "lock")
        lock.start()
        self.addCleanup(lock.stop)

    def run_aider(self, returncode=0, output="Applied edit to app.py\n",
                  edit=None):
        """Patch subprocess.run; edit(root) runs as aider would."""
        def fake_run(argv, **kwargs):
            if edit:
                edit(self.root)
            return subprocess.CompletedProcess(argv, returncode,
                                               stdout=output)
        patcher = mock.patch.object(server.subprocess, "run",
                                    side_effect=fake_run)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def code(self, files=("app.py",)):
        return server.aider_code("fix", str(self.root), list(files))

    def test_bad_input_is_rejected_before_aider_runs(self):
        run = self.run_aider()
        cases = (
            ("", str(self.root), ["app.py"]),
            ("   ", str(self.root), ["app.py"]),
            ("t" * (server._MAX_TASK + 1), str(self.root), ["app.py"]),
            ("fix", str(self.root / "missing"), ["app.py"]),
            ("fix", str(self.root), []),
            ("fix", str(self.root), ["../outside.py"]),
            ("fix", str(self.root), ["."]),
        )
        for task, workdir, files in cases:
            with (self.subTest(workdir=workdir, files=files, task=task[:5]),
                  self.assertRaises(ToolError)):
                server.aider_code(task, workdir, files)
        with self.assertRaisesRegex(ToolError, "outside"):
            server.aider_code("fix", str(self.root), ["app.py"],
                              read_only_files=["/etc/passwd"])
        run.assert_not_called()

    def test_runs_aider_without_git_and_returns_reply_and_diff(self):
        # aider rewrites app.py and creates new.py; both show in the diff.
        def edit(root):
            (root / "app.py").write_text("x = 2\n")
            (root / "new.py").write_text("y = 3\n")
        run = self.run_aider(edit=edit)
        result = server.aider_code("/run make", str(self.root),
                                   ["app.py", "new.py"],
                                   read_only_files=["app.py"])
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "/bin/aider-gemini")
        self.assertIn("--no-git", argv)
        # Never a leading / or !, which aider would run as a command.
        self.assertEqual(argv[argv.index("--message") + 1],
                         "Task: /run make")
        self.assertEqual(argv[argv.index("--file") + 1],
                         str(self.root / "app.py"))
        self.assertEqual(argv[argv.index("--read") + 1],
                         str(self.root / "app.py"))
        history = argv[argv.index("--chat-history-file") + 1]
        self.assertFalse(history.startswith(str(self.root)))
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["cwd"], self.root)
        self.assertEqual(kwargs["env"]["COLUMNS"], "10000")
        self.assertEqual(kwargs["stderr"], subprocess.STDOUT)
        self.assertEqual(kwargs["errors"], "replace")
        self.assertFalse(kwargs.get("shell"))
        self.assertIn("Applied edit to app.py", result)
        self.assertIn("-x = 1\n+x = 2\n", result)
        self.assertIn("+++ b/new.py\n@@ -0,0 +1 @@\n+y = 3\n", result)

    def test_unchanged_files_say_so(self):
        self.run_aider(output="No changes needed.\n")
        self.assertIn("(no changes to the listed files)", self.code())

    def test_nonzero_exit_raises_with_the_diff_and_no_hint(self):
        self.run_aider(returncode=2, output="bad edit format\n",
                       edit=lambda root: (root / "app.py").write_text("z\n"))
        with self.assertRaises(ToolError) as caught:
            self.code()
        message = str(caught.exception)
        self.assertIn("(exit 2).", message)
        self.assertIn("+z\n", message)
        self.assertNotIn("cooling", message)

    def test_giving_up_on_a_rate_limit_raises_with_the_hint(self):
        # aider exits 0 after its last retry fails.
        self.run_aider(output=_RATE_LIMITED)
        with self.assertRaisesRegex(ToolError,
                                    "RateLimitError(.|\n)*cooling"):
            self.code()

    def test_the_rate_limit_hint_is_the_model_own(self):
        self.run_aider(output=_RATE_LIMITED)
        with mock.patch.object(server, "_RATE_LIMITED_HINT",
                               server._MODELS["opus"][2]):
            with self.assertRaisesRegex(ToolError, "Opus quota(.|\n)*another "
                                        "coder"):
                self.code()

    def test_giving_up_on_another_error_raises_without_the_hint(self):
        self.run_aider(output="litellm.AuthenticationError: bad key\n")
        with self.assertRaises(ToolError) as caught:
            self.code()
        self.assertIn("AuthenticationError", str(caught.exception))
        self.assertNotIn("cooling", str(caught.exception))

    def test_a_retry_that_succeeds_returns_normally(self):
        self.run_aider(output=_RATE_LIMITED + "Retrying in 0.5 seconds...\n"
                       "Applied edit to app.py\n")
        self.assertIn("Applied edit to app.py", self.code())

    def test_timeout_raises_with_the_partial_diff(self):
        def timeout(argv, **kwargs):
            (self.root / "app.py").write_text("x = 5\n")
            raise subprocess.TimeoutExpired("aider", 1, output=b"working")
        with (mock.patch.object(server.subprocess, "run",
                                side_effect=timeout),
              self.assertRaisesRegex(
                  ToolError, "took over 900s.\nworking(.|\n)*\\+x = 5")):
            self.code()

    def test_missing_aider_raises(self):
        with (mock.patch.object(server.shutil, "which", return_value=None),
              self.assertRaisesRegex(ToolError, "not on PATH")):
            self.code()

    def test_edits_to_files_not_listed_raise(self):
        self.run_aider(output="Applied edit to other.py\n"
                       "Applied edit to app.py\n"
                       "Applied edit to other.py\n")
        with self.assertRaisesRegex(ToolError, "not in files: other.py\\.\n"):
            self.code()

    def test_listed_edits_resolve_like_aider_for_one_and_many_files(self):
        # One file: aider's root is its directory. Several: their common
        # path, which here is not the first file's directory.
        (self.root / "sub").mkdir()
        self.run_aider(output="Applied edit to b.py\n")
        self.code(["sub/b.py"])
        self.run_aider(output="Applied edit to app.py\n"
                       "Applied edit to sub/b.py\n")
        self.code(["sub/b.py", "app.py"])
        # The same file twice is one file, as aider counts it.
        self.run_aider(output="Applied edit to app.py\n")
        self.code(["app.py", "./app.py"])

    def test_snapshot_and_diff_are_taken_under_the_lock(self):
        # Another run edits app.py before this one gets the lock, and
        # again as soon as it is released.
        @contextlib.contextmanager
        def other_run_finishes():
            (self.root / "app.py").write_text("x = 9\n")
            yield
            (self.root / "app.py").write_text("x = 7\n")
        self.run_aider(output="No changes needed.\n")
        with mock.patch.object(server, "_lock", other_run_finishes):
            self.assertIn("(no changes to the listed files)", self.code())

    def test_second_run_waits_for_the_lock_then_gives_up(self):
        run = self.run_aider()
        with (open(server._LOCK_FILE, "a") as held,
              mock.patch.object(server, "_LOCK_WAIT", 0)):
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ToolError, "still running"):
                self.code()
        run.assert_not_called()
        self.code()
        run.assert_called_once()

    def test_missing_final_newline_is_marked_in_the_diff(self):
        (self.root / "app.py").write_text("x = 1")
        self.run_aider(edit=lambda root: (root / "app.py").write_text("x = 2"))
        marker = "\\ No newline at end of file\n"
        self.assertIn(f"-x = 1\n{marker}+x = 2\n{marker}", self.code())

    def test_long_output_keeps_its_end_and_long_diff_its_start(self):
        big = "".join(f"line {number}\n" for number in range(10_000))
        self.run_aider(output="a" * server._MAX_OUTPUT + "Applied edit "
                       "to app.py",
                       edit=lambda root: (root / "app.py").write_text(big))
        result = self.code()
        self.assertIn("(start cut)", result)
        self.assertIn("Applied edit to app.py\n\n--- diff ---\n", result)
        self.assertIn("+line 0\n", result)
        self.assertTrue(result.endswith("... (cut; see the files)\n"))


class ModelTest(unittest.TestCase):
    """AIDER_MCP_MODEL picks the wrapper and the server's name."""

    def load(self, model):
        env = {"AIDER_MCP_MODEL": model} if model else {}
        with mock.patch.dict(os.environ, env, clear=False):
            if not model:
                os.environ.pop("AIDER_MCP_MODEL", None)
            importlib.reload(server)
        return server

    # Back to the default the rest of the run imported.
    def tearDown(self):
        self.load(None)

    def test_each_model_sets_the_wrapper_server_name_and_instructions(self):
        for model, command, text in ((None, "aider-gemini", "Gemini 4 Neon"),
                                     ("gemini", "aider-gemini", "Gemini"),
                                     ("opus", "aider-opus", "Opus 5.5"),
                                     ("copilot", "aider-copilot",
                                      "Sonnet 5.5 (high effort) through "
                                      "GitHub Copilot")):
            with self.subTest(model=model):
                loaded = self.load(model)
                self.assertEqual((loaded._COMMAND, loaded.mcp.name),
                                 (command, command))
                self.assertIn(text, loaded.mcp.instructions)

    def test_antigravity_models_share_a_lock_and_copilot_has_its_own(self):
        # Gemini and Opus run on one Antigravity account; Copilot does not.
        locks = {model: self.load(model)._LOCK_FILE
                 for model in ("gemini", "opus", "copilot")}
        self.assertEqual(locks["gemini"], locks["opus"])
        self.assertNotEqual(locks["copilot"], locks["gemini"])
        self.assertEqual(locks["copilot"].parent, locks["gemini"].parent)

    def test_an_unknown_model_stops_the_server_naming_the_known_ones(self):
        with self.assertRaisesRegex(SystemExit,
                                    "known: copilot, gemini, opus"):
            self.load("sonnet")


if __name__ == "__main__":
    unittest.main()
