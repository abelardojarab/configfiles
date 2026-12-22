"""Tests for how chat-bridge sends a message; no OpenHands needed.

Run inside the image, which has its dependencies (from stack/):
  docker run --rm --entrypoint python -v "$PWD/chat-bridge:/app" -w /app \
      stack-chat-bridge -m unittest test_send
"""

import asyncio
import unittest
from unittest import mock

import httpx

import bridge

MCP_TIMEOUT = (500, {"detail": "Internal Server Error", "exception":
                     "MCP tool listing timed out after 30 seconds."})
OTHER_ERROR = (500, {"detail": "Internal Server Error", "exception": "boom"})
SENT = (200, {"success": True})


class SendMessageTest(unittest.TestCase):
    def ask(self, *answers):
        """Ask "hi" when sends get these answers: (sends, pauses, error).

        Checks the reply and returns error None on success; an
        HTTPStatusError is returned, any other passes. No poll waits in pauses.
        """
        poll_wait = 0.5
        sends = []
        left = iter(answers)

        def answer(request):
            if request.method == "GET":
                return httpx.Response(
                    200, json={"execution_status": "finished",
                               "response": "hello"})
            sends.append(request)
            status, body = next(left)
            return httpx.Response(status, json=body)

        http = httpx.AsyncClient(base_url="http://openhands",
                                 transport=httpx.MockTransport(answer))
        store = mock.Mock()
        store.get_conversation.return_value = "c1"
        error = None
        with mock.patch.object(bridge, "load_api_key", return_value="k"), \
                mock.patch.object(httpx, "AsyncClient", return_value=http), \
                mock.patch.object(bridge, "POLL_INTERVAL_SECS", poll_wait), \
                mock.patch.object(asyncio, "sleep", mock.AsyncMock()) as sleep:
            try:
                reply = asyncio.run(
                    bridge.OpenHandsClient().ask(store, "telegram:1", "hi"))
                self.assertEqual(reply, "hello")
            except httpx.HTTPStatusError as raised:
                error = raised
        waits = [call.args[0] for call in sleep.await_args_list]
        return sends, [wait for wait in waits if wait != poll_wait], error

    def test_message_is_resent_until_the_mcp_servers_start(self):
        sends, pauses, error = self.ask(MCP_TIMEOUT, MCP_TIMEOUT, SENT)
        self.assertIsNone(error)
        self.assertEqual(len(sends), 3)
        self.assertEqual(sends[2].url.path, "/api/conversations/c1/events")
        self.assertEqual(sends[2].content, sends[0].content)
        self.assertIn(b"hi", sends[0].content)
        self.assertEqual(pauses, [2.0, 2.0])

    def test_gives_up_after_the_last_try(self):
        sends, pauses, error = self.ask(*[MCP_TIMEOUT] * 4)
        self.assertEqual(len(sends), 4)
        self.assertEqual(pauses, [2.0, 2.0, 2.0])
        self.assertIsNotNone(error)

    # The message may have been stored, so a resend could run it twice.
    def test_another_error_is_not_resent(self):
        sends, pauses, error = self.ask(OTHER_ERROR)
        self.assertEqual((len(sends), pauses), (1, []))
        self.assertIsNotNone(error)

    # A stored message may quote the timeout, as when a user asks about it.
    def test_success_quoting_the_timeout_is_not_resent(self):
        sends, pauses, error = self.ask(
            (200, {"text": "MCP tool listing timed out"}))
        self.assertEqual((len(sends), pauses), (1, []))
        self.assertIsNone(error)


if __name__ == "__main__":
    unittest.main()
