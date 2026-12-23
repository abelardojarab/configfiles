"""Telegram / Discord bridge into the OpenHands (agent-canvas) orchestrator.

Each allow-listed chat/channel gets its own long-lived OpenHands
conversation (created lazily, id cached in CONVERSATIONS_STATE_FILE).
Every inbound message is sent into that conversation with run=True, the
bridge polls execution_status until the agent goes idle, then relays
agent_final_response back to the chat.

Commands: /model [name] (list/switch this chat's LLM profile, always prints
which one is active), /agent [name] (list/switch this chat's agent profile --
e.g. default vs orchestrator-gemini vs orchestrator-qwen -- always prints
which one is active), /status (non-blocking conversation status -- works even
mid-run), /restart (stop + forget this chat's conversation so the next
message starts fresh). None of /model, /agent, /status, or /restart take the
per-chat lock ask() holds, so all four still work as an escape hatch while a
turn is slow or stuck instead of queuing silently behind it.

Switching agent profile changes the whole agent/LLM/MCP setup, so /agent
stops and forgets this chat's current conversation (like /restart) and
remembers the chosen profile in ConversationStore -- the next message starts
a fresh conversation launched on that profile. It stays sticky across
/restart too, until /agent picks something else.

Anyone who can message the bot can make the orchestrator run shell
commands, read/write the mounted workspace, and reach the docker socket
it has access to. TELEGRAM_ALLOWED_CHAT_IDS / DISCORD_ALLOWED_CHANNEL_IDS
are not a nicety here -- treat them like a root shell allow-list.
"""

import asyncio
import json
import logging
import os
import re
import weakref
from collections.abc import Coroutine
from pathlib import Path

import httpx

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx logs every request URL at INFO, and Telegram's Bot API puts the
# bot token in the URL, so at INFO the token went into docker logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("chat-bridge")

OPENHANDS_BASE_URL = os.environ.get("OPENHANDS_BASE_URL", "http://openhands:8000")
OPENHANDS_API_KEY_FILE = os.environ.get("OPENHANDS_API_KEY_FILE", "/run/secrets/openhands-api-key")
OPENHANDS_WORKSPACE = os.environ.get("OPENHANDS_WORKSPACE", "/projects/workspace")
STATE_FILE = Path(os.environ.get("CONVERSATIONS_STATE_FILE", "/data/conversations.json"))

# Files that MCP servers such as office-mcp saved, mounted read-only. A reply
# that names one of them gets it attached; no other path is ever sent.
ATTACH_ROOT = Path(os.environ.get(
    "ATTACH_ROOT", "/home/abelardojara/workspace/agent-files"))
_PHOTO_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
_MAX_ATTACHMENTS = 5
# Bot API limits: sendPhoto takes up to 10 MB, sendDocument up to 50 MB.
_TELEGRAM_PHOTO_BYTES = 10 * 1024 * 1024
_TELEGRAM_FILE_BYTES = 50 * 1024 * 1024
# Discord's upload limit for a server without boosts.
_DISCORD_FILE_BYTES = 10 * 1024 * 1024

POLL_INTERVAL_SECS = 2.0
POLL_TIMEOUT_SECS = float(os.environ.get("OPENHANDS_POLL_TIMEOUT_SECS", "600"))
TERMINAL_STATUSES = {"idle", "finished", "error", "stuck"}

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ALLOWED_CHAT_IDS = {
    int(x) for x in os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if x.strip()
}

DISCORD_BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
DISCORD_ALLOWED_CHANNEL_IDS = {
    int(x) for x in os.environ.get("DISCORD_ALLOWED_CHANNEL_IDS", "").split(",") if x.strip()
}


def load_api_key() -> str:
    return Path(OPENHANDS_API_KEY_FILE).read_text().strip()


class ConversationStore:
    """Persists per-chat state (OpenHands conversation_id + chosen agent
    profile name) across bridge restarts.

    Older state files store a flat chat_key -> conversation_id string; those
    entries are upgraded to {"conversation_id": ...} in memory on load and
    rewritten in the new shape on the next save.
    """

    def __init__(self, path: Path):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        raw: dict = json.loads(path.read_text()) if path.exists() else {}
        self._data: dict[str, dict] = {
            key: (value if isinstance(value, dict) else {"conversation_id": value})
            for key, value in raw.items()
        }

    def _save(self) -> None:
        self._path.write_text(json.dumps(self._data))

    def get_conversation(self, key: str) -> str | None:
        return self._data.get(key, {}).get("conversation_id")

    def set_conversation(self, key: str, conversation_id: str) -> None:
        self._data.setdefault(key, {})["conversation_id"] = conversation_id
        self._save()

    def pop_conversation(self, key: str) -> str | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        conversation_id = entry.pop("conversation_id", None)
        if not entry:
            self._data.pop(key, None)
        if conversation_id is not None:
            self._save()
        return conversation_id

    def get_agent_profile(self, key: str) -> str | None:
        """This chat's explicitly-chosen agent profile name, or None to use
        the OpenHands server's active_agent_profile_id default."""
        return self._data.get(key, {}).get("agent_profile")

    def set_agent_profile(self, key: str, name: str) -> None:
        self._data.setdefault(key, {})["agent_profile"] = name
        self._save()


# How often _send_message posts a message, and the words by which it knows
# OpenHands' MCPTimeoutError in the body of a 500. After a 500 the agent
# server closes its connection; without the pause, OpenHands' own proxy
# reuses that connection for the resend and answers 502.
_SEND_TRIES = 4
_RESEND_PAUSE_SECS = 2.0
_MCP_TIMEOUT_TEXT = "MCP tool listing timed out"
_TELEGRAM_UPDATES = 256
_DROPPED_REPLY = "(dropped by /restart or /agent)"
_NOT_STOPPED_NOTE = ("Could not stop the old conversation: it may still be "
                     "running. Check the agent-canvas UI.")
_MCP_CALL_NOTE = "A tool call already sent to an MCP server may still finish."


class SendDroppedError(Exception):
    """_drop() came during a send, whose turn may still begin.

    post is the request, still running, and conversation_id its target.
    """

    def __init__(self, post: asyncio.Task[httpx.Response],
                 conversation_id: str) -> None:
        super().__init__(conversation_id)
        self.post = post
        self.conversation_id = conversation_id


class OpenHandsClient:
    def __init__(self):
        self._client = httpx.AsyncClient(
            base_url=OPENHANDS_BASE_URL,
            headers={"X-Session-API-Key": load_api_key()},
            # OpenHands' API goes unresponsive to ALL requests -- not just
            # the busy conversation's -- for 1-2+ minutes while a turn is
            # running (observed 2026-08-21: 100s+ stretches with zero log
            # activity server-side, not a slow-but-progressing call). A flat
            # 30s timeout turned that normal busy period into hard failures
            # on /model, /agent, /status. Keep connect fast-failing (a dead
            # container should error quickly) but give reads real headroom.
            timeout=httpx.Timeout(connect=10.0, read=90.0, write=30.0, pool=10.0),
        )
        self._locks: dict[str, asyncio.Lock] = {}
        # Held while a chat's conversation is looked up or created.
        self._creation_locks: dict[str, asyncio.Lock] = {}
        # Each chat's calls that its next /restart or /agent cancels.
        self._droppable: dict[str, weakref.WeakSet[asyncio.Task[str]]] = {}
        # The calls so cancelled, to tell them from ones a shutdown cancels.
        self._dropped: weakref.WeakSet[asyncio.Task[str]] = weakref.WeakSet()

    def _lock_for(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    async def _until_dropped(self, chat_key: str,
                             call: Coroutine[None, None, str]) -> str:
        """Return call's reply, or _DROPPED_REPLY if _drop() cancels it.

        A call that handles its own cancellation still gives its reply.
        Passes on what call raises, and asyncio.CancelledError when the
        caller itself is cancelled.
        """
        task = asyncio.create_task(call)
        self._droppable.setdefault(chat_key, weakref.WeakSet()).add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return _DROPPED_REPLY

    def _drop(self, chat_key: str) -> None:
        """Cancel the chat's waiting calls."""
        for task in self._droppable.get(chat_key, ()):
            self._dropped.add(task)
            task.cancel()

    async def _agent_profiles(self) -> dict:
        resp = await self._client.get("/api/agent-profiles")
        resp.raise_for_status()
        return resp.json()

    async def _active_agent_profile_id(self) -> str:
        data = await self._agent_profiles()
        profile_id = data.get("active_agent_profile_id")
        if not profile_id:
            raise RuntimeError("No active agent profile configured in agent-canvas")
        return profile_id

    async def _resolve_agent_profile_id(self, store: ConversationStore, chat_key: str) -> str:
        """This chat's /agent-chosen profile id, or the server default's."""
        name = store.get_agent_profile(chat_key)
        if name is None:
            return await self._active_agent_profile_id()
        data = await self._agent_profiles()
        for p in data.get("profiles", []):
            if p["name"] == name:
                return p["id"]
        # Chosen profile got deleted server-side since -- fall back rather
        # than fail the conversation outright.
        log.warning("chat=%s: stored agent profile '%s' no longer exists, using server default", chat_key, name)
        return await self._active_agent_profile_id()

    async def _create_conversation(self, store: ConversationStore, chat_key: str) -> str:
        resp = await self._client.post(
            "/api/conversations",
            json={
                "workspace": {"kind": "LocalWorkspace", "working_dir": OPENHANDS_WORKSPACE},
                "agent_profile_id": await self._resolve_agent_profile_id(store, chat_key),
            },
        )
        resp.raise_for_status()
        return resp.json()["id"]

    async def _conversation_is_valid(self, conversation_id: str) -> bool:
        resp = await self._client.get(f"/api/conversations/{conversation_id}")
        return resp.status_code == 200

    async def _ensure_conversation(self, store: ConversationStore, chat_key: str) -> str:
        """Return the chat's conversation, creating one if none is valid.

        Takes a lock of its own, as /model does not wait for the one ask()
        holds: two creations at once would leave the chat with only one.
        Raises httpx.HTTPError when OpenHands cannot check or create it.
        """
        async with self._creation_locks.setdefault(chat_key, asyncio.Lock()):
            conversation_id = store.get_conversation(chat_key)
            if (conversation_id is None
                    or not await self._conversation_is_valid(conversation_id)):
                conversation_id = await self._create_conversation(
                    store, chat_key)
                store.set_conversation(chat_key, conversation_id)
                log.info("chat=%s -> new conversation %s",
                         chat_key, conversation_id)
            return conversation_id

    async def _live_state(self, conversation_id: str) -> tuple[str | None, str | None]:
        """Best-effort (active_model, active_agent_profile_name) for a live
        conversation, read straight off its own record rather than guessed
        from usage-metrics keys (see status()'s comment for why that's
        unreliable)."""
        resp = await self._client.get(f"/api/conversations/{conversation_id}")
        if resp.status_code != 200:
            return None, None
        data = resp.json()
        model = data.get("agent", {}).get("llm", {}).get("model")
        agent_profile_name = None
        launched = data.get("launched_agent_profile")
        if launched:
            profiles = await self._agent_profiles()
            agent_profile_name = next(
                (p["name"] for p in profiles.get("profiles", []) if p["id"] == launched["agent_profile_id"]),
                launched["agent_profile_id"],
            )
        return model, agent_profile_name

    async def switch_model(self, store: ConversationStore, chat_key: str,
                           profile_name: str) -> str:
        """Run _switch_model() until the chat's next /restart or /agent."""
        return await self._until_dropped(
            chat_key, self._switch_model(store, chat_key, profile_name))

    async def _switch_model(self, store: ConversationStore, chat_key: str,
                            profile_name: str) -> str:
        """Switch chat_key's conversation to a named LLM profile (see /api/profiles).

        Deliberately does not take the per-chat lock ask() holds -- same
        reasoning as status()/restart(): switching model/agent is often
        exactly what someone reaches for to get *out* of a stuck or slow
        turn (e.g. one retrying against a rate-limited backend), so it must
        still work while ask() is holding that lock, not queue silently
        behind it (observed 2026-08-21: /model and /agent both sat waiting
        with zero feedback behind a turn stuck on a cooling-down provider).
        """
        conversation_id = await self._ensure_conversation(store, chat_key)
        resp = await self._client.post(
            f"/api/conversations/{conversation_id}/switch_profile",
            json={"profile_name": profile_name},
        )
        if resp.status_code == 404:
            return f"No such profile '{profile_name}'. Use /model to list available profiles."
        resp.raise_for_status()
        return f"Active model for this chat: {profile_name}"

    async def list_profiles(self, store: ConversationStore, chat_key: str) -> str:
        resp = await self._client.get("/api/profiles")
        resp.raise_for_status()
        data = resp.json()
        lines = [f"- {p['name']} ({p['model']})" for p in data.get("profiles", [])]
        server_default = data.get("active_profile")

        conversation_id = store.get_conversation(chat_key)
        active_model = (await self._live_state(conversation_id))[0] if conversation_id else None
        active_line = (
            f"Active model for this chat: {active_model}"
            if active_model
            else "No conversation yet for this chat -- your next message starts one on the active agent profile's default model."
        )

        header = f"Available profiles (server default: {server_default}):"
        return "\n".join([header, *lines, "", active_line, "Usage: /model <name>"])

    async def switch_agent(self, store: ConversationStore, chat_key: str, profile_name: str) -> str:
        """Switch chat_key to a named agent profile (see /api/agent-profiles).

        Unlike switch_model, this can't be applied to a live conversation --
        the agent/LLM/MCP setup is fixed at conversation creation
        (agent_profile_id). So this stops and forgets the current
        conversation (same as /restart) and remembers the choice; the next
        message launches a fresh conversation on the new profile.

        Deliberately does not take the per-chat lock ask() holds -- see the
        comment on switch_model for why: this needs to work as an escape
        hatch while a turn is stuck, not queue behind it.
        """
        data = await self._agent_profiles()
        match = next((p for p in data.get("profiles", []) if p["name"] == profile_name), None)
        if match is None:
            return f"No such agent profile '{profile_name}'. Use /agent to list available agent profiles."

        # With no await in between, so that the next message sees it all.
        self._drop(chat_key)
        store.set_agent_profile(chat_key, profile_name)
        old_conversation_id = store.pop_conversation(chat_key)
        reply = (f"Active agent for this chat: {profile_name} "
                 "(next message starts a fresh conversation on it)")
        if old_conversation_id:
            stopped = await self._stop_turn(old_conversation_id)
            reply += f"\n{_MCP_CALL_NOTE if stopped else _NOT_STOPPED_NOTE}"
        return reply

    async def list_agent_profiles(self, store: ConversationStore, chat_key: str) -> str:
        data = await self._agent_profiles()
        lines = [f"- {p['name']} (llm: {p['llm_profile_ref']})" for p in data.get("profiles", [])]
        active_id = data.get("active_agent_profile_id")
        server_default_name = next(
            (p["name"] for p in data.get("profiles", []) if p["id"] == active_id), active_id
        )

        conversation_id = store.get_conversation(chat_key)
        live_agent_name = (await self._live_state(conversation_id))[1] if conversation_id else None
        chosen = store.get_agent_profile(chat_key)
        active_name = live_agent_name or chosen or server_default_name

        header = f"Available agent profiles (server default: {server_default_name}):"
        active_line = f"Active agent for this chat: {active_name}"
        return "\n".join([header, *lines, "", active_line, "Usage: /agent <name>"])

    async def status(self, store: ConversationStore, chat_key: str) -> str:
        """Report this chat's conversation state without waiting on it.

        Deliberately does not take the per-chat lock (unlike ask)
        so it still answers while a slow/stuck ask() is holding that lock --
        that's the whole point of a status check.
        """
        conversation_id = store.get_conversation(chat_key)
        if conversation_id is None:
            return "No conversation yet for this chat -- send a message to start one."

        resp = await self._client.get(f"/api/conversations/{conversation_id}")
        if resp.status_code == 404:
            return "The stored conversation no longer exists -- it'll be recreated on your next message."
        resp.raise_for_status()
        data = resp.json()

        execution_status = data.get("execution_status", "unknown")
        model = data.get("agent", {}).get("llm", {}).get("model", "unknown")

        # stats.usage_to_metrics is keyed by the LLM profile's usage_id (e.g.
        # "gemini-cli-proxy"), not a fixed "default" -- match on model_name
        # instead of assuming a key, otherwise this silently returns {} (and
        # thus 0 tokens/no latency) for every profile except literally
        # "default". Confirmed live 2026-08-21: a gemini-cli-proxy
        # conversation's usage_to_metrics key was "gemini-cli-proxy".
        metrics_by_key = data.get("stats", {}).get("usage_to_metrics", {})
        metrics = next(
            (m for m in metrics_by_key.values() if m.get("model_name") == model),
            {},
        )
        prompt_tokens = metrics.get("accumulated_token_usage", {}).get("prompt_tokens", 0)
        latencies = metrics.get("response_latencies", [])
        last_latency = latencies[-1]["latency"] if latencies else None

        agent_profile_name = None
        launched = data.get("launched_agent_profile")
        if launched:
            profiles = await self._agent_profiles()
            agent_profile_name = next(
                (p["name"] for p in profiles.get("profiles", []) if p["id"] == launched["agent_profile_id"]),
                launched["agent_profile_id"],
            )

        lines = [
            f"status: {execution_status}",
            f"model: {model}",
            f"agent profile: {agent_profile_name or 'unknown'}",
            f"accumulated prompt tokens: {prompt_tokens:,}",
        ]
        if last_latency is not None:
            lines.append(f"last turn latency: {last_latency:.1f}s")
        if execution_status == "running":
            lines.append("still working -- use /restart if you want to abandon this and start fresh.")
        return "\n".join(lines)

    async def restart(self, store: ConversationStore, chat_key: str) -> str:
        """Stop and forget this chat's conversation; the next message starts a new one.

        Does not take the per-chat lock -- must work even while a stuck ask()
        is holding it, otherwise /restart could never interrupt a stuck run.
        Leaves this chat's /agent-chosen profile (if any) in place -- it's
        sticky across restarts, only /agent changes it.
        """
        self._drop(chat_key)
        conversation_id = store.pop_conversation(chat_key)
        if conversation_id is None:
            return "No conversation to restart -- your next message will start a fresh one anyway."
        if not await self._stop_turn(conversation_id):
            return f"{_NOT_STOPPED_NOTE} Your next message starts a fresh one."
        return ("Stopped and forgot this chat's conversation. Your next "
                f"message starts a fresh one. {_MCP_CALL_NOTE}")

    async def _stop_turn(self, conversation_id: str) -> bool:
        """Stop a running turn and its command; False if it may still run.

        OpenHands cannot take back a call it has sent to an MCP server:
        that may finish after True. So may a command that takes over the 5 s
        OpenHands waits for the turn to end.

        /goal/stop would leave the turn running; it ends /goal loops, which
        the bridge never starts and this may not stop. A 400 means OpenHands
        does not have the conversation.
        """
        try:
            response = await self._client.post(
                f"/api/conversations/{conversation_id}/interrupt")
            if response.status_code != 400:
                response.raise_for_status()
        except httpx.HTTPError:
            log.exception("Failed to stop conversation %s", conversation_id)
            return False
        return True

    async def _send_message(self, conversation_id: str, text: str) -> None:
        """Post `text` and start the turn, resending after an MCP timeout.

        A conversation's first message starts all its MCP servers, and
        OpenHands answers 500 if they take over 30 s (a limit it does not let
        us set), as when npx still has to download them. It fails before it
        stores the message, so resending cannot duplicate it, and each try
        goes on from what the last one downloaded.

        Raises httpx.HTTPStatusError when the last try times out too, or at
        once for any other error answer: the message may have been stored.
        An httpx.HTTPError from the request itself is passed on.

        Raises SendDroppedError when _drop() cancels it during the request,
        which goes on: only once it is answered can its turn be stopped.
        """
        url = f"/api/conversations/{conversation_id}/events"
        event = {
            "role": "user",
            "content": [{"type": "text", "text": text}],
            "run": True,
        }
        for attempt in range(_SEND_TRIES):
            if attempt:
                await asyncio.sleep(_RESEND_PAUSE_SECS)
            post = asyncio.create_task(self._client.post(url, json=event))
            try:
                response = await asyncio.shield(post)
            except asyncio.CancelledError:
                if asyncio.current_task() in self._dropped:
                    raise SendDroppedError(post, conversation_id) from None
                post.cancel()
                await asyncio.gather(post, return_exceptions=True)
                raise
            if (response.status_code != 500
                    or _MCP_TIMEOUT_TEXT not in response.text):
                break
            log.warning("MCP servers of %s started too slowly (try %d of %d)",
                        conversation_id, attempt + 1, _SEND_TRIES)
        response.raise_for_status()

    async def ask(self, store: ConversationStore, chat_key: str,
                  text: str) -> str:
        """Run _ask() until the chat's next /restart or /agent.

        Returns its reply, or _DROPPED_REPLY after such a command, once the
        turn of a message then being sent has stopped; _NOT_STOPPED_NOTE if
        that turn may still run. Passes on what _ask() raises, and
        asyncio.CancelledError when the caller itself is cancelled.
        """
        try:
            return await self._until_dropped(
                chat_key, self._ask(store, chat_key, text))
        except SendDroppedError as dropped:
            # Here _ask() no longer holds the lock the next message needs.
            await asyncio.gather(dropped.post, return_exceptions=True)
            stopped = await self._stop_turn(dropped.conversation_id)
            return _DROPPED_REPLY if stopped else _NOT_STOPPED_NOTE

    async def _ask(self, store: ConversationStore, chat_key: str,
                   text: str) -> str:
        """Send `text` into the conversation mapped to chat_key, wait for the reply."""
        async with self._lock_for(chat_key):
            conversation_id = await self._ensure_conversation(store, chat_key)

            await self._send_message(conversation_id, text)

            elapsed = 0.0
            while elapsed < POLL_TIMEOUT_SECS:
                await asyncio.sleep(POLL_INTERVAL_SECS)
                elapsed += POLL_INTERVAL_SECS
                try:
                    status_resp = await self._client.get(f"/api/conversations/{conversation_id}")
                    status_resp.raise_for_status()
                except httpx.TimeoutException:
                    # A status check timing out means the server is busy
                    # right now, not that the turn failed -- keep polling
                    # instead of blowing up the whole ask() over it.
                    continue
                status = status_resp.json().get("execution_status")
                if status in TERMINAL_STATUSES:
                    break
            else:
                return "(orchestrator is still running after the timeout -- check the agent-canvas UI)"

            if status in ("error", "stuck"):
                return f"(agent hit status={status}; check the agent-canvas UI for details)"

            final_resp = await self._client.get(f"/api/conversations/{conversation_id}/agent_final_response")
            final_resp.raise_for_status()
            return final_resp.json().get("response") or "(no response text -- check the agent-canvas UI)"


def _attach_pattern(root: Path) -> "re.Pattern[str]":
    """Paths under root, in the name alphabet office-mcp's files use, so
    Markdown around a path (**bold**, |cells|, `code`) is not taken in."""
    return re.compile(re.escape(str(root)) + r"/[A-Za-z0-9._/-]+")


def attachments(reply: str, max_bytes: int) -> tuple[list[Path], list[str]]:
    """Files under ATTACH_ROOT that a reply names, and notes on skipped ones.

    Paths are resolved, so ../ or a symlink cannot leave ATTACH_ROOT.
    A file over max_bytes (the platform's upload limit), or past the
    first _MAX_ATTACHMENTS, is left out with a note.
    """
    files: list[Path] = []
    notes: list[str] = []
    seen: set[Path] = set()
    over_cap = 0
    for match in _attach_pattern(ATTACH_ROOT).findall(reply):
        path = Path(match.rstrip(".")).resolve()
        inside = path.is_relative_to(ATTACH_ROOT) and path.is_file()
        if path in seen or not inside:
            continue
        seen.add(path)
        if path.stat().st_size > max_bytes:
            notes.append(f"({path.name} is too large to attach here)")
        elif len(files) < _MAX_ATTACHMENTS:
            files.append(path)
        else:
            over_cap += 1
    if over_cap:
        notes.append(f"({over_cap} more files not attached)")
    return files, notes


async def send_telegram_files(message, reply: str) -> None:
    """Attach the files a reply names; a failed one becomes a note.

    Images up to 10 MB go as photos; anything else, or a photo Telegram
    refuses (it also limits dimensions), is sent with reply_document.
    """
    from telegram.error import BadRequest

    files, notes = attachments(reply, _TELEGRAM_FILE_BYTES)
    for path in files:
        try:
            if (path.suffix.lower() in _PHOTO_SUFFIXES
                    and path.stat().st_size <= _TELEGRAM_PHOTO_BYTES):
                try:
                    with path.open("rb") as handle:
                        await message.reply_photo(handle, caption=path.name)
                    continue
                except BadRequest:
                    log.warning("Telegram refused photo %s", path.name)
            with path.open("rb") as handle:
                await message.reply_document(handle, filename=path.name)
        except Exception:
            log.exception("Telegram: attaching %s failed", path)
            notes.append(f"({path.name} could not be attached)")
    for note in notes:
        await message.reply_text(note)


async def send_discord_files(channel, reply: str) -> None:
    """Attach the files a reply names, one per message, so one refused
    upload does not lose the others; a failed one becomes a note."""
    import discord

    files, notes = attachments(reply, _DISCORD_FILE_BYTES)
    for path in files:
        try:
            await channel.send(file=discord.File(path))
        except Exception:
            log.exception("Discord: attaching %s failed", path)
            notes.append(f"({path.name} could not be attached)")
    for note in notes:
        await channel.send(note)


def chunk(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


async def _safe_call(coro, log_prefix: str, label: str) -> str:
    """Run a command coroutine, distinguishing "OpenHands is busy" from an
    actual failure -- see the timeout comment on OpenHandsClient's httpx
    client for why the former is common and not a real error."""
    try:
        return await coro
    except httpx.TimeoutException:
        log.warning("%s: OpenHands didn't respond in time (likely still busy with a previous turn)", log_prefix)
        return f"({label} call timed out -- OpenHands looks busy with a previous turn, try again in a moment)"
    except Exception:
        log.exception("%s failed", log_prefix)
        return f"({label} call failed -- see chat-bridge logs)"


async def ask_while_typing(client: OpenHandsClient, store: ConversationStore,
                           chat_key: str, text: str,
                           typing: Coroutine[None, None, object]) -> str:
    """Return ask()'s reply, or _safe_call()'s note; typing runs meanwhile.

    typing must not be awaited first: a /restart that came during it would
    not find this message, which would then run in the next conversation.
    """
    indicator = asyncio.create_task(typing)
    try:
        return await _safe_call(client.ask(store, chat_key, text),
                                f"{chat_key}: orchestrator", "orchestrator")
    finally:
        indicator.cancel()
        [error] = await asyncio.gather(indicator, return_exceptions=True)
        if isinstance(error, Exception):
            log.warning("%s: typing indicator failed: %r", chat_key, error)


async def handle_model_command(client: OpenHandsClient, store: ConversationStore, chat_key: str, arg: str) -> str:
    """`/model` with no argument lists profiles; `/model <name>` switches this chat to it."""
    arg = arg.strip()
    if not arg:
        return await client.list_profiles(store, chat_key)
    return await client.switch_model(store, chat_key, arg)


async def handle_agent_command(client: OpenHandsClient, store: ConversationStore, chat_key: str, arg: str) -> str:
    """`/agent` with no argument lists agent profiles; `/agent <name>` switches this chat to it."""
    arg = arg.strip()
    if not arg:
        return await client.list_agent_profiles(store, chat_key)
    return await client.switch_agent(store, chat_key, arg)


async def run_telegram(client: OpenHandsClient, store: ConversationStore):
    from telegram import Update
    from telegram.constants import ChatAction
    from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

    def _allowed(chat_id: int) -> bool:
        if TELEGRAM_ALLOWED_CHAT_IDS and chat_id not in TELEGRAM_ALLOWED_CHAT_IDS:
            log.warning("Telegram: dropping message from unlisted chat_id=%s", chat_id)
            return False
        return True

    async def on_model(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat = update.effective_chat
        message = update.effective_message
        if chat is None or message is None or not _allowed(chat.id):
            return
        arg = " ".join(context.args) if context.args else ""
        reply = await _safe_call(
            handle_model_command(client, store, f"telegram:{chat.id}", arg),
            "Telegram: /model", "/model",
        )
        await message.reply_text(reply)

    async def on_agent(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat = update.effective_chat
        message = update.effective_message
        if chat is None or message is None or not _allowed(chat.id):
            return
        arg = " ".join(context.args) if context.args else ""
        reply = await _safe_call(
            handle_agent_command(client, store, f"telegram:{chat.id}", arg),
            "Telegram: /agent", "/agent",
        )
        await message.reply_text(reply)

    async def on_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat = update.effective_chat
        message = update.effective_message
        if chat is None or message is None or not _allowed(chat.id):
            return
        reply = await _safe_call(
            client.status(store, f"telegram:{chat.id}"),
            "Telegram: /status", "/status",
        )
        await message.reply_text(reply)

    async def on_restart(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat = update.effective_chat
        message = update.effective_message
        if chat is None or message is None or not _allowed(chat.id):
            return
        reply = await _safe_call(
            client.restart(store, f"telegram:{chat.id}"),
            "Telegram: /restart", "/restart",
        )
        await message.reply_text(reply)

    async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat = update.effective_chat
        message = update.effective_message
        if chat is None or message is None or not message.text or not _allowed(chat.id):
            return

        reply = await ask_while_typing(
            client, store, f"telegram:{chat.id}", message.text,
            context.bot.send_chat_action(
                chat_id=chat.id, action=ChatAction.TYPING))

        for part in chunk(reply, 4000):
            await message.reply_text(part)
        await send_telegram_files(message, reply)

    # concurrent_updates: PTB's default (SimpleUpdateProcessor,
    # max_concurrent_updates=1) processes updates strictly one at a time, so
    # /status or /restart sent while on_message is still awaiting a slow
    # ask() would sit queued behind it and never run -- defeating the point
    # of a status check. status()/restart() skip OpenHandsClient's own
    # per-chat lock for the same reason; this is the other half of that fix.
    # Every message still waiting for its reply counts, in all chats, so the
    # limit is far above what people send while waiting.
    app = (ApplicationBuilder().token(TELEGRAM_BOT_TOKEN)
           .concurrent_updates(_TELEGRAM_UPDATES).build())
    app.add_handler(CommandHandler("model", on_model))
    app.add_handler(CommandHandler("agent", on_agent))
    app.add_handler(CommandHandler("status", on_status))
    app.add_handler(CommandHandler("restart", on_restart))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))

    async with app:
        await app.start()
        await app.updater.start_polling()
        log.info("Telegram bridge running (allowed chats: %s)", TELEGRAM_ALLOWED_CHAT_IDS or "ANY -- unset!")
        try:
            await asyncio.Event().wait()
        finally:
            await app.updater.stop()
            await app.stop()


async def run_discord(client: OpenHandsClient, store: ConversationStore):
    import discord

    intents = discord.Intents.default()
    intents.message_content = True
    dc = discord.Client(intents=intents)

    @dc.event
    async def on_ready():
        log.info(
            "Discord bridge running as %s (allowed channels: %s)",
            dc.user,
            DISCORD_ALLOWED_CHANNEL_IDS or "ANY -- unset!",
        )

    @dc.event
    async def on_message(message: "discord.Message"):
        # Any bot, not just this one: Hermes shares #general, and answering
        # its posts makes the two bots reply to each other.
        if message.author.bot:
            return
        if DISCORD_ALLOWED_CHANNEL_IDS and message.channel.id not in DISCORD_ALLOWED_CHANNEL_IDS:
            log.warning("Discord: dropping message from unlisted channel_id=%s", message.channel.id)
            return
        if not message.content:
            return

        if message.content.startswith("/model"):
            arg = message.content[len("/model"):].strip()
            reply = await _safe_call(
                handle_model_command(client, store, f"discord:{message.channel.id}", arg),
                "Discord: /model", "/model",
            )
            for part in chunk(reply, 1900):
                await message.channel.send(part)
            return

        if message.content.startswith("/agent"):
            arg = message.content[len("/agent"):].strip()
            reply = await _safe_call(
                handle_agent_command(client, store, f"discord:{message.channel.id}", arg),
                "Discord: /agent", "/agent",
            )
            for part in chunk(reply, 1900):
                await message.channel.send(part)
            return

        if message.content.startswith("/status"):
            reply = await _safe_call(
                client.status(store, f"discord:{message.channel.id}"),
                "Discord: /status", "/status",
            )
            for part in chunk(reply, 1900):
                await message.channel.send(part)
            return

        if message.content.startswith("/restart"):
            reply = await _safe_call(
                client.restart(store, f"discord:{message.channel.id}"),
                "Discord: /restart", "/restart",
            )
            for part in chunk(reply, 1900):
                await message.channel.send(part)
            return

        async def keep_typing():
            async with message.channel.typing():
                await asyncio.Event().wait()

        reply = await ask_while_typing(
            client, store, f"discord:{message.channel.id}", message.content,
            keep_typing())

        for part in chunk(reply, 1900):
            await message.channel.send(part)
        await send_discord_files(message.channel, reply)

    await dc.start(DISCORD_BOT_TOKEN)


async def main():
    if not TELEGRAM_BOT_TOKEN and not DISCORD_BOT_TOKEN:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN and/or DISCORD_BOT_TOKEN")

    client = OpenHandsClient()
    store = ConversationStore(STATE_FILE)

    tasks = []
    if TELEGRAM_BOT_TOKEN:
        if not TELEGRAM_ALLOWED_CHAT_IDS:
            log.warning("TELEGRAM_ALLOWED_CHAT_IDS is empty -- ANYONE who messages this bot can drive the orchestrator")
        tasks.append(run_telegram(client, store))
    if DISCORD_BOT_TOKEN:
        if not DISCORD_ALLOWED_CHANNEL_IDS:
            log.warning("DISCORD_ALLOWED_CHANNEL_IDS is empty -- ANYONE in any server with this bot can drive the orchestrator")
        tasks.append(run_discord(client, store))

    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
