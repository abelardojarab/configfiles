"""Tests of chat commands that come while a message is handled; no OpenHands.

Run inside the image, which has its dependencies (from stack/):
  docker run --rm --entrypoint python -v "$PWD/chat-bridge:/app" -w /app \
      stack-chat-bridge -m unittest test_stop
"""

import asyncio
import functools
import pathlib
import tempfile
import unittest
from unittest import mock

import httpx

import bridge

_STATUS = "GET /api/conversations/c1"
_CREATE = "POST /api/conversations"
_EVENTS = "POST /api/conversations/c1/events"
_SWITCH = "POST /api/conversations/c1/switch_profile"
_INTERRUPT = "POST /api/conversations/c1/interrupt"
_BEGUN = "turn begun"
_REAL_SLEEP = asyncio.sleep  # one test replaces asyncio.sleep


class StopTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = bridge.ConversationStore(
            pathlib.Path(directory.name) / "conversations.json")
        self.store.set_conversation("chat", "c1")
        self.requests = []
        self.answers = {}
        self.restart_during = None
        self.restarting = None
        # So that a bridge that misses the drop fails instead of polling on.
        for name, seconds in (("POLL_INTERVAL_SECS", 0.01),
                              ("POLL_TIMEOUT_SECS", 0.05),
                              ("_RESEND_PAUSE_SECS", 0.01)):
            patcher = mock.patch.object(bridge, name, seconds)
            patcher.start()
            self.addCleanup(patcher.stop)
        http = httpx.AsyncClient(base_url="http://openhands",
                                 transport=httpx.MockTransport(self.answer))
        with mock.patch.object(bridge, "load_api_key", return_value="k"), \
                mock.patch.object(httpx, "AsyncClient", return_value=http):
            self.client = bridge.OpenHandsClient()

    async def answer(self, request):
        """Record the request; 200 unless self.answers says otherwise.

        Runs restart() during the request self.restart_during names.
        A None status raises httpx.ReadTimeout.
        """
        name = f"{request.method} {request.url.path}"
        self.requests.append(name)
        await _REAL_SLEEP(0)  # as any real request, lets other calls run
        if name == self.restart_during:
            self.restart_during = None
            await self.restart()
        status, text = self.answers.get(name, (200, ""))
        if name == _EVENTS:
            self.requests.append(_BEGUN)
        if status is None:
            raise httpx.ReadTimeout(text)
        return httpx.Response(status, json={
            "exception": text, "execution_status": "finished", "id": "c1",
            "active_agent_profile_id": "p1",
            "profiles": [{"name": "ops", "id": "p1"}]})

    async def restart(self, _seconds=None):
        """Run /restart in a task that its own drop does not cancel."""
        self.restarting = asyncio.create_task(
            self.client.restart(self.store, "chat"))
        await asyncio.shield(self.restarting)

    async def ask(self):
        return await self.settle(self.client.ask(self.store, "chat", "hi"))

    async def settle(self, call):
        """Return the call's result once any /restart it met has ended."""
        result = await call
        if self.restarting:
            await self.restarting
        return result

    async def test_restart_during_any_request_drops_the_message(self):
        final = f"{_STATUS}/agent_final_response"
        for request, sent in ((_STATUS, 0), (_EVENTS, 1), (final, 1)):
            with self.subTest(request):
                self.requests.clear()
                self.store.set_conversation("chat", "c1")
                self.restart_during = request
                self.assertIn("dropped", await self.ask())
                self.assertEqual(self.requests.count(_EVENTS), sent)

    async def test_restart_during_the_pause_before_a_resend_prevents_it(self):
        self.answers[_EVENTS] = (500, "MCP tool listing timed out")
        with mock.patch.object(asyncio, "sleep", self.restart):
            self.assertIn("dropped", await self.ask())
        self.assertEqual(self.requests.count(_EVENTS), 1)

    async def test_restart_drops_queued_messages_but_not_later_ones(self):
        self.restart_during = _EVENTS
        replies = await asyncio.gather(self.ask(), self.ask())
        self.assertEqual(self.requests.count(_EVENTS), 1)
        replies.append(await self.ask())
        self.assertEqual(["dropped" in reply for reply in replies],
                         [True, True, False])

    async def test_conversation_created_during_restart_is_not_kept(self):
        self.store.pop_conversation("chat")
        self.restart_during = _CREATE
        self.assertIn("dropped", await self.ask())
        self.assertIsNone(self.store.get_conversation("chat"))

    async def test_restart_drops_a_model_switch(self):
        self.restart_during = _SWITCH
        self.assertIn("dropped", await self.settle(
            self.client.switch_model(self.store, "chat", "fast")))

    async def test_agent_switch_drops_the_message(self):
        async def switch(_seconds):
            self.restarting = asyncio.create_task(
                self.client.switch_agent(self.store, "chat", "ops"))
            await asyncio.shield(self.restarting)

        with mock.patch.object(asyncio, "sleep", switch):
            self.assertIn("dropped", await self.ask())

    async def test_shutdown_during_a_send_is_not_taken_for_a_drop(self):
        self.restart_during = _EVENTS
        slowly = functools.partial(_REAL_SLEEP, 0.01)
        with mock.patch.object(self, "restart", slowly):
            asking = asyncio.create_task(self.ask())
            while _EVENTS not in self.requests and not asking.done():
                await asyncio.sleep(0)
            asking.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asking
            await asyncio.sleep(0.03)
        self.assertEqual(self.requests, [_STATUS, _EVENTS])

    async def test_restart_interrupts_the_turn(self):
        reply = await self.client.restart(self.store, "chat")
        self.assertIn("Stopped", reply)
        self.assertIn("MCP server may still finish", reply)
        self.assertEqual(self.requests, [_INTERRUPT])

    async def test_restart_says_when_it_could_not_stop_the_turn(self):
        self.answers[_INTERRUPT] = (500, "")
        self.assertIn("Could not stop",
                      await self.client.restart(self.store, "chat"))

    async def test_conversation_openhands_lost_counts_as_stopped(self):
        self.answers[_INTERRUPT] = (400, "")
        self.assertIn("Stopped",
                      await self.client.restart(self.store, "chat"))

    async def test_agent_switch_stops_the_turn_or_says_it_could_not(self):
        for status, note in ((200, "MCP server may still finish"),
                             (500, "Could not stop")):
            self.store.set_conversation("chat", "c1")
            self.answers[_INTERRUPT] = (status, "")
            self.assertIn(note, await self.client.switch_agent(
                self.store, "chat", "ops"))
        self.assertEqual(self.requests.count(_INTERRUPT), 2)

    # /restart finds no turn to stop yet; the one that then begins must stop.
    async def test_turn_that_begins_after_restart_is_stopped(self):
        for answer in ((200, ""), (None, "timed out")):
            self.requests.clear()
            self.store.set_conversation("chat", "c1")
            self.restart_during = _EVENTS
            self.answers[_EVENTS] = answer
            self.assertIn("dropped", await self.ask())
            self.assertEqual(self.requests, [
                _STATUS, _EVENTS, _INTERRUPT, _BEGUN, _INTERRUPT])

    async def test_next_message_does_not_wait_for_the_dropped_send(self):
        restart = self.restart
        next_replies = []

        async def restart_and_send_the_next():
            await restart()
            next_replies.append(
                await self.client.ask(self.store, "chat", "next"))

        self.restart_during = _EVENTS
        with mock.patch.object(self, "restart", restart_and_send_the_next):
            self.assertIn("dropped", await asyncio.wait_for(self.ask(), 1))
        self.assertEqual(len(next_replies), 1)
        self.assertIn("no response text", next_replies[0])

    async def test_ask_says_when_it_could_not_stop_the_turn(self):
        self.restart_during = _EVENTS
        self.answers[_INTERRUPT] = (500, "")
        self.assertIn("Could not stop", await self.ask())

    async def test_message_and_model_switch_share_a_new_conversation(self):
        self.store.pop_conversation("chat")
        await asyncio.gather(
            self.ask(), self.client.switch_model(self.store, "chat", "fast"))
        for request in (_CREATE, _EVENTS, _SWITCH):
            self.assertEqual(self.requests.count(request), 1)

    async def test_restart_during_the_typing_indicator_drops_the_message(self):
        self.assertIn("dropped", await self.settle(bridge.ask_while_typing(
            self.client, self.store, "chat", "hi", self.restart())))
        self.assertNotIn(_EVENTS, self.requests)

    async def test_typing_indicator_ends_with_the_reply_and_no_warning(self):
        ended = asyncio.Event()

        async def typing():
            try:
                await asyncio.Event().wait()
            finally:
                ended.set()

        with self.assertNoLogs("chat-bridge", "WARNING"):
            await asyncio.wait_for(bridge.ask_while_typing(
                self.client, self.store, "chat", "hi", typing()), 1)
        self.assertTrue(ended.is_set())

    async def test_failed_typing_indicator_is_logged_and_keeps_the_reply(self):
        with self.assertLogs("chat-bridge", "WARNING"):
            reply = await bridge.ask_while_typing(
                self.client, self.store, "chat", "hi",
                mock.AsyncMock(side_effect=OSError)())
        self.assertIn("no response text", reply)

    async def test_waiting_telegram_messages_leave_room_for_restart(self):
        with mock.patch("telegram.ext.ApplicationBuilder.build",
                        side_effect=InterruptedError), \
                mock.patch.object(bridge, "TELEGRAM_BOT_TOKEN", "0:test"), \
                mock.patch("telegram.ext.ApplicationBuilder.concurrent_updates",
                           autospec=True,
                           side_effect=lambda builder, _: builder) as limit:
            with self.assertRaises(InterruptedError):
                await bridge.run_telegram(self.client, self.store)
        self.assertGreater(limit.call_args.args[1], 100)


if __name__ == "__main__":
    unittest.main()
