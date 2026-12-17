"""Tests for slurm-mcp: commands run, input checks and tool annotations.

Run in the image (from stack/):
  docker run --rm -v "$PWD/slurm-mcp:/app" -w /app stack-slurm-mcp \
      /opt/venv/bin/python -m unittest test_server
"""

import datetime
import subprocess
import unittest
from unittest import mock

from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)

import server


class ToolTest(unittest.TestCase):
    def setUp(self):
        done = subprocess.CompletedProcess([], 0, stdout="out\n", stderr="")
        patcher = mock.patch.object(server.subprocess, "run",
                                    return_value=done)
        self.slurm_run = patcher.start()
        self.addCleanup(patcher.stop)

    def argv(self):
        return self.slurm_run.call_args.args[0]

    def test_commands_are_read_only_slurm_queries(self):
        calls = (
            (server.cluster_status, (), "sinfo"),
            (server.partitions, (), "sinfo"),
            (server.node_details, ("ubuntu06",), "scontrol"),
            (server.job_queue, (), "squeue"),
            (server.job_details, ("123_4",), "scontrol"),
            (server.job_history, (), "sacct"),
        )
        for tool, args, command in calls:
            with self.subTest(tool=tool.__name__):
                self.assertEqual(tool(*args), "out")
                argv = self.argv()
                self.assertEqual(argv[0], command)
                if command == "scontrol":
                    self.assertEqual(argv[1], "show")
                self.assertFalse(self.slurm_run.call_args.kwargs.get("shell"))

    def test_queue_filters(self):
        server.job_queue(user="abelardojara", state="running")
        self.assertEqual(self.argv()[-4:],
                         ["-u", "abelardojara", "-t", "RUNNING"])

    def start(self):
        argv = self.argv()
        return argv[argv.index("-S") + 1]

    def test_history_starts_days_back(self):
        server.job_history(days=31, user="abelardojara")
        start = datetime.date.today() - datetime.timedelta(days=31)
        self.assertEqual(self.start(), start.isoformat())
        self.assertEqual(self.argv()[-2:], ["-u", "abelardojara"])
        self.assertNotIn("-a", self.argv())
        server.job_history()
        start = datetime.date.today() - datetime.timedelta(days=1)
        self.assertEqual(self.start(), start.isoformat())
        self.assertIn("-a", self.argv())

    def test_history_of_a_job_searches_all_of_time(self):
        server.job_history(job_id="42")
        self.assertEqual(self.start(), "2000-01-01")
        self.assertEqual(self.argv()[-2:], ["-j", "42"])
        server.job_history(days=7, job_id="42")
        start = datetime.date.today() - datetime.timedelta(days=7)
        self.assertEqual(self.start(), start.isoformat())

    def test_bad_arguments_never_reach_slurm(self):
        calls = (
            lambda: server.node_details("ubuntu06; rm -rf /"),
            lambda: server.node_details("-h"),
            lambda: server.job_details("12 13"),
            lambda: server.job_queue(user="--all"),
            lambda: server.job_queue(state="whatever"),
            lambda: server.job_history(days=0),
            lambda: server.job_history(days=32),
            lambda: server.job_history(job_id="1,2"),
        )
        for call in calls:
            with self.assertRaises(ToolError):
                call()
        self.slurm_run.assert_not_called()


class AnnotationTest(unittest.TestCase):
    def test_every_tool_is_marked_read_only(self):
        tools = server.mcp._tool_manager.list_tools()
        self.assertEqual(len(tools), 6)
        for tool in tools:
            with self.subTest(tool=tool.name):
                self.assertTrue(tool.annotations.read_only_hint)
                self.assertIs(tool.annotations.destructive_hint, False)


class RunTest(unittest.TestCase):
    def test_failure_returns_slurms_message(self):
        done = subprocess.CompletedProcess([], 1, stdout="",
                                           stderr="Invalid job id\n")
        with mock.patch.object(server.subprocess, "run", return_value=done), \
                self.assertRaisesRegex(ToolError, "Invalid job id"):
            server.job_details("99")

    def test_error_with_exit_zero_is_reported(self):
        done = subprocess.CompletedProcess(
            [], 0, stdout="JOBID|PARTITION\n",
            stderr="squeue: error: Invalid user: nobody2\n")
        with mock.patch.object(server.subprocess, "run", return_value=done), \
                self.assertRaisesRegex(ToolError, "Invalid user"):
            server.job_queue(user="nobody2")

    def test_empty_output_says_so(self):
        done = subprocess.CompletedProcess([], 0, stdout="\n", stderr="")
        with mock.patch.object(server.subprocess, "run", return_value=done):
            self.assertEqual(server.job_history(), "(no output)")

    def test_timeout_is_reported(self):
        with mock.patch.object(server.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired(
                                   "sinfo", 30)), \
                self.assertRaisesRegex(ToolError, "took over"):
            server.cluster_status()

    def test_long_error_is_cut(self):
        done = subprocess.CompletedProcess([], 1, stdout="",
                                           stderr="e" * 5000)
        with mock.patch.object(server.subprocess, "run", return_value=done), \
                self.assertRaises(ToolError) as caught:
            server.cluster_status()
        self.assertLess(len(str(caught.exception)), 2100)

    def test_long_output_is_cut(self):
        done = subprocess.CompletedProcess([], 0, stdout="x" * 70_000,
                                           stderr="")
        with mock.patch.object(server.subprocess, "run", return_value=done):
            out = server.cluster_status()
        self.assertLess(len(out), 61_000)
        self.assertIn("cut", out)


if __name__ == "__main__":
    unittest.main()
