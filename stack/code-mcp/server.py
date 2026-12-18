# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "mcp==2.3.0",
#   "tree-sitter==0.27.0",
#   "tree-sitter-c==0.24.2",
#   "tree-sitter-cpp==0.23.4",
#   "tree-sitter-python==0.25.0",
#   "uvicorn==0.58.0",
# ]
# ///
"""HTTP MCP server for the source trees indexed in ~/.gtags.

~/.gtags holds one link per source tree (cruise, embedded-linux, the
scratch tree's nvcpu/dev, ...) and one GNU Global index over them,
kept current by systemd/gtags-update.timer. The links point into
/media/workspace and /home, so this runs on the host, as
systemd/code-mcp.service, and serves http://$BIND:$PORT/mcp on the
Docker bridge address 172.17.0.1, where the host and the stack's
containers reach it. Callers can read every file under the links, so
every request must carry "Authorization: Bearer $CODE_MCP_TOKEN";
the server reads that token from the file CODE_MCP_ENV_FILE names
(stack/.env) and will not start without it.

Paths in and out are relative to ~/.gtags, as global prints them:
the link's name, then the path inside its tree.

- list_trees names the trees and where each link points.
- find_definition, find_references, find_files and list_definitions
  run global over the index.
- grep_code runs ripgrep through the links, so it also sees files the
  index skips (build files, docs, languages dotfiles/gtags.conf does not
  map).
- read_file returns numbered lines of one file.
- enclosing_definition parses a file with tree-sitter and returns the
  function or type around a line.
"""

import hmac
import os
import pathlib
import signal
import subprocess
import tempfile
import threading

import tree_sitter  # pylint: disable=import-error
import tree_sitter_c  # pylint: disable=import-error
import tree_sitter_cpp  # pylint: disable=import-error
import tree_sitter_python  # pylint: disable=import-error
import uvicorn
# The host's pylint lacks mcp; uv installs it for this script.
from mcp.server.mcpserver import MCPServer  # pylint: disable=import-error
# A ToolError's message reaches the caller; any other exception shows
# only "Error executing tool <name>".
from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)
from mcp.types import ToolAnnotations  # pylint: disable=import-error

_ROOT = pathlib.Path.home() / ".gtags"
_MAX_RESULTS = 500
_MAX_LINES = 400
_MAX_LINE_CHARS = 300
# A line is read at most this far, so one huge line costs no more. A
# character takes at most four bytes, so a line cut here is always
# longer than _MAX_LINE_CHARS and gets the cut marker.
_MAX_LINE_BYTES = 4 * _MAX_LINE_CHARS + 4
_TIMEOUT = 120
# The largest indexed source file is an 87 MB generated header; read_file
# streams a file but keeps one line whole, and tree-sitter parses all of
# one, so each refuses larger files rather than hold them in memory.
_MAX_READ_BYTES = 128 << 20
_MAX_PARSE_BYTES = 16 << 20
# read_file cuts a returned line here, so a minified or generated file
# cannot turn 400 lines into a reply of many MB.
_MAX_READ_LINE_CHARS = 4000
# At most this many global or ripgrep runs at once; another waits for
# a free slot up to _TIMEOUT.
_RUNS = threading.BoundedSemaphore(3)
_GRAMMARS = {
    ".c": tree_sitter_c.language,
    ".py": tree_sitter_python.language,
    **dict.fromkeys((".h", ".hh", ".hpp", ".hxx", ".cc", ".cpp", ".cxx",
                     ".cu", ".cuh"), tree_sitter_cpp.language),
}
# Node types that enclosing_definition returns, in all three grammars.
_DEFINITIONS = frozenset((
    "function_definition", "class_definition", "class_specifier",
    "struct_specifier", "union_specifier", "enum_specifier",
    "namespace_definition"))
# These name a type as well as define one ("struct foo *make(void)",
# "struct foo;"); only one with a body is a definition.
_TYPE_SPECIFIERS = frozenset((
    "class_specifier", "struct_specifier", "union_specifier",
    "enum_specifier"))

mcp = MCPServer(
    "code",
    instructions=(
        "The user's source trees (cruise, embedded-linux, nvcpu scratch "
        "and more), indexed with GNU Global and refreshed nightly. Paths "
        "are relative to the index root and start with a tree's name; "
        "list_trees names them. Start with find_definition, find_files "
        "or grep_code (which needs a tree or directory), then read_file "
        "or enclosing_definition on what they return."),
)


def _read_lines(stream, keep):
    r"""Return the first keep lines of a binary stream, and how many in all.

    Lines end at \n alone, as global, ripgrep and tree-sitter count
    them, and lose a \r before it. Each is read at most _MAX_LINE_BYTES
    far, and one over _MAX_LINE_CHARS is cut and marked, so memory stays
    bounded whatever the stream holds.
    """
    kept = []
    total = 0
    while raw := stream.readline(_MAX_LINE_BYTES):
        rest = raw
        while rest and not rest.endswith(b"\n"):
            rest = stream.readline(_MAX_LINE_BYTES)
        total += 1
        if len(kept) < keep:
            line = (raw.removesuffix(b"\n").removesuffix(b"\r")
                    .decode(errors="replace"))
            if len(line) > _MAX_LINE_CHARS:
                line = line[:_MAX_LINE_CHARS] + " ..."
            kept.append(line)
    return kept, total


def _child_env():
    """Return this process's environment with /usr/bin first in PATH.

    global -f re-parses an indexed file. For the languages
    dotfiles/gtags.conf hands to Pygments, the Pygments script runs the
    first python3 in PATH, and that python3 needs the pygments module.
    uv puts its own environment's bin first in PATH, and its python3
    lacks pygments; /usr/bin/python3 has it, so /usr/bin goes first.
    """
    path = os.environ.get("PATH", "")
    return {**os.environ, "PATH": f"/usr/bin:{path}" if path else "/usr/bin"}


def _run(argv, cwd, keep, ok=(0,)):
    """_run_one under _RUNS; raises ToolError if no slot frees in time."""
    if not _RUNS.acquire(timeout=_TIMEOUT):
        raise ToolError(f"other searches kept every slot for {_TIMEOUT}s; "
                        "try again")
    try:
        return _run_one(argv, cwd, keep, ok)
    finally:
        _RUNS.release()


def _run_one(argv, cwd, keep, ok):
    """Run argv in cwd; return its first keep stdout lines and their count.

    ok lists the exit codes that mean success: ripgrep exits 1 when
    nothing matches, and 2 after files that --no-messages keeps quiet
    (broken links in a tree). Raises ToolError for any other exit, a
    kill by a signal, an exit in ok but not 0 that wrote to stderr, and
    a run past _TIMEOUT seconds.
    """
    expired = threading.Event()
    # A session of its own, so a timeout kills every process argv starts.
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
            argv, cwd=cwd, env=_child_env(), stdout=subprocess.PIPE,
            stderr=errors, start_new_session=True) as child:
        def expire():
            expired.set()
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:  # every process had exited
                pass
        timer = threading.Timer(_TIMEOUT, expire)
        timer.start()
        try:
            kept, total = _read_lines(child.stdout, keep)
            code = child.wait()
        finally:
            timer.cancel()
        errors.seek(0)
        stderr = errors.read(4096).decode(errors="replace").strip()
    if expired.is_set():
        raise ToolError(f"{argv[0]} took over {_TIMEOUT}s; narrow the "
                        "pattern or the path")
    if code < 0:
        raise ToolError(f"{argv[0]} was killed by signal {-code}")
    if code not in ok or code and stderr:
        raise ToolError(f"{argv[0]} failed (exit {code}): "
                        f"{stderr or 'no message'}")
    return kept, total


def _cut(lines, total):
    """Return lines joined, marking how many of total they leave out."""
    shown = list(lines)
    if total > len(lines):
        shown.append(f"... ({total - len(lines)} more; narrow the query)")
    return "\n".join(shown)


def _limit(limit):
    """Return limit; raises ToolError outside 1.._MAX_RESULTS."""
    if not 1 <= limit <= _MAX_RESULTS:
        raise ToolError(f"limit must be 1 to {_MAX_RESULTS}")
    return limit


def _trees():
    """Return _ROOT's trees, sorted: its directories and links to them.

    Hidden directories are not trees: the index updates stage their
    copies of the index files in ~/.gtags/.staging and .rebuild.
    """
    return [entry for entry in sorted(_ROOT.iterdir())
            if entry.is_dir() and not entry.name.startswith(".")]


def _resolve(path):
    """Return the real file or directory behind a path under _ROOT.

    Raises ToolError for an absolute path, a ".." part, a path that
    does not start with one of _trees() (the index files beside them
    and the hidden staging directories are not trees), a missing file,
    or one whose real location leaves its tree through a link inside
    it.
    """
    pure = pathlib.PurePosixPath(path)
    # is_absolute, not a "/" first part: POSIX keeps "//" as its own
    # first part, and _ROOT / "//etc" is "//etc".
    if not pure.parts or pure.is_absolute() or ".." in pure.parts:
        raise ToolError(f"{path!r} is not a path relative to the index "
                         "root, as find_files prints them")
    tree = (_ROOT / pure.parts[0]).resolve()
    real = (_ROOT / path).resolve()
    if (pure.parts[0].startswith(".") or not tree.is_dir()
            or not real.exists() or not real.is_relative_to(tree)):
        raise ToolError(f"no file or directory {path!r} in the index")
    return real


def _lines(data):
    r"""Return data split into lines on b"\n" alone.

    That is how global, ripgrep and tree-sitter count lines;
    bytes.splitlines would also split on \r.
    """
    lines = data.split(b"\n")
    return lines[:-1] if lines[-1] == b"" else lines


def _path_and_line(match):
    """Return (path, line number) of a path:line:text match, to sort by."""
    path, _, rest = match.partition(":")
    number = rest.partition(":")[0]
    return path, int(number) if number.isdigit() else 0


def _numbered(path, first, lines, total):
    """Return lines, which start at line first of total, numbered."""
    text = "\n".join(f"{number:6} {line}"
                     for number, line in enumerate(lines, first))
    return (f"{path} lines {first}-{first + len(lines) - 1} of {total}\n"
            f"{text}")


def _size_check(path, real, cap, tool, hint=""):
    """Raise ToolError if the file at real is over cap bytes."""
    size = real.stat().st_size
    if size > cap:
        raise ToolError(f"{path!r} is {size / (1 << 20):.1f} MB, over the "
                        f"{cap >> 20} MB {tool} reads{hint}")


def _global(*args, limit):
    """Return global's matches for args as path:line:text, cut at limit."""
    limit = _limit(limit)
    return _cut(*_run(["global", "--result=grep", *args], _ROOT, limit)
                ) or "No matches."


_READS = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


@mcp.tool(annotations=_READS)
def list_trees() -> str:
    """Return each indexed tree, one per line, as name -> link target.

    Every path the other tools take or return starts with one of these
    names. A tree that is a directory rather than a link has no target.
    A link whose target is missing is left out, as it holds no files.
    Returns "No trees." when there is none.
    """
    return "\n".join(
        f"{tree.name} -> {os.readlink(tree)}" if tree.is_symlink()
        else tree.name for tree in _trees()) or "No trees."


@mcp.tool(annotations=_READS)
def find_definition(symbol: str, limit: int = 50) -> str:
    """Return where a function, type or macro is defined: path:line:text.

    symbol is a name or a POSIX regular expression ("^dma_.*_init$").
    Raises ToolError for an empty symbol or a limit outside
    1.._MAX_RESULTS.
    """
    if not symbol.strip():
        raise ToolError("symbol must not be empty")
    return _global("-d", "--", symbol, limit=limit)


@mcp.tool(annotations=_READS)
def find_references(symbol: str, limit: int = 100) -> str:
    """Return where a defined symbol is used: path:line:text.

    Names the index has no definition for (locals, struct members)
    give no references; grep_code finds those. Raises ToolError as
    find_definition does.
    """
    if not symbol.strip():
        raise ToolError("symbol must not be empty")
    return _global("-r", "--", symbol, limit=limit)


@mcp.tool(annotations=_READS)
def find_files(pattern: str, limit: int = 100) -> str:
    """Return indexed source paths matching a regular expression.

    Raises ToolError for an empty pattern or a limit outside
    1.._MAX_RESULTS.
    """
    if not pattern.strip():
        raise ToolError("pattern must not be empty")
    limit = _limit(limit)
    return _cut(*_run(["global", "-P", "--", pattern], _ROOT, limit)
                ) or "No files match."


@mcp.tool(annotations=_READS)
def list_definitions(path: str) -> str:
    """Return the functions, types and macros one file defines, in order.

    Raises ToolError as _resolve does, for a directory, or with
    global's message for a file the index has not parsed (a language
    it skips, or a file added since the last nightly update).
    """
    if not _resolve(path).is_file():
        raise ToolError(f"{path!r} is a directory")
    return _cut(*_run(["global", "--result=grep", "-f", "--", path], _ROOT,
                      _MAX_RESULTS)) or "No definitions in the index."


@mcp.tool(annotations=_READS)
def grep_code(pattern: str, path: str, limit: int = 100) -> str:
    """Return lines matching a regex, as path:line:text, under path.

    path is a tree, directory or file as find_files prints it. All
    trees at once would run past _TIMEOUT, so path is required. ripgrep
    follows no link it finds while searching, and _resolve keeps path
    itself inside its tree, so no search leaves its tree. Each file
    gives at most 20 matching lines; files over _MAX_READ_BYTES are
    skipped, and refused when path names one. Results are in path and
    line order; when more than limit match, which ones are shown can
    differ between calls. Raises ToolError for an empty pattern or path
    (listing the trees), a limit
    outside 1.._MAX_RESULTS, a path _resolve rejects or a pattern
    ripgrep rejects.
    """
    if not pattern.strip():
        raise ToolError("pattern must not be empty")
    limit = _limit(limit)
    if not path.strip("/"):
        trees = ", ".join(entry.name for entry in _trees())
        raise ToolError(f"path must name a tree or directory: {trees}")
    # A trailing slash makes the kernel resolve a tree's own link,
    # which ripgrep would otherwise skip without --follow.
    real = _resolve(path)
    target = path.rstrip("/") + "/" if real.is_dir() else path
    # --max-filesize skips only the files ripgrep finds, not one named.
    if real.is_file():
        _size_check(path, real, _MAX_READ_BYTES, "grep_code")
    # Four threads, so a few agents searching at once leave cores free.
    lines, total = _run(
        ["rg", "--threads=4", "--no-messages", "--line-number",
         "--no-heading", "--with-filename", "--max-count=20",
         f"--max-columns={_MAX_LINE_CHARS}", "--max-columns-preview",
         f"--max-filesize={_MAX_READ_BYTES}", "--", pattern, target],
        _ROOT, limit, ok=(0, 1, 2))
    return _cut(sorted(lines, key=_path_and_line), total) or "No matches."


@mcp.tool(annotations=_READS)
def read_file(path: str, start: int = 1, count: int = 200) -> str:
    r"""Return count numbered lines of a file, from line start.

    Lines end at \n alone, as global, ripgrep and tree-sitter count
    them. Raises ToolError as _resolve does, for a directory, a file
    over _MAX_READ_BYTES, a start below 1 or past the end, or a count
    outside 1.._MAX_LINES. An empty file says so. A line over
    _MAX_READ_LINE_CHARS is cut and marked; grep_code shows a match's
    part of it.
    """
    real = _resolve(path)
    if not real.is_file():
        raise ToolError(f"{path!r} is a directory")
    if not 1 <= count <= _MAX_LINES:
        raise ToolError(f"count must be 1 to {_MAX_LINES}")
    if start < 1:
        raise ToolError("start must be 1 or more")
    _size_check(path, real, _MAX_READ_BYTES, "read_file")
    # Iterating a binary file splits on b"\n" alone; only the asked-for
    # lines are kept, the rest only counted.
    shown = []
    total = 0
    with real.open("rb") as handle:
        for total, raw in enumerate(handle, 1):
            if start <= total < start + count:
                line = (raw.removesuffix(b"\n").removesuffix(b"\r")
                        .decode(errors="replace"))
                if len(line) > _MAX_READ_LINE_CHARS:
                    line = line[:_MAX_READ_LINE_CHARS] + " ..."
                shown.append(line)
    if total == 0:
        return f"{path} is empty"
    if start > total:
        raise ToolError(f"start must be 1 to {total}")
    return _numbered(path, start, shown, total)


@mcp.tool(annotations=_READS)
def enclosing_definition(path: str, line: int) -> str:
    """Return the innermost function or type around a line, numbered.

    Parses C, C++ (and CUDA) and Python with tree-sitter. A definition
    over _MAX_LINES lines is cut; read_file shows the rest. Raises
    ToolError as _resolve does, for another language, an empty file, a
    line outside the file, or a line outside every definition, for a
    directory and for a file over _MAX_PARSE_BYTES. A struct, union,
    enum or class counts only with its body, so a line that merely
    names one ("struct foo *make(void)") gets the function around it.
    """
    real = _resolve(path)
    if not real.is_file():
        raise ToolError(f"{path!r} is a directory")
    _size_check(path, real, _MAX_PARSE_BYTES, "enclosing_definition",
                hint="; read_file and grep_code read it")
    grammar = _GRAMMARS.get(real.suffix)
    if grammar is None:
        raise ToolError(f"no grammar for {real.suffix!r} files; known: "
                         f"{', '.join(sorted(_GRAMMARS))}")
    source = real.read_bytes()
    parser = tree_sitter.Parser(tree_sitter.Language(grammar()))
    lines = _lines(source)
    if not lines:
        raise ToolError(f"{path!r} is empty")
    if not 1 <= line <= len(lines):
        raise ToolError(f"line must be 1 to {len(lines)}")
    # The first non-blank column, so the point lands inside the line's
    # code rather than in the whitespace its parent owns.
    column = len(lines[line - 1]) - len(lines[line - 1].lstrip())
    node = parser.parse(source).root_node.descendant_for_point_range(
        (line - 1, column), (line - 1, column))
    while node is not None and not _is_definition(node):
        node = node.parent
    if node is None:
        raise ToolError(f"line {line} is outside every function and type")
    first = node.start_point.row + 1
    count = min(node.end_point.row + 2 - first, _MAX_LINES)
    shown = [raw.removesuffix(b"\r").decode(errors="replace")
             for raw in lines[first - 1:first - 1 + count]]
    return f"{node.type}\n" + _numbered(path, first, shown, len(lines))


def _is_definition(node):
    """True for a node enclosing_definition returns."""
    return node.type in _DEFINITIONS and (
        node.type not in _TYPE_SPECIFIERS
        or node.child_by_field_name("body") is not None)


class _RequireToken:
    """ASGI wrapper that answers 401 unless the request has the token.

    Only lifespan events pass unchecked; a websocket, which this server
    does not serve, is closed.
    """

    def __init__(self, app, token):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "lifespan":
            sent = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(sent, self.expected):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain")]})
                await send({"type": "http.response.body",
                            "body": b"missing or wrong bearer token\n"})
                return
        await self.app(scope, receive, send)


def _token(env_file):
    r"""Return CODE_MCP_TOKEN's value in env_file, or "" if it has none.

    Follows the rules of Docker Compose, which reads stack/.env for
    LibreChat, that a token can need: the last plain CODE_MCP_TOKEN=
    line wins, and a trailing \r and one pair of surrounding quotes are
    dropped. Comments and escapes are not handled.
    """
    value = ""
    for line in pathlib.Path(env_file).read_text().splitlines():
        if line.startswith("CODE_MCP_TOKEN="):
            value = line.partition("=")[2]
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return value


def _app(token, bind):
    """Return the MCP app behind the token check.

    Raises ValueError when token is empty, so the server never runs
    open.
    """
    if not token:
        raise ValueError("CODE_MCP_TOKEN is not set")
    return _RequireToken(mcp.streamable_http_app(host=bind), token)


if __name__ == "__main__":
    _BIND = os.environ.get("BIND", "127.0.0.1")
    uvicorn.run(_app(_token(os.environ["CODE_MCP_ENV_FILE"]), _BIND),
                host=_BIND, port=int(os.environ.get("PORT", "18110")))
