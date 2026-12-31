# /// script
# requires-python = ">=3.12"
# dependencies = ["mcp==2.3.0", "pyyaml==6.0.3", "httpx2==2.18.1"]
# ///
"""Stdio MCP server: asks Gemini one task, with tools of MCP groups.

Claude Code and opencode cannot talk to cli-proxy-api's Antigravity
Gemini models themselves: Antigravity answers their system prompts with
a 429 (stack/aider-mcp/server.py says more). This server sends its own
neutral system prompt instead, so their orchestrators can ask Gemini for
a plan, a review or research and get its answer back as text.

The caller names groups of stack/mcp-groups/manifest.yaml. The server
starts their servers as mcp_sync.py's sync writes them for a client on
MCP_NETWORK (host or stack) with its secrets inline, and offers Gemini
the tools a server marks read-only: an unmarked tool counts as one
that writes.
A server the manifest gives offer_all_tools: true has all its tools
offered.
It never starts itself, whatever the manifest says. It runs the calls
Gemini makes and returns Gemini's answer and the calls it made.

The model is Gemini 3.1 Pro through litellm, which has no fallback for
it. cli-proxy-api behind it serves the model with the Gemini CLI login,
apart from its Antigravity login. A run takes the lock file
aider-mcp's Gemini and Opus runs take, so Gemini has one run at a time.

The client starts it over stdio, `uv run --script server.py`, with
MCP_NETWORK and LITELLM_URL set as manifest.yaml says.
"""

import asyncio
import contextlib
import fcntl
import json
import os
import pathlib
import sys
import time

import httpx2  # pylint: disable=import-error
from mcp import (  # pylint: disable=import-error
    ClientSession, StdioServerParameters)
from mcp.client.stdio import stdio_client  # pylint: disable=import-error
from mcp.client.streamable_http import (  # pylint: disable=import-error
    create_mcp_http_client, streamable_http_client)
from mcp.server.mcpserver import MCPServer  # pylint: disable=import-error
from mcp.types import ToolAnnotations  # pylint: disable=import-error
# A ToolError's message reaches the caller; any other exception shows
# only "Error executing tool <name>".
from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "mcp-groups"))
import mcp_sync  # noqa: E402  pylint: disable=C0413,E0401


def _setting(name, allowed=None):
    """Return environment variable name; SystemExit if unset or not allowed."""
    value = os.environ.get(name, "")
    if not value or (allowed and value not in allowed):
        raise SystemExit(f"{name}={value!r}; set it as manifest.yaml says"
                         + (f" (one of {', '.join(allowed)})"
                            if allowed else ""))
    return value


_NETWORK = _setting("MCP_NETWORK", ("host", "stack"))
_LITELLM_URL = _setting("LITELLM_URL")
_SELF = "ask-gemini"
_MODEL = "gemini-3.1-pro-preview"
_SYSTEM = (
    "You are a careful assistant answering one task for another "
    "program. Use the tools when they help. "
    "Reply with the complete answer itself, in plain text or Markdown.")
_LOCK_FILE = _HERE.parent / "aider-mcp" / ".aider-mcp.lock"
_LOCK_WAIT = 300
_STARTUP_TIMEOUT = 120  # all servers, started and their tools listed
_START_TIMEOUT = 60  # one server, started and its tools listed
_TIMEOUT = 600  # Gemini's turns and tool calls, once the lock is held
_REQUEST_TIMEOUT = 300  # one request to litellm
_TOOL_TIMEOUT = 180  # one tool call
_MAX_TURNS = 25
_MAX_TASK = 20_000
_MAX_RESULT = 20_000
_MAX_DETAIL = 2000  # of an error reply quoted in a ToolError
_RATE_LIMITED_HINT = (
    "Gemini rate-limited the request; the Gemini CLI login may be cooling "
    "down for 1-2 minutes.")

mcp = MCPServer(
    _SELF,
    instructions=(
        "Asks Gemini 3.1 Pro one task and returns its answer. Give it the "
        "MCP groups (as in stack/mcp-groups/manifest.yaml) whose tools it "
        "may use, or none: it gets the tools a server marks read-only. "
        "It also gets every tool of a server the manifest marks "
        "offer_all_tools: true. "
        "Those may write files or act, as office and minecraft do. "
        "Runs one task at a time, shared with aider-gemini, aider-opus and "
        "aider-sonnet."),
)


def _servers(manifest, groups):
    """Return the servers of groups, in group order, once, without this one.

    Raises ToolError naming the known groups for a group not in it.
    """
    known = manifest["groups"]
    unknown = [group for group in groups if group not in known]
    if unknown:
        raise ToolError(f"unknown groups {', '.join(unknown)}; known: "
                        f"{', '.join(known)}")
    names = [name for group in groups for name in known[group]]
    return [name for name in dict.fromkeys(names) if name != _SELF]


async def _open(stack, entry):
    """Start one server from its sync entry; return its ClientSession."""
    if "url" in entry:
        http = await stack.enter_async_context(
            create_mcp_http_client(headers=entry["headers"]))
        read, write, *_ = await stack.enter_async_context(
            streamable_http_client(entry["url"], http_client=http))
    else:
        params = StdioServerParameters(
            command=entry["command"], args=entry["args"],
            env={**os.environ, **entry["env"]})
        read, write = await stack.enter_async_context(stdio_client(params))
    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    return session


async def _start(stack, manifest, names, secrets):
    """Start the named servers; return (tools, schemas, problems).

    tools maps each offered name, "<server>__<tool>", to (session, tool),
    and schemas gives those tools in the chat API's form. A server offers:
    - the tools it marks read-only
    - all its tools, when its manifest entry sets offer_all_tools: true
    problems has a "<server>: ..." line for:
    - each server that did not start
    - each server that did not close
    Servers start one at a time, each within _START_TIMEOUT seconds and
    all within _STARTUP_TIMEOUT; one past that is not started. A server
    that offers a tool stays open until stack closes; any other is
    closed before _start returns.
    """
    client = {"secrets": "inline", "network": _NETWORK}
    specs = manifest["servers"]
    tools, schemas, problems = {}, [], []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _STARTUP_TIMEOUT
    for name in names:
        spec = specs[name]
        left = deadline - loop.time()
        if left <= 0:
            problems.append(f"{name}: did not start: the {_STARTUP_TIMEOUT}s "
                            "for starting servers ran out")
            continue
        # pylint: disable=no-member  # asyncio.timeout is Python 3.11+
        try:
            entry = mcp_sync.build_entry(name, spec, client, secrets)
            async with (contextlib.AsyncExitStack() as own,
                        asyncio.timeout(min(_START_TIMEOUT, left))):
                session = await _open(own, entry)
                listed = (await session.list_tools()).tools
                started = own.pop_all()
        # One server that will not start leaves the others usable.
        except Exception as error:  # pylint: disable=broad-except
            problems.append(f"{name}: did not start: "
                            f"{type(error).__name__}: {error}")
            continue
        # Anything but true keeps the read-only rule.
        offer_all = spec.get("offer_all_tools") is True
        before = len(schemas)
        for tool in listed:
            marked = tool.annotations and tool.annotations.read_only_hint
            if not (offer_all or marked):
                continue
            offered = f"{name}__{tool.name}"
            tools[offered] = (session, tool.name)
            schemas.append({"type": "function", "function": {
                "name": offered, "description": tool.description or "",
                "parameters": tool.input_schema}})
        if len(schemas) > before:
            stack.push_async_callback(_close, name, started, problems)
        else:
            await _close(name, started, problems)
    return tools, schemas, problems


async def _close(name, started, problems):
    """Close one started server; a failure is appended to problems.

    A server that does not close cleanly costs only its line, not the
    answer.
    """
    try:
        await started.aclose()
    except Exception as error:  # pylint: disable=broad-except
        problems.append(f"{name}: did not close: "
                        f"{type(error).__name__}: {error}")


async def _post(body, key):
    """Send one chat request to litellm; return the reply's message.

    The request is async, so cancelling the run (its timeout, or the
    client) closes it before the lock is released. Raises ToolError for
    an HTTP error (saying when it is a rate limit), for litellm
    unreachable or over _REQUEST_TIMEOUT, or for a reply with no message.
    """
    try:
        async with httpx2.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
            response = await client.post(
                f"{_LITELLM_URL}/chat/completions", json=body,
                headers={"Authorization": f"Bearer {key}"})
    except httpx2.HTTPError as error:
        raise ToolError(f"cannot reach litellm at {_LITELLM_URL}: "
                        f"{type(error).__name__}: {error}") from None
    detail = response.text[:_MAX_DETAIL]
    if response.is_error:
        hint = (f"\n{_RATE_LIMITED_HINT}"
                if response.status_code == 429 else "")
        raise ToolError(f"litellm answered {response.status_code}: "
                        f"{detail}{hint}")
    try:
        message = response.json()["choices"][0]["message"]
    # Not JSON, or JSON without choices[0].message.
    except (ValueError, LookupError, TypeError):
        message = None
    if not isinstance(message, dict):
        raise ToolError(f"litellm sent no message: {detail}")
    return message


async def _call(tools, call):
    """Run one tool call; return its result, or the error, as text.

    Gemini gets a failure as the call's result, so it can try another way.
    """
    function = call["function"]
    target = tools.get(function["name"])
    if target is None:
        return f"error: there is no tool {function['name']}"
    session, name = target
    try:
        arguments = json.loads(function.get("arguments") or "{}")
        result = await session.call_tool(
            name, arguments, read_timeout_seconds=_TOOL_TIMEOUT)
    # Whatever the server or the arguments did, Gemini hears of it.
    except Exception as error:  # pylint: disable=broad-except
        return f"error: {type(error).__name__}: {error}"
    text = "\n".join(part.text for part in result.content
                     if part.type == "text") or "(no text in the result)"
    if result.is_error:
        text = f"error: {text}"
    if len(text) > _MAX_RESULT:
        text = text[:_MAX_RESULT] + "\n... (cut)"
    return text


async def _turn(messages, schemas, key):
    """Send the conversation, offering schemas if any; return the reply.

    The reply is appended to messages whole: Gemini's tool calls carry
    signatures it checks when they come back.
    """
    body = {"model": _MODEL, "messages": messages}
    if schemas:
        body["tools"] = schemas
    message = await _post(body, key)
    messages.append(message)
    return message


def _answer(message):
    """Return a reply's text; raises ToolError when it has none."""
    answer = (message.get("content") or "").strip()
    if not answer:
        raise ToolError("Gemini returned no answer")
    return answer


async def _converse(task, tools, schemas, key):
    """Run Gemini's turns until it answers; return (answer, calls made).

    After _MAX_TURNS - 1 turns with tools, the last one offers none, so
    Gemini answers. Raises ToolError when the answer has no text.
    """
    messages = [{"role": "system", "content": _SYSTEM},
                {"role": "user", "content": task}]
    calls = []
    for _ in range(_MAX_TURNS - 1):
        message = await _turn(messages, schemas, key)
        if not message.get("tool_calls"):
            return _answer(message), calls
        for call in message["tool_calls"]:
            calls.append(call["function"]["name"])
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": await _call(tools, call)})
    return _answer(await _turn(messages, [], key)), calls


async def _lock():
    """Take the Gemini run lock, shared with aider-mcp.

    Returns the open lock file; closing it unlocks. Raises ToolError when
    another run holds it for over _LOCK_WAIT seconds. flock has no
    timeout, so this polls, as aider-mcp's lock does.
    """
    # Returned open: the caller's with block closes it, which unlocks.
    handle = open(_LOCK_FILE, "a")  # noqa: SIM115
    deadline = time.monotonic() + _LOCK_WAIT
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return handle
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ToolError(
                        f"another Gemini or Opus run is still going after "
                        f"{_LOCK_WAIT}s; try again later") from None
                await asyncio.sleep(2)
    # Not handed to the caller (given up or cancelled): close it here.
    except BaseException:
        handle.close()
        raise


# What clients that weigh tool hints need to know of ask_gemini.
_ANNOTATIONS = ToolAnnotations(
    openWorldHint=True,
    # offer_all_tools can hand Gemini tools that write or act in Minecraft.
    readOnlyHint=False,
    destructiveHint=True,
)


@mcp.tool(annotations=_ANNOTATIONS)
async def ask_gemini(task: str, groups: list[str]) -> str:
    """Ask Gemini 3.1 Pro one task; it may use the groups' offered tools.

    groups are manifest.yaml group names, such as web-info or local; an
    empty list gives Gemini no tools. Returns Gemini's answer, the tool
    calls it made and any server problems (_start's). Raises ToolError
    for an empty or too long task, an unknown group, a missing
    LITELLM_MASTER_KEY, another run holding the lock, an error from
    or a bad reply from litellm (saying when it is a rate limit),
    an empty answer, or a run over _TIMEOUT seconds.
    """
    if not task.strip() or len(task) > _MAX_TASK:
        raise ToolError(f"task must be 1 to {_MAX_TASK} characters")
    manifest = mcp_sync.load_manifest()
    names = _servers(manifest, groups)
    secrets = mcp_sync.env_secrets()
    key = secrets.get("LITELLM_MASTER_KEY")
    if not key:
        raise ToolError("LITELLM_MASTER_KEY is not set in stack/.env")
    # Closing stack closes the servers, adding to problems any that fail.
    async with contextlib.AsyncExitStack() as stack:
        # Starting servers uses no Gemini request, so it runs before
        # the lock and does not hold the aider servers up.
        tools, schemas, problems = await _start(stack, manifest, names,
                                                secrets)
        with await _lock():
            # pylint: disable=no-member  # asyncio.timeout is Python 3.11+
            try:
                async with asyncio.timeout(_TIMEOUT):
                    answer, calls = await _converse(task, tools, schemas,
                                                    key)
            except TimeoutError:
                raise ToolError(f"Gemini took over {_TIMEOUT}s") from None
    report = [answer, "", f"--- tool calls ({len(calls)}) ---", *calls]
    if problems:
        report += ["", "--- server problems ---", *problems]
    return "\n".join(report)


if __name__ == "__main__":
    mcp.run("stdio")
