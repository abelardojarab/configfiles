"""Tests for code-mcp: path checks, limits, the commands run, parsing.

Run from stack/code-mcp:
  uv run --no-project --python 3.12 --with mcp==2.3.0 \
      --with tree-sitter==0.27.0 --with tree-sitter-c==0.24.2 \
      --with tree-sitter-cpp==0.23.4 --with tree-sitter-python==0.25.0 \
      python -m unittest test_server
"""

# The tests check the module's private helpers and limits directly.
# pylint: disable=protected-access

import asyncio
import io
import pathlib
import tempfile
import time
import unittest
from unittest import mock

from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)
from starlette import testclient

import server

_C = b"""#include <x.h>

int add(int a, int b)
{
    return a + b;
}
"""
_CPP = b"""namespace n {
class K {
  int f() {
    return 1;
  }
};
}
"""
_PY = b"""class Box:
    def size(self):
        return 3
"""
# A forward declaration, a function returning a struct, a local of that
# type, and a struct with a body; the last line has no newline.
_STRUCTS = b"""struct foo;
struct foo *make(int x)
{
\tstruct foo *p = 0;
\treturn p;
}
struct bar {
\tint x;
};"""


class _FakeChild:
    """What subprocess.Popen returns, for an exit code and its output."""

    def __init__(self, out, code):
        self.stdout = io.BytesIO(out)
        self.code = code

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def wait(self):
        return self.code


class CodeTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        base = pathlib.Path(scratch.name)
        # The index root as on the host: a link to a tree elsewhere, the
        # index files beside it, and outside.txt beyond every tree.
        (base / "src" / "lib").mkdir(parents=True)
        (base / "outside.txt").write_text("secret\n")
        root = base / "gtags"
        root.mkdir()
        (root / "tree").symlink_to(base / "src")
        (root / "GTAGS").write_bytes(b"")
        # Where the index updates stage their copy of the index files.
        (root / ".staging").mkdir()
        (root / ".staging" / "GTAGS").write_bytes(b"")
        (base / "src" / "escape").symlink_to(base / "outside.txt")
        (base / "src" / "lib" / "dir.c").mkdir()
        for name, text in (("add.c", _C), ("k.hpp", _CPP), ("box.py", _PY),
                           ("notes.txt", b"one\ntwo\nthree\n"),
                           ("s.c", _STRUCTS), ("empty.py", b"")):
            (base / "src" / "lib" / name).write_bytes(text)
        patcher = mock.patch.object(server, "_ROOT", root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = root
        self.result = (0, "", "")
        self.calls = []
        patcher = mock.patch.object(server.subprocess, "Popen",
                                    side_effect=self.fake_popen)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_popen(self, argv, **kwargs):
        self.calls.append((argv, kwargs["cwd"]))
        code, out, err = self.result
        kwargs["stderr"].write(err.encode())
        return _FakeChild(out.encode(), code)

    # Links show "name -> target" and plain directories their name
    # alone; hidden directories, broken links and the index files are
    # left out. Nothing is run.
    def test_list_trees_names_trees_skips_the_rest_and_runs_nothing(self):
        (self.root / "plain").mkdir()
        (self.root / "gone").symlink_to(self.root / "missing")
        self.assertEqual(server.list_trees(),
                         f"plain\ntree -> {self.root.parent / 'src'}")
        self.assertEqual(self.calls, [])

    # A root holding only the index files and hidden directories.
    def test_list_trees_without_trees_says_so(self):
        (self.root / "tree").unlink()
        self.assertEqual(server.list_trees(), "No trees.")

    # Only paths inside one of the root's trees pass.
    def test_resolve_rejects_paths_outside_the_trees(self):
        for path in ("", "/etc/passwd", "//etc/passwd",
                     "tree/../../outside.txt", "tree/lib/..", "GTAGS",
                     "tree/missing.c", "nope/x.c", "tree/escape", ".staging",
                     ".staging/GTAGS"):
            with self.subTest(path=path):
                with self.assertRaises(ToolError):
                    server._resolve(path)
        self.assertEqual(server._resolve("tree/lib/add.c").read_bytes(), _C)

    # Each index query runs global in the root with the symbol after --.
    def test_index_queries_run_global_in_the_root(self):
        self.result = (0, "tree/lib/add.c:3:int add(int a, int b)\n", "")
        self.assertEqual(server.find_definition("add"),
                         "tree/lib/add.c:3:int add(int a, int b)")
        server.find_references("-x")
        server.find_files("add")
        server.list_definitions("tree/lib/add.c")
        self.assertEqual(self.calls, [
            (["global", "--result=grep", "-d", "--", "add"], self.root),
            (["global", "--result=grep", "-r", "--", "-x"], self.root),
            (["global", "-P", "--", "add"], self.root),
            (["global", "--result=grep", "-f", "--", "tree/lib/add.c"],
             self.root)])

    def test_bad_query_input_is_rejected_before_global_runs(self):
        for call in (lambda: server.find_definition(" "),
                     lambda: server.find_references(""),
                     lambda: server.find_files(""),
                     lambda: server.grep_code("", "tree"),
                     lambda: server.grep_code("x", "tree/../.."),
                     lambda: server.list_definitions("tree/lib"),
                     lambda: server.find_definition("x", 0),
                     lambda: server.find_files("x", server._MAX_RESULTS + 1),
                     lambda: server.grep_code("x", "tree", limit=0)):
            with self.assertRaises(ToolError):
                call()
        self.assertEqual(self.calls, [])

    # Both limit bounds, and the marker for what the limit cut.
    def test_limit_bounds_and_cut_marker(self):
        self.result = (0, "".join(f"f{i}\n" for i in range(5)), "")
        for limit in (0, server._MAX_RESULTS + 1):
            with self.assertRaisesRegex(ToolError, "limit"):
                server.find_files("f", limit)
        self.assertEqual(server.find_files("f", 1),
                         "f0\n... (4 more; narrow the query)")
        self.assertEqual(server.find_files("f", 2),
                         "f0\nf1\n... (3 more; narrow the query)")
        self.assertEqual(server.find_files("f", 4),
                         "f0\nf1\nf2\nf3\n... (1 more; narrow the query)")
        self.assertEqual(len(server.find_files("f", 5).splitlines()), 5)
        self.assertEqual(
            len(server.find_files("f", server._MAX_RESULTS).splitlines()), 5)

    # A line of _MAX_LINE_CHARS is whole; one more character is cut.
    def test_long_lines_are_cut(self):
        whole = "x" * server._MAX_LINE_CHARS
        self.result = (0, f"{whole}\n{whole}y\n", "")
        self.assertEqual(server.find_definition("x"),
                         f"{whole}\n{whole} ...")

    # global exits 0 when nothing matches, so any other exit is an
    # error, with or without a message.
    def test_global_failure_without_a_message_is_raised(self):
        self.result = (1, "a:1:x\n", "")
        with self.assertRaisesRegex(ToolError, r"\(exit 1\): no message"):
            server.find_definition("x")

    # stderr after a zero exit is a warning: the output stands.
    def test_zero_exit_keeps_output_despite_stderr(self):
        self.result = (0, "a:1:x\n", "warning")
        self.assertEqual(server.find_definition("x"), "a:1:x")

    def test_empty_output_says_nothing_matched(self):
        self.assertEqual(server.find_definition("x"), "No matches.")
        self.assertEqual(server.grep_code("x", "tree"), "No matches.")
        self.assertEqual(server.find_files("x"), "No files match.")
        self.assertEqual(server.list_definitions("tree/lib/box.py"),
                         "No definitions in the index.")

    # ripgrep exits 1 for no match and 2 for files --no-messages hides;
    # its matches stand. An error it reports, a bad regex, is raised.
    def test_grep_keeps_quiet_failures_and_raises_reported_ones(self):
        self.result = (2, "b:1:x\na:2:x\n", "")
        self.assertEqual(server.grep_code("x", "tree/lib"), "a:2:x\nb:1:x")
        self.result = (1, "", "")
        self.assertEqual(server.grep_code("x", "tree/lib"), "No matches.")
        self.result = (2, "", "regex parse error")
        with self.assertRaisesRegex(ToolError, "regex parse error"):
            server.grep_code("(", "tree")

    # Matches sort by path, then by line number, not as text; a path
    # with a colon in it sorts on its first part, without failing.
    def test_grep_sorts_by_path_then_line_number(self):
        self.result = (0, "b:1:x\na:10:x\na:9:x\nb:c:2:x\n", "")
        self.assertEqual(server.grep_code("x", "tree"),
                         "a:9:x\na:10:x\nb:c:2:x\nb:1:x")

    # Each file gives at most 20 matches, long lines come back as
    # ripgrep's preview, and files read_file would refuse are skipped.
    def test_grep_caps_matches_per_file_line_width_and_file_size(self):
        server.grep_code("x", "tree")
        argv = self.calls[0][0]
        for flag in ("--max-count=20", "--max-columns-preview",
                     f"--max-columns={server._MAX_LINE_CHARS}",
                     f"--max-filesize={server._MAX_READ_BYTES}"):
            self.assertIn(flag, argv)

    # ripgrep searches each tree through its own link (the trailing
    # slash), follows no link inside one, such as tree/escape, and uses
    # at most four threads.
    def test_grep_caps_threads_and_follows_no_link(self):
        for path in ("tree", "tree/lib/add.c", "tree/lib/"):
            server.grep_code("x", path)
        self.assertEqual([argv[-2:] for argv, _ in self.calls],
                         [["x", "tree/"], ["x", "tree/lib/add.c"],
                          ["x", "tree/lib/"]])
        self.assertTrue(all("--follow" not in argv and "--threads=4" in argv
                            for argv, _ in self.calls))

    # Every tree at once would time out, so grep needs a path; the
    # refusal names the trees and searches nothing.
    def test_grep_without_a_path_names_the_trees(self):
        for path in ("", "/"):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ToolError, "directory: tree$"):
                    server.grep_code("x", path)
        self.assertEqual(self.calls, [])

    # Files past the caps are refused before they are read, searched or
    # parsed.
    def test_large_files_are_refused(self):
        notes = len(b"one\ntwo\nthree\n")
        with mock.patch.object(server, "_MAX_READ_BYTES", notes - 1):
            with self.assertRaisesRegex(ToolError,
                                        "over the 0 MB read_file reads$"):
                server.read_file("tree/lib/notes.txt")
        with mock.patch.object(server, "_MAX_READ_BYTES", notes):
            self.assertTrue(server.read_file("tree/lib/notes.txt"))
        with mock.patch.object(server, "_MAX_READ_BYTES", notes - 1):
            with self.assertRaisesRegex(ToolError, "MB grep_code reads$"):
                server.grep_code("x", "tree/lib/notes.txt")
        self.assertEqual(self.calls, [])
        with mock.patch.object(server, "_MAX_READ_BYTES", notes):
            server.grep_code("x", "tree/lib/notes.txt")
        with mock.patch.object(server, "_MAX_PARSE_BYTES", len(_C) - 1):
            with self.assertRaisesRegex(ToolError, "enclosing_definition "
                                        "reads; read_file and grep_code"):
                server.enclosing_definition("tree/lib/add.c", 5)
        with mock.patch.object(server, "_MAX_PARSE_BYTES", len(_C)):
            self.assertTrue(server.enclosing_definition("tree/lib/add.c", 5))

    def test_read_file_numbers_lines_within_bounds(self):
        self.assertEqual(server.read_file("tree/lib/notes.txt", 2, 5),
                         "tree/lib/notes.txt lines 2-3 of 3\n"
                         "     2 two\n     3 three")
        self.assertEqual(server.read_file("tree/lib/notes.txt", 2, 1),
                         "tree/lib/notes.txt lines 2-2 of 3\n     2 two")
        for start, count in ((0, 1), (4, 1), (1, 0),
                             (1, server._MAX_LINES + 1)):
            with self.subTest(start=start, count=count):
                with self.assertRaises(ToolError):
                    server.read_file("tree/lib/notes.txt", start, count)
        with self.assertRaisesRegex(ToolError, "directory"):
            server.read_file("tree/lib")
        self.assertEqual(server.read_file("tree/lib/notes.txt", 1, 2),
                         "tree/lib/notes.txt lines 1-2 of 3\n"
                         "     1 one\n     2 two")

    # A line past _MAX_READ_LINE_CHARS is cut and marked; one at it is
    # whole.
    def test_read_file_cuts_long_lines(self):
        with mock.patch.object(server, "_MAX_READ_LINE_CHARS", 3):
            self.assertEqual(server.read_file("tree/lib/notes.txt"),
                             "tree/lib/notes.txt lines 1-3 of 3\n"
                             "     1 one\n     2 two\n     3 thr ...")

    # Only so many commands run at once; past the wait, a call fails.
    def test_runs_wait_for_a_free_slot(self):
        full = server.threading.Semaphore(0)
        with mock.patch.object(server, "_RUNS", full), \
                mock.patch.object(server, "_TIMEOUT", 0.1):
            with self.assertRaisesRegex(ToolError, "kept every slot"):
                server.find_definition("x")
        self.assertEqual(self.calls, [])
        server.find_definition("x")
        self.assertEqual(len(self.calls), 1)

    # A start below 1 is refused before the file is read.
    def test_read_file_checks_start_before_reading(self):
        with mock.patch.object(server, "_MAX_READ_BYTES", 0):
            with self.assertRaisesRegex(ToolError, "start must be 1 or more"):
                server.read_file("tree/lib/notes.txt", 0)

    def test_empty_files_say_so(self):
        for start in (1, 2):
            self.assertEqual(server.read_file("tree/lib/empty.py", start),
                             "tree/lib/empty.py is empty")
        with self.assertRaisesRegex(ToolError, "is empty"):
            server.enclosing_definition("tree/lib/empty.py", 1)

    # Lines end at \n alone, as global, ripgrep and tree-sitter count
    # them: a form feed or a lone \r stays in its line, a \r before \n
    # is dropped.
    def test_read_file_splits_lines_on_newline_alone(self):
        (self.root / "tree" / "lib" / "ff.c").write_bytes(
            b"a\r\n\x0cb\nc\rd")
        self.assertEqual(server.read_file("tree/lib/ff.c"),
                         "tree/lib/ff.c lines 1-3 of 3\n"
                         "     1 a\n     2 \x0cb\n     3 c\rd")

    def test_enclosing_definition_counts_lines_as_tree_sitter_does(self):
        (self.root / "tree" / "lib" / "cr.c").write_bytes(
            b"/* a\rb */\nint f(void)\n{\n  return 0;\n}\n")
        self.assertTrue(server.enclosing_definition("tree/lib/cr.c", 4)
                        .startswith("function_definition\ntree/lib/cr.c "
                                    "lines 2-5 of 5\n"))
        with self.assertRaisesRegex(ToolError, "1 to 5"):
            server.enclosing_definition("tree/lib/cr.c", 6)
        # A \r before \n is not shown.
        (self.root / "tree" / "lib" / "crlf.c").write_bytes(
            b"int f(void)\r\n{\r\n}\r\n")
        self.assertTrue(server.enclosing_definition("tree/lib/crlf.c", 2)
                        .endswith("     2 {\n     3 }"))

    # The innermost definition: a C function, a C++ method rather than
    # its class (also from the method's own indented first line, whose
    # leading blanks belong to the class), a Python method.
    def test_enclosing_definition_finds_the_innermost_definition(self):
        for path, line, kind, span in (
                ("tree/lib/add.c", 5, "function_definition", "3-6 of 6"),
                ("tree/lib/k.hpp", 3, "function_definition", "3-5 of 7"),
                ("tree/lib/k.hpp", 2, "class_specifier", "2-6 of 7"),
                ("tree/lib/box.py", 3, "function_definition", "2-3 of 3")):
            with self.subTest(path=path, line=line):
                result = server.enclosing_definition(path, line)
                self.assertTrue(result.startswith(f"{kind}\n{path} lines "
                                                  f"{span}\n"), result)

    # A struct named on a function's first line or in a local's
    # declaration is not a definition; one with a body is. The file's
    # last line, without a newline, counts.
    def test_enclosing_definition_skips_structs_without_a_body(self):
        for line, kind, span in ((2, "function_definition", "2-6 of 9"),
                                 (4, "function_definition", "2-6 of 9"),
                                 (8, "struct_specifier", "7-9 of 9")):
            with self.subTest(line=line):
                result = server.enclosing_definition("tree/lib/s.c", line)
                self.assertTrue(result.startswith(
                    f"{kind}\ntree/lib/s.c lines {span}\n"), result)
        self.assertTrue(server.enclosing_definition("tree/lib/s.c", 9)
                        .endswith("     9 };"))
        with self.assertRaisesRegex(ToolError, "outside every"):
            server.enclosing_definition("tree/lib/s.c", 1)

    # A definition longer than _MAX_LINES is cut, not refused.
    def test_enclosing_definition_cuts_a_long_definition(self):
        with mock.patch.object(server, "_MAX_LINES", 2):
            result = server.enclosing_definition("tree/lib/add.c", 5)
        self.assertTrue(result.startswith(
            "function_definition\ntree/lib/add.c lines 3-4 of 6\n"), result)

    def test_enclosing_definition_rejects_what_it_cannot_place(self):
        for path, line, error in (("tree/lib/add.c", 1, "outside every"),
                                  ("tree/lib/add.c", 0, "line must be"),
                                  ("tree/lib/add.c", 7, "line must be"),
                                  ("tree/lib/notes.txt", 1, "no grammar"),
                                  ("tree/lib", 1, "directory"),
                                  ("tree/lib/dir.c", 1, "directory")):
            with self.subTest(path=path, line=line):
                with self.assertRaisesRegex(ToolError, error):
                    server.enclosing_definition(path, line)


class RunTest(unittest.TestCase):
    """_run with real processes."""

    def run_sh(self, script, keep=10, ok=(0,)):
        return server._run(["sh", "-c", script], "/", keep, ok)

    # Lines end at \n alone and lose a \r before it; past keep they are
    # only counted; a long line is cut while it is read.
    def test_lines_split_on_newline_alone_and_long_ones_are_cut(self):
        self.assertEqual(self.run_sh(r"printf 'a\r\n\014b\nc\rd\n'"),
                         (["a", "\x0cb", "c\rd"], 3))
        self.assertEqual(self.run_sh("seq 10", keep=3), (["1", "2", "3"], 10))
        long_line = "head -c 5000 /dev/zero | tr '\\0' x; echo; echo y"
        self.assertEqual(self.run_sh(long_line),
                         (["x" * server._MAX_LINE_CHARS + " ...", "y"], 2))

    def test_failures_are_raised(self):
        for script, ok, error in (
                ("exit 3", (0,), r"\(exit 3\): no message"),
                ("kill -9 $$", (0,), "signal 9"),
                ("echo oops >&2; exit 2", (0, 1, 2), r"\(exit 2\): oops")):
            with self.subTest(script=script):
                with self.assertRaisesRegex(ToolError, error):
                    self.run_sh(script, ok=ok)
        self.assertEqual(self.run_sh("echo a; exit 2", ok=(0, 1, 2)),
                         (["a"], 1))
        self.assertEqual(self.run_sh("echo warn >&2; echo a"), (["a"], 1))

    # global's Pygments parser runs the first python3 in PATH, which
    # must be /usr/bin's even when another (uv's) comes first here.
    def test_commands_find_usr_bin_python3_first(self):
        with tempfile.TemporaryDirectory() as venv_bin:
            fake = pathlib.Path(venv_bin, "python3")
            fake.write_text("#!/bin/sh\n")
            fake.chmod(0o755)
            with mock.patch.dict(server.os.environ,
                                 PATH=f"{venv_bin}:/usr/bin:/bin"):
                self.assertEqual(self.run_sh("command -v python3"),
                                 (["/usr/bin/python3"], 1))
        with mock.patch.dict(server.os.environ, PATH=""):
            self.assertEqual(server._child_env()["PATH"], "/usr/bin")

    # The whole process group is killed, so a child still holding
    # stdout open (sleep here) cannot keep the read waiting.
    def test_a_run_past_the_timeout_is_killed(self):
        start = time.monotonic()
        with mock.patch.object(server, "_TIMEOUT", 0.2):
            with self.assertRaisesRegex(ToolError, "took over 0.2s"):
                self.run_sh("sleep 5; echo late")
        self.assertLess(time.monotonic() - start, 3)


class TokenTest(unittest.TestCase):
    def setUp(self):
        async def inner(_scope, _receive, send):
            await send({"type": "http.response.start", "status": 200,
                        "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})
        self.client = testclient.TestClient(
            server._RequireToken(inner, "s3cret"))

    # Only the exact bearer token reaches the MCP app.
    def test_requests_without_the_token_get_401(self):
        for headers in ({}, {"Authorization": "Bearer wrong"},
                        {"Authorization": "s3cret"}):
            with self.subTest(headers=headers):
                self.assertEqual(
                    self.client.get("/mcp", headers=headers).status_code, 401)
        response = self.client.get(
            "/mcp", headers={"Authorization": "Bearer s3cret"})
        self.assertEqual((response.status_code, response.text), (200, "ok"))

    # A websocket, which the server does not serve, is closed unchecked
    # by the app behind.
    def test_websockets_are_closed_without_reaching_the_app(self):
        sent, reached = [], []

        async def app(*_):
            reached.append(True)

        async def send(message):
            sent.append(message)
        check = server._RequireToken(app, "s3cret")
        asyncio.run(check({"type": "websocket", "headers": []}, None, send))
        self.assertEqual((sent, reached),
                         ([{"type": "websocket.close", "code": 1008}], []))

    # The real app behind the check: lifespan events pass through, and
    # a request without the token is refused.
    def test_app_starts_and_refuses_requests_without_the_token(self):
        with testclient.TestClient(server._app("s3cret", "127.0.0.1")) as app:
            self.assertEqual(app.post("/mcp").status_code, 401)

    # As Docker Compose reads .env: the last assignment, without a
    # trailing \r or one pair of quotes.
    def test_token_is_read_from_the_env_file_as_compose_reads_it(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env") as env:
            for text, token in (("A=1\n", ""),
                                ("CODE_MCP_TOKEN=x\nCODE_MCP_TOKEN=y\n", "y"),
                                ("CODE_MCP_TOKEN=\"q\"\r\n", "q"),
                                ("CODE_MCP_TOKEN='a=b'\n", "a=b")):
                with self.subTest(text=text):
                    env.seek(0)
                    env.truncate()
                    env.write(text)
                    env.flush()
                    self.assertEqual(server._token(env.name), token)

    def test_server_refuses_to_start_without_a_token(self):
        with self.assertRaisesRegex(ValueError, "CODE_MCP_TOKEN"):
            server._app("", "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
