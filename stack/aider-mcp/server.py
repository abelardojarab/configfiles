# /// script
# requires-python = ">=3.12"
# dependencies = ["mcp==2.3.0"]
# ///
"""Stdio MCP server: hands a coding task to aider on Gemini, Opus or Sonnet.

Claude Code and opencode cannot use cli-proxy-api's Antigravity Gemini
models themselves: Antigravity answers their system prompts with a 429.
aider's prompt passes, so this server runs the aider-gemini wrapper (on
PATH on the host, in code-server and in Hermes) once per task, in the
caller's working directory, and returns aider's reply and the diff of
the files it was given. The caller's own model never reaches Gemini; the task
text does.

AIDER_MCP_MODEL=opus runs the aider-opus wrapper instead, on litellm's
opus-5.5 route (Antigravity first, then Copilot), and
names the server aider-opus; gemini, the default, keeps aider-gemini.
AIDER_MCP_MODEL=sonnet runs aider-sonnet, on Claude Sonnet 5.6
through litellm's GitHub Copilot route, and names the server
aider-sonnet. aider-gemini goes through litellm too.

The client starts it over stdio, so aider sees the same files the
client does: `uv run --script server.py`. Gemini and Opus share a lock,
so one of them runs at a time. They have separate logins while Gemini
runs on 3.1 Pro; the lock is kept for a return to Gemini 4, which is on
Opus's Antigravity account, where a rejected request cools both down.
Sonnet has its own, named after its Copilot account. The lock files sit
next to this file, which the host, code-server and Hermes all run from
the same mounted path, so each lock covers all three.

aider runs without git (it never commits or touches .gitignore) and
keeps its history files in a temporary directory, not in workdir.

aider runs in its own process group. When the call is cancelled (the
client's TaskStop or a dropped request) or takes over _TIMEOUT, the whole
group is stopped, and the lock is released only after that, so
no aider or child of it is still editing files when the next run starts.
A cancelled call gets no reply, so files may be left half edited.
"""

import asyncio
import contextlib
import difflib
import fcntl
import os
import pathlib
import re
import shutil
import signal
import tempfile

import anyio  # pylint: disable=import-error
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
# A ToolError's message reaches the caller; any other exception shows
# only "Error executing tool <name>".
from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)

# Per model: the server's name and wrapper, the model as the server's
# instructions name it, what to tell the caller after a 429, and the
# lock file it takes.
_MODELS = {
    "gemini": ("aider-gemini", "Gemini 3.1 Pro",
               "Gemini rate-limited the request; the Gemini CLI login may be "
               "cooling down for 1-2 minutes.", ".aider-mcp.lock"),
    "opus": ("aider-opus", "Claude Opus through litellm",
             "Opus is rate-limited on Antigravity and on its Copilot "
             "fallback; the quotas may be used up for hours, so hand the "
             "task to another coder.", ".aider-mcp.lock"),
    "sonnet": ("aider-sonnet",
               "Claude Sonnet 5.6 (high effort) through GitHub Copilot",
               "GitHub Copilot rate-limited the request; try again later "
               "or hand the task to another coder.",
               ".aider-mcp-copilot.lock"),
}


def _model(name):
    """Return _MODELS[name]; raises SystemExit naming the known ones."""
    if name not in _MODELS:
        raise SystemExit(f"AIDER_MCP_MODEL={name!r}; known: "
                         f"{', '.join(sorted(_MODELS))}")
    return _MODELS[name]


_COMMAND, _MODEL_TEXT, _RATE_LIMITED_HINT, _LOCK_NAME = _model(
    os.environ.get("AIDER_MCP_MODEL", "gemini"))
_TIMEOUT = 900
# How long aider gets after SIGTERM before the group is killed.
_GRACE = 5
_LOCK_WAIT = 300
_LOCK_FILE = pathlib.Path(__file__).resolve().parent / _LOCK_NAME
_MAX_TASK = 20_000
_MAX_OUTPUT = 40_000
# --no-git: otherwise --yes-always accepts aider's offer to run git init
# and write a .gitignore in a directory outside any repository. It also
# turns off aider's repository map, so the caller names the files.
_FLAGS = ["--yes-always", "--no-git", "--map-tokens", "0",
          "--no-check-update", "--no-analytics", "--no-stream",
          "--no-pretty", "--no-fancy-input", "--no-show-release-notes",
          "--no-suggest-shell-commands", "--no-restore-chat-history"]
# aider prints each LLM error on a line of its own, then "Retrying in"
# when it will try again; it prints "Applied edit to <path>" per edit.
_ERROR_LINE = re.compile(r"^litellm\.(\w+Error)\b", re.MULTILINE)
_RETRY_LINE = re.compile(r"^Retrying in ", re.MULTILINE)
_APPLIED_LINE = re.compile(r"^Applied edit to (.+)$", re.MULTILINE)

mcp = MCPServer(
    _COMMAND,
    instructions=(
        f"Hands one well-specified coding task to aider running on "
        f"{_MODEL_TEXT}. Name the files it may edit; it edits "
        "them in place, never uses git, and returns its reply and the "
        "diff. Runs one task at a time; review the diff before relying "
        "on it."),
)


def _inside(workdir, name):
    """Return name resolved under workdir.

    Raises ToolError if it is outside workdir or is a directory.
    """
    path = (workdir / name).resolve()
    if not path.is_relative_to(workdir):
        raise ToolError(f"{name!r} is outside workdir {workdir}")
    if path.is_dir():
        raise ToolError(f"{name!r} is a directory, not a file")
    return path


def _read(path):
    """Return a file's text, or "" when it does not exist yet."""
    try:
        return path.read_text(errors="replace")
    except FileNotFoundError:
        return ""


@contextlib.asynccontextmanager
async def _lock():
    """Holds the model's run lock, shared by every client.

    Raises ToolError when another run holds it for over _LOCK_WAIT
    seconds. The lock is released on leaving the block, however it ends.
    """
    with open(_LOCK_FILE, "a", encoding="utf-8") as handle:
        deadline = asyncio.get_running_loop().time() + _LOCK_WAIT
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if asyncio.get_running_loop().time() > deadline:
                    raise ToolError(
                        f"another aider task is still running after "
                        f"{_LOCK_WAIT}s; try again later") from None
                await asyncio.sleep(2)
        yield


def _tail(text):
    """Return the last _MAX_OUTPUT characters of text, marked if cut."""
    if len(text) <= _MAX_OUTPUT:
        return text
    return "... (start cut)\n" + text[-_MAX_OUTPUT:]


def _diff(root, before):
    """Return the unified diff of each file in before against it now.

    Lines without a final newline get diff's marker for that. A diff
    over _MAX_OUTPUT characters is cut; the files hold all of it.
    """
    lines = []
    for path, text in before.items():
        name = path.relative_to(root)
        for line in difflib.unified_diff(
                text.splitlines(keepends=True),
                _read(path).splitlines(keepends=True),
                fromfile=f"a/{name}", tofile=f"b/{name}"):
            if not line.endswith("\n"):
                line += "\n\\ No newline at end of file\n"
            lines.append(line)
    diff = "".join(lines)
    if len(diff) > _MAX_OUTPUT:
        diff = diff[:_MAX_OUTPUT] + "\n... (cut; see the files)\n"
    return diff or "(no changes to the listed files)\n"


def _gave_up(output):
    """Return the LLM error aider stopped on, or None if it did not.

    aider exits 0 even when it gives up, so the sign is an error line
    with no "Retrying in" line after it.
    """
    errors = list(_ERROR_LINE.finditer(output))
    if not errors:
        return None
    retries = [match.start() for match in _RETRY_LINE.finditer(output)]
    if retries and retries[-1] > errors[-1].start():
        return None
    return errors[-1].group(1)


def _unlisted(output, editable):
    """Return the paths aider says it edited that are not in editable.

    aider resolves an edit's path against the files' directory (one
    file) or their common path, as aider.utils.find_common_root does.
    """
    if len(editable) == 1:
        base = editable[0].parent
    else:
        base = pathlib.Path(os.path.commonpath(editable))
    return sorted({name for name in _APPLIED_LINE.findall(output)
                   if (base / name).resolve() not in editable})


def _signal_group(proc, sig):
    """Sends sig to proc's process group; does nothing if it is gone."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, sig)


async def _stop(proc):
    """Stops aider's whole process group and waits for aider to exit.

    SIGTERM first; after _GRACE seconds, or once aider has exited, SIGKILL
    for anything of the group still running. Shielded: the MCP server
    cancels a call with an anyio scope, which would otherwise interrupt
    this on its next await, before aider has stopped.
    """
    with anyio.CancelScope(shield=True):
        _signal_group(proc, signal.SIGTERM)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), _GRACE)
        _signal_group(proc, signal.SIGKILL)
        # asyncio's wait() also waits for the output pipe to close, which a
        # child that left the group (setsid) can keep open: bound it.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), _GRACE)


async def _run(argv, root):
    """Runs aider; returns (exit code or None on timeout, its output).

    stderr goes into stdout, so the lines keep the order aider wrote. On
    timeout or cancellation the process group is stopped before this
    returns or raises CancelledError.
    """
    # A wide console keeps aider from wrapping the lines parsed above.
    env = dict(os.environ, COLUMNS="10000")
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=root, env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True)
    chunks = []

    async def drain():
        while chunk := await proc.stdout.read(65536):
            chunks.append(chunk)

    reader = asyncio.create_task(drain())
    code = None
    try:
        try:
            await asyncio.wait_for(proc.wait(), _TIMEOUT)
            code = proc.returncode
        except TimeoutError:
            await _stop(proc)
        # The pipe is closed by now unless a child left the group (setsid)
        # and kept it open; the reply then goes without its last lines.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(reader, _GRACE)
    except asyncio.CancelledError:
        await _stop(proc)
        raise
    finally:
        # A second cancel can interrupt _stop: never leave the group.
        _signal_group(proc, signal.SIGKILL)
        reader.cancel()
    return code, b"".join(chunks).decode(errors="replace").strip()


async def _run_aider(command, scratch, root, editable, readable, task):
    """Runs aider on the files; returns (exit code or None, output, diff)."""
    before = {path: _read(path) for path in editable}
    # "Task:" first: aider runs a message starting with / or ! as
    # one of its commands, and ! or /run as a shell command.
    argv = [command, *_FLAGS,
            "--chat-history-file", os.path.join(scratch, "chat.md"),
            "--input-history-file", os.path.join(scratch, "input"),
            "--message", f"Task: {task}"]
    for path in editable:
        argv += ["--file", str(path)]
    for path in readable:
        argv += ["--read", str(path)]
    code, output = await _run(argv, root)
    return code, output, _diff(root, before)


_EDITS = ToolAnnotations(readOnlyHint=False, destructiveHint=True)


@mcp.tool(annotations=_EDITS)
async def aider_code(task: str, workdir: str, files: list[str],
                     read_only_files: list[str] | None = None) -> str:
    """Run aider once: it edits files under workdir for task.

    files are the paths, relative to workdir, aider may edit or create;
    read_only_files it may only read. Returns aider's reply followed by
    the unified diff of files. Raises ToolError for an empty or too
    long task, a workdir that is not a directory, a path outside
    workdir or naming a directory, aider missing or another run
    holding the lock; and, with the diff so far, for a timeout, aider
    failing or giving up on an LLM error (saying when the model was
    rate-limited), or aider editing a file not in files. When the call
    is cancelled, aider and its children are stopped first, and files it
    was editing may be half edited.
    """
    if not task.strip() or len(task) > _MAX_TASK:
        raise ToolError(f"task must be 1 to {_MAX_TASK} characters")
    root = pathlib.Path(workdir).resolve()
    if not root.is_dir():
        raise ToolError(f"workdir is not a directory: {workdir}")
    if not files:
        raise ToolError("name at least one file aider may edit")
    # Without duplicates: aider's root for one file differs from many.
    editable = list(dict.fromkeys(
        _inside(root, name) for name in files))
    readable = list(dict.fromkeys(
        _inside(root, name) for name in read_only_files or []))
    command = shutil.which(_COMMAND)
    if not command:
        raise ToolError(f"{_COMMAND} is not on PATH")
    async with _lock():
        with tempfile.TemporaryDirectory() as scratch:
            code, output, diff = await _run_aider(
                command, scratch, root, editable, readable, task)
    report = f"{_tail(output)}\n\n--- diff ---\n{diff}"
    if code is None:
        raise ToolError(f"aider took over {_TIMEOUT}s.\n{report}")
    error = _gave_up(output)
    if code != 0 or error:
        hint = ""
        if error == "RateLimitError":
            hint = f"{_RATE_LIMITED_HINT}\n"
        detail = f"exit {code}, {error}" if error else f"exit {code}"
        raise ToolError(f"aider failed ({detail}).\n{hint}{report}")
    unlisted = _unlisted(output, editable)
    if unlisted:
        raise ToolError(f"aider also edited files not in files: "
                        f"{', '.join(unlisted)}.\n{report}")
    return report


if __name__ == "__main__":
    mcp.run("stdio")
