"""Tests for chat-bridge's attachments; no OpenHands, Telegram or Discord.

Run inside the image, which has its dependencies (from stack/):
  docker run --rm --entrypoint python -v "$PWD/chat-bridge:/app" -w /app \
      stack-chat-bridge -m unittest test_attachments
"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bridge
from telegram.error import BadRequest


class AttachmentsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "agent-files"
        self.root.mkdir()
        for name in ("a.pdf", "b.jpg", "c.docx", "d.md", "e.html", "f.png"):
            (self.root / name).write_bytes(b"x")
        (self.root / "big.jpg").write_bytes(b"x" * 100)
        (self.root.parent / "secret.txt").write_bytes(b"no")
        patcher = mock.patch.object(bridge, "ATTACH_ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_named_file_is_attached_once(self):
        reply = f"Saved: {self.root}/a.pdf\nAgain ({self.root}/a.pdf)."
        self.assertEqual(bridge.attachments(reply, 1000),
                         ([self.root / "a.pdf"], []))

    def test_markdown_and_sentence_end_around_paths(self):
        reply = (f"**{self.root}/a.pdf** |{self.root}/b.jpg| "
                 f"`{self.root}/c.docx` Saved {self.root}/d.md.")
        files, _ = bridge.attachments(reply, 1000)
        self.assertEqual([path.name for path in files],
                         ["a.pdf", "b.jpg", "c.docx", "d.md"])

    def test_paths_leaving_the_root_are_ignored(self):
        reply = (f"{self.root}/../secret.txt {self.root}/missing.pdf "
                 "/etc/passwd")
        self.assertEqual(bridge.attachments(reply, 1000), ([], []))

    def test_oversized_file_gets_one_note(self):
        reply = f"{self.root}/big.jpg and {self.root}/big.jpg"
        self.assertEqual(bridge.attachments(reply, 10),
                         ([], ["(big.jpg is too large to attach here)"]))

    def test_files_past_the_cap_get_a_note(self):
        names = ("a.pdf", "b.jpg", "c.docx", "d.md", "e.html", "f.png")
        reply = " ".join(f"{self.root}/{name}" for name in names)
        files, notes = bridge.attachments(reply, 1000)
        self.assertEqual(len(files), 5)
        self.assertEqual(notes, ["(1 more files not attached)"])

    def test_telegram_refused_photo_goes_as_document(self):
        message = mock.AsyncMock()
        message.reply_photo.side_effect = BadRequest("photo dimensions")
        asyncio.run(bridge.send_telegram_files(
            message, f"{self.root}/b.jpg"))
        message.reply_document.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    def test_one_failed_upload_does_not_lose_the_rest(self):
        message = mock.AsyncMock()
        message.reply_document.side_effect = [OSError("timeout"), None]
        asyncio.run(bridge.send_telegram_files(
            message, f"{self.root}/a.pdf {self.root}/c.docx"))
        self.assertEqual(message.reply_document.await_count, 2)
        message.reply_text.assert_awaited_once_with(
            "(a.pdf could not be attached)")

    def test_telegram_photo_over_10_mb_goes_as_document(self):
        message = mock.AsyncMock()
        with mock.patch.object(bridge, "_TELEGRAM_PHOTO_BYTES", 10):
            asyncio.run(bridge.send_telegram_files(
                message, f"{self.root}/big.jpg"))
        message.reply_photo.assert_not_awaited()
        message.reply_document.assert_awaited_once()

    def test_discord_failed_upload_does_not_lose_the_rest(self):
        channel = mock.AsyncMock()
        channel.send.side_effect = [OSError("refused"), None, None]
        asyncio.run(bridge.send_discord_files(
            channel, f"{self.root}/a.pdf {self.root}/c.docx"))
        sent = [call.kwargs.get("file") for call in
                channel.send.await_args_list]
        self.assertEqual(sent[1].filename, "c.docx")
        self.assertEqual(channel.send.await_args_list[2].args,
                         ("(a.pdf could not be attached)",))


if __name__ == "__main__":
    unittest.main()
