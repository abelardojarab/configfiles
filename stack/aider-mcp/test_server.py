"""Tests for aider-mcp: input checks, the aider command line and results.

Run from stack/aider-mcp:
  uv run --no-project --python 3.12 --with mcp==2.3.0 \
      python -m unittest test_server
"""

# The tests check the module's private helpers and limits directly.
# pylint: disable=protected-access

import asyncio
import contextlib
import fcntl
import importlib
import os
import pathlib
import signal
import tempfile
import textwrap
import time
import unittest
from unittest import mock

import anyio  # pylint: disable=import-error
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


class AiderCodeTest(unittest.IsolatedAsyncioTestCase):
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
        """Patch server._run; edit(root) runs as aider would."""
        async def fake_run(_argv, _root):
            if edit:
                edit(self.root)
            return returncode, output
        patcher = mock.patch.object(server, "_run",
                                    side_effect=fake_run)
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def code(self, files=("app.py",)):
        return await server.aider_code("fix", str(self.root), list(files))

    async def test_bad_input_is_rejected_before_aider_runs(self):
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
                await server.aider_code(task, workdir, files)
        with self.assertRaisesRegex(ToolError, "outside"):
            await server.aider_code("fix", str(self.root), ["app.py"],
                                    read_only_files=["/etc/passwd"])
        run.assert_not_called()

    async def test_runs_aider_without_git_and_returns_reply_and_diff(self):
        # aider rewrites app.py and creates new.py; both show in the diff.
        def edit(root):
            (root / "app.py").write_text("x = 2\n")
            (root / "new.py").write_text("y = 3\n")
        run = self.run_aider(edit=edit)
        result = await server.aider_code("/run make", str(self.root),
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
        self.assertEqual(run.call_args.args[1], self.root)
        self.assertIn("Applied edit to app.py", result)
        self.assertIn("-x = 1\n+x = 2\n", result)
        self.assertIn("+++ b/new.py\n@@ -0,0 +1 @@\n+y = 3\n", result)

    async def test_unchanged_files_say_so(self):
        self.run_aider(output="No changes needed.\n")
        self.assertIn("(no changes to the listed files)", await self.code())

    async def test_nonzero_exit_raises_with_the_diff_and_no_hint(self):
        self.run_aider(returncode=2, output="bad edit format\n",
                       edit=lambda root: (root / "app.py").write_text("z\n"))
        with self.assertRaises(ToolError) as caught:
            await self.code()
        message = str(caught.exception)
        self.assertIn("(exit 2).", message)
        self.assertIn("+z\n", message)
        self.assertNotIn("cooling", message)

    async def test_giving_up_on_a_rate_limit_raises_with_the_hint(self):
        # aider exits 0 after its last retry fails.
        self.run_aider(output=_RATE_LIMITED)
        with self.assertRaisesRegex(ToolError,
                                    "RateLimitError(.|\n)*cooling"):
            await self.code()

    async def test_the_rate_limit_hint_is_the_model_own(self):
        self.run_aider(output=_RATE_LIMITED)
        with mock.patch.object(server, "_RATE_LIMITED_HINT",
                               server._MODELS["opus"][2]):
            with self.assertRaisesRegex(ToolError, "Opus is rate-limited"
                                        "(.|\n)*another coder"):
                await self.code()

    async def test_giving_up_on_another_error_raises_without_the_hint(self):
        self.run_aider(output="litellm.AuthenticationError: bad key\n")
        with self.assertRaises(ToolError) as caught:
            await self.code()
        self.assertIn("AuthenticationError", str(caught.exception))
        self.assertNotIn("cooling", str(caught.exception))

    async def test_a_retry_that_succeeds_returns_normally(self):
        self.run_aider(output=_RATE_LIMITED + "Retrying in 0.5 seconds...\n"
                       "Applied edit to app.py\n")
        self.assertIn("Applied edit to app.py", await self.code())

    async def test_timeout_raises_with_the_partial_diff(self):
        self.run_aider(returncode=None, output="working",
                       edit=lambda root: (root / "app.py").write_text(
                           "x = 5\n"))
        with self.assertRaisesRegex(
                ToolError, "took over 900s.\nworking(.|\n)*\\+x = 5"):
            await self.code()

    async def test_missing_aider_raises(self):
        with (mock.patch.object(server.shutil, "which", return_value=None),
              self.assertRaisesRegex(ToolError, "not on PATH")):
            await self.code()

    async def test_edits_to_files_not_listed_raise(self):
        self.run_aider(output="Applied edit to other.py\n"
                       "Applied edit to app.py\n"
                       "Applied edit to other.py\n")
        with self.assertRaisesRegex(ToolError, "not in files: other.py\\.\n"):
            await self.code()

    async def test_listed_edits_resolve_like_aider_for_one_and_many_files(self):
        # One file: aider's root is its directory. Several: their common
        # path, which here is not the first file's directory.
        (self.root / "sub").mkdir()
        self.run_aider(output="Applied edit to b.py\n")
        await self.code(["sub/b.py"])
        self.run_aider(output="Applied edit to app.py\n"
                       "Applied edit to sub/b.py\n")
        await self.code(["sub/b.py", "app.py"])
        # The same file twice is one file, as aider counts it.
        self.run_aider(output="Applied edit to app.py\n")
        await self.code(["app.py", "./app.py"])

    async def test_snapshot_and_diff_are_taken_under_the_lock(self):
        # Another run edits app.py before this one gets the lock, and
        # again as soon as it is released.
        @contextlib.asynccontextmanager
        async def other_run_finishes():
            (self.root / "app.py").write_text("x = 9\n")
            yield
            (self.root / "app.py").write_text("x = 7\n")
        self.run_aider(output="No changes needed.\n")
        with mock.patch.object(server, "_lock", other_run_finishes):
            self.assertIn("(no changes to the listed files)", await self.code())

    async def test_second_run_waits_for_the_lock_then_gives_up(self):
        run = self.run_aider()
        with (open(server._LOCK_FILE, "a") as held,
              mock.patch.object(server, "_LOCK_WAIT", 0)):
            fcntl.flock(held, fcntl.LOCK_EX)
            with (mock.patch.object(server.asyncio, "sleep"),
                  self.assertRaisesRegex(ToolError, "still running")):
                await self.code()
        run.assert_not_called()
        await self.code()
        run.assert_called_once()

    async def test_missing_final_newline_is_marked_in_the_diff(self):
        (self.root / "app.py").write_text("x = 1")
        self.run_aider(edit=lambda root: (root / "app.py").write_text("x = 2"))
        marker = "\\ No newline at end of file\n"
        self.assertIn(f"-x = 1\n{marker}+x = 2\n{marker}", await self.code())

    async def test_long_output_keeps_its_end_and_long_diff_its_start(self):
        big = "".join(f"line {number}\n" for number in range(10_000))
        self.run_aider(output="a" * server._MAX_OUTPUT + "Applied edit "
                       "to app.py",
                       edit=lambda root: (root / "app.py").write_text(big))
        result = await self.code()
        self.assertIn("(start cut)", result)
        self.assertIn("Applied edit to app.py\n\n--- diff ---\n", result)
        self.assertIn("+line 0\n", result)
        self.assertTrue(result.endswith("... (cut; see the files)\n"))


class RunTest(unittest.IsolatedAsyncioTestCase):
    """_run and aider_code with a real process in place of aider."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = pathlib.Path(scratch.name).resolve()
        (self.root / "app.py").write_text("x = 1\n")
        self.pids = self.root / "pids"
        self.termed = self.root / "termed"
        for name, value in (("_GRACE", 1), ("_TIMEOUT", 30)):
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        lock = mock.patch.object(server, "_LOCK_FILE", self.root / "lock")
        lock.start()
        self.addCleanup(lock.stop)
        self.addCleanup(self.kill_leftovers)

    def kill_leftovers(self):
        for pid in self.pids.read_text().split() if self.pids.exists() else ():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid), signal.SIGKILL)

    def script(self, body):
        """Writes an executable /bin/sh script; returns its argv."""
        path = self.root / "fake-aider"
        path.write_text("#!/bin/sh\n" + textwrap.dedent(body))
        path.chmod(0o755)
        return [str(path)]

    @staticmethod
    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    async def until(self, condition):
        """Waits up to 10 s for condition(); fails if it stays false."""
        for _ in range(200):
            if condition():
                return
            await asyncio.sleep(0.05)
        self.fail("timed out")

    async def started_pids(self):
        """Waits until the script has logged its shell and child pids."""
        await self.until(lambda: self.pids.exists()
                         and len(self.pids.read_text().split()) == 2)
        return [int(pid) for pid in self.pids.read_text().split()]

    async def all_gone(self, pids):
        await self.until(lambda: not any(self.alive(pid) for pid in pids))

    def lock_is_free(self):
        with open(server._LOCK_FILE, "a", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        return True

    async def start_in_scope(self, argv):
        """Starts aider_code in an anyio scope; returns (task, scope, pids)."""
        scopes = []

        async def call():
            with anyio.CancelScope() as scope:
                scopes.append(scope)
                await server.aider_code("fix", str(self.root), ["app.py"])

        with mock.patch.object(server.shutil, "which", return_value=argv[0]):
            task = asyncio.create_task(call())
            pids = await self.started_pids()
            return task, scopes[0], pids

    async def test_run_returns_code_and_ordered_output_in_the_root(self):
        argv = self.script("""\
            echo "out $COLUMNS"; echo err >&2; pwd; printf '\\377\\n'; exit 3
            """)
        code, output = await server._run(argv, self.root)
        self.assertEqual(code, 3)
        self.assertEqual(output,
                         f"out 10000\nerr\n{self.root}\n\ufffd")

    async def test_a_timeout_stops_the_whole_group_and_keeps_the_output(self):
        argv = self.script(f"""\
            echo started
            sleep 60 &
            echo "$$ $!" > {self.pids}
            wait
            """)
        with mock.patch.object(server, "_TIMEOUT", 1):
            code, output = await server._run(argv, self.root)
        self.assertEqual((code, output), (None, "started"))
        await self.all_gone(await self.started_pids())

    async def test_a_child_that_left_the_group_cannot_hang_the_stop(self):
        # setsid puts the child out of reach of the group kill, and it
        # keeps aider's output pipe open.
        argv = self.script(f"""\
            setsid sleep 60 &
            echo "$$ $!" > {self.pids}
            echo started
            sleep 60
            """)
        with mock.patch.object(server, "_TIMEOUT", 1):
            code, output = await asyncio.wait_for(
                server._run(argv, self.root), 20)
        self.assertEqual((code, output), (None, "started"))

    async def test_sigterm_ignoring_aider_is_killed_after_the_grace(self):
        argv = self.script(f"""\
            trap '' TERM
            sleep 60 &
            echo "$$ $!" > {self.pids}
            while :; do sleep 1; done
            """)
        with mock.patch.object(server, "_TIMEOUT", 1):
            started = time.monotonic()
            code, _ = await server._run(argv, self.root)
        self.assertIsNone(code)
        self.assertGreaterEqual(time.monotonic() - started, 2)
        await self.all_gone(await self.started_pids())

    async def test_cancel_term_then_kill_keeps_the_lock_until_aider_is_gone(
            self):
        # aider ignores SIGTERM and says so; only SIGKILL after the grace
        # ends it. The lock must stay held for all of that.
        argv = self.script(f"""\
            trap 'touch {self.termed}' TERM
            sleep 60 &
            echo "$$ $!" > {self.pids}
            while :; do sleep 1; done
            """)
        task, scope, pids = await self.start_in_scope(argv)
        scope.cancel()
        await self.until(self.termed.exists)
        self.assertTrue(self.alive(pids[0]))
        self.assertFalse(self.lock_is_free())
        await task
        self.assertTrue(self.lock_is_free())
        await self.all_gone(pids)

    async def test_a_second_cancel_during_the_stop_still_kills_the_group(self):
        argv = self.script(f"""\
            trap '' TERM
            sleep 60 &
            trap 'touch {self.termed}' TERM
            echo "$$ $!" > {self.pids}
            while :; do sleep 1; done
            """)
        task, _, pids = await self.start_in_scope(argv)
        task.cancel()
        await self.until(self.termed.exists)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await self.all_gone(pids)
        self.assertTrue(self.lock_is_free())

    async def test_the_lock_is_held_while_aider_runs(self):
        release = self.root / "release"
        argv = self.script(f"""\
            echo "$$ $$" > {self.pids}
            while [ ! -e {release} ]; do sleep 0.05; done
            """)
        with mock.patch.object(server.shutil, "which",
                               return_value=argv[0]):
            first = asyncio.create_task(server.aider_code(
                "fix", str(self.root), ["app.py"]))
            await self.started_pids()
            self.assertFalse(self.lock_is_free())
            release.touch()
            await first
        self.assertTrue(self.lock_is_free())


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
        for model, command, text in ((None, "aider-gemini", "Gemini 3.1 Pro"),
                                     ("gemini", "aider-gemini", "Gemini"),
                                     ("opus", "aider-opus", "Claude Opus"),
                                     ("copilot", "aider-copilot",
                                      "Sonnet 5.6 (high effort) through "
                                      "GitHub Copilot")):
            with self.subTest(model=model):
                loaded = self.load(model)
                self.assertEqual((loaded._COMMAND, loaded.mcp.name),
                                 (command, command))
                self.assertIn(text, loaded.mcp.instructions)

    def test_gemini_and_opus_share_a_lock_and_copilot_has_its_own(self):
        # Shared so that Gemini can go back to Gemini 4, on Opus's account.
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
