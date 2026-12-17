"""Tests for mail-mcp: input checks, the commands run and their results.

Run from stack/mail-mcp:
  uv run --no-project --python 3.12 --with mcp==2.3.0 \
      python -m unittest test_server
"""

# The tests check the module's private helpers and limits directly.
# pylint: disable=protected-access

import email
import email.policy
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)
from starlette import testclient

import server


def _part(kind, content, **extra):
    return {"content-type": kind, "content": content, **extra}


def _message(message_id, subject, body):
    return {"id": message_id, "body": body,
            "headers": {"From": "Ana <ana@example.com>",
                        "Subject": subject, "Date": "Mon, 1 Dec 2026"}}


class MailTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.maildir = pathlib.Path(scratch.name)
        self.outputs = {}
        self.calls = []
        patcher = mock.patch.object(server.subprocess, "run",
                                    side_effect=self.fake_run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_run(self, argv, **kwargs):
        """Answer notmuch config from fixed values, the rest from outputs."""
        self.calls.append((argv, kwargs.get("input")))
        config = {"user.name": "Abe J", "user.primary_email": "abe@gmail.com",
                  "database.path": str(self.maildir)}
        if argv[:3] == ["notmuch", "config", "get"]:
            return subprocess.CompletedProcess(argv, 0, config[argv[3]], "")
        result = self.outputs.get(tuple(argv[:3]),
                                  self.outputs.get(argv[0], (0, "")))
        if isinstance(result, Exception):
            raise result
        code, stdout, stderr = (*result, "boom")[:3]
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    def sent(self):
        """Return the one message piped to sendmail, parsed."""
        piped = [stdin for argv, stdin in self.calls
                 if argv[0] == "/usr/sbin/sendmail"]
        self.assertEqual(len(piped), 1)
        return email.message_from_string(piped[0], policy=email.policy.default)

    # Each bad input fails before anything is sent.
    def test_bad_message_input_is_rejected_before_sendmail_runs(self):
        cases = (
            ([], "hi", None),
            (["not an address"], "hi", None),
            (["user@"], "hi", None),
            ([""], "hi", None),
            (["@example.com"], "hi", None),
            (["a@b.com, invalid"], "hi", None),
            (["bo@example.com"], "  ", None),
            (["bo@example.com"], "hi\nBcc: x@example.com", None),
            (["bo@example.com"], "hi", "no-at-sign"),
            (["bo@example.com"], "hi", "<a@b>"),
        )
        for to, subject, reply in cases:
            with (self.subTest(to=to, subject=subject, reply=reply),
                  self.assertRaises(ToolError)):
                server.send_mail(to, subject, "body", in_reply_to=reply)
        with self.assertRaisesRegex(ToolError, "cc"):
            server.send_mail(["bo@example.com"], "hi", "body", cc=["nope"])
        self.assertFalse([argv for argv, _ in self.calls
                          if argv[0] != "notmuch"])

    # The sender comes from notmuch's config; a reply carries its parent.
    def test_send_pipes_a_threaded_reply_from_the_notmuch_user(self):
        result = server.send_mail(["Bo <bo@example.com>"], "Re: plan",
                                  "See you.", cc=["cy@example.com"],
                                  in_reply_to="m1@example.com")
        message = self.sent()
        self.assertEqual(message["From"], "Abe J <abe@gmail.com>")
        self.assertEqual(message["To"], "Bo <bo@example.com>")
        self.assertEqual(message["Cc"], "cy@example.com")
        self.assertEqual(message["In-Reply-To"], "<m1@example.com>")
        self.assertEqual(message["References"], "<m1@example.com>")
        self.assertTrue(message["Message-ID"].endswith("@gmail.com>"))
        self.assertEqual(message.get_content().strip(), "See you.")
        self.assertIn(message["Message-ID"], result)
        commands = [argv for argv, _ in self.calls
                    if argv[0] == "/usr/sbin/sendmail"]
        self.assertEqual(commands, [["/usr/sbin/sendmail", "-oi", "-t"]])

    def test_send_raises_when_sendmail_fails(self):
        self.outputs["/usr/sbin/sendmail"] = (75, "")
        with self.assertRaisesRegex(ToolError, "exit 75"):
            server.send_mail(["bo@example.com"], "hi", "body")

    # The draft lands in Drafts/cur marked draft and seen; nothing is sent.
    def test_draft_is_saved_to_the_drafts_maildir(self):
        drafts = self.maildir / server._DRAFTS
        for subdir in ("cur", "new", "tmp"):
            (drafts / subdir).mkdir(parents=True)
        result = server.draft_mail(["bo@example.com"], "plan", "Draft.")
        files = list((drafts / "cur").iterdir())
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].name.endswith(":2,DS"))
        saved = email.message_from_bytes(files[0].read_bytes(),
                                         policy=email.policy.default)
        self.assertEqual(saved["Subject"], "plan")
        self.assertIn(saved["Message-ID"], result)
        self.assertFalse([argv for argv, _ in self.calls
                          if argv[0] != "notmuch"])

    def test_draft_without_a_drafts_folder_raises(self):
        with self.assertRaisesRegex(ToolError, "no drafts folder"):
            server.draft_mail(["bo@example.com"], "plan", "Draft.")

    def test_unset_notmuch_config_raises(self):
        with mock.patch.object(server, "_run", return_value="\n"), \
                self.assertRaisesRegex(ToolError, "user.name is not set"):
            server._config("user.name")

    # A command that says nothing on stderr reports its stdout.
    def test_failure_without_stderr_reports_stdout(self):
        self.outputs["notmuch"] = (1, "bad query", "")
        with self.assertRaisesRegex(ToolError, "exit 1\\): bad query"):
            server.search_mail("x")

    def test_search_checks_input_and_formats_threads(self):
        for query, limit in (("", 5), ("x", 0), ("x", 101)):
            with self.subTest(query=query, limit=limit), \
                    self.assertRaises(ToolError):
                server.search_mail(query, limit)
        self.assertEqual(self.calls, [])
        self.outputs["notmuch"] = (0, json.dumps([{
            "thread": "00ab", "date_relative": "today", "matched": 1,
            "total": 3, "authors": "Ana", "subject": "Plan",
            "tags": ["unread"]}]))
        line = server.search_mail("-from:x", 7)
        self.assertEqual(line, "00ab  today  [1/3]  Ana  | Plan  (unread)")
        # After "--", a query starting with "-" is not read as an option.
        self.assertEqual(self.calls[-1][0][-4:],
                         ["--limit=7", "--sort=newest-first", "--",
                          "-from:x"])
        for limit in (1, server._MAX_RESULTS):
            server.search_mail("x", limit)
            self.assertIn(f"--limit={limit}", self.calls[-1][0])
        self.outputs["notmuch"] = (0, "[]")
        self.assertEqual(server.search_mail("x"), "No threads match.")

    def test_search_raises_when_notmuch_rejects_the_query(self):
        self.outputs["notmuch"] = (1, "")
        with self.assertRaisesRegex(ToolError, "notmuch failed"):
            server.search_mail("date:bogus..")

    def test_search_raises_when_notmuch_times_out(self):
        self.outputs["notmuch"] = subprocess.TimeoutExpired("notmuch", 1)
        with self.assertRaisesRegex(ToolError, "notmuch took over 120s"):
            server.search_mail("x")

    # Replies follow their parent; HTML is used only without plain text.
    def test_read_thread_shows_messages_in_reply_order(self):
        first = _message("m1@x", "Plan", [_part("multipart/mixed", [
            _part("text/plain", "Plain wins."),
            _part("text/html", "<p>not shown</p>"),
            _part("application/pdf", None, filename="plan.pdf")])])
        reply = _message("m2@x", "Re: Plan", [_part(
            "text/html", "<style>p{}</style><p>Hi</p><p>there</p>")])
        self.outputs["notmuch"] = (0, json.dumps(
            [[[first, [[reply, []]]]]]))
        text = server.read_thread("00ab")
        self.assertLess(text.index("Message-ID: m1@x"),
                        text.index("Message-ID: m2@x"))
        self.assertIn("Attachments: plan.pdf", text)
        self.assertIn("Plain wins.", text)
        self.assertNotIn("not shown", text)
        self.assertIn("Hi\nthere", text)
        self.assertNotIn("p{}", text)
        # Headers the message lacks (To, Cc) are left out, not empty.
        self.assertIn("Date: Mon, 1 Dec 2026", text)
        self.assertNotIn("To:", text)
        self.assertEqual(text.count("Attachments:"), 1)

    # Blank plain text falls back to HTML; a forwarded message is read.
    def test_read_thread_reads_html_and_forwarded_messages(self):
        blank = _message("m1@x", "Fwd", [_part("multipart/mixed", [
            _part("text/plain", "  \n"),
            _part("text/html", "</style>After a stray tag"),
            _part("message/rfc822", [{
                "headers": {"Subject": "inner"},
                "body": [_part("text/html", "<p>Forwarded text</p>")]}])])])
        self.outputs["notmuch"] = (0, json.dumps([[[blank, []]]]))
        text = server.read_thread("00ab")
        self.assertIn("After a stray tag", text)
        self.assertIn("Forwarded text", text)
        self.assertEqual(self.calls[-1][0][-2:], ["--", "thread:00ab"])

    def test_read_thread_cuts_long_bodies_and_rejects_bad_ids(self):
        long_body = [_part("text/plain", "x" * (server._MAX_BODY + 5))]
        self.outputs["notmuch"] = (0, json.dumps(
            [[[_message("m1@x", "Long", long_body), []]]]))
        self.assertIn("... (body cut)", server.read_thread("00ab"))
        with mock.patch.object(server, "_MAX_THREAD", 50):
            self.assertTrue(
                server.read_thread("00ab").endswith("\n... (thread cut)"))
        self.outputs["notmuch"] = (0, "[]")
        with self.assertRaisesRegex(ToolError, "no thread"):
            server.read_thread("00ab")
        with self.assertRaisesRegex(ToolError, "not a thread id"):
            server.read_thread("thread:00ab or tag:x")

    def test_fetch_reports_unread_count_timeout_and_failure(self):
        self.outputs[("systemctl", "--user", "show")] = (0, "inactive\n")
        self.outputs["notmuch"] = (0, "4\n")
        self.assertEqual(server.fetch_mail(),
                         "Synced. Unread in the inbox: 4.")
        self.assertGreaterEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1][0],
                         ["systemctl", "--user", "start", server._SYNC_UNIT])
        self.outputs["systemctl"] = subprocess.TimeoutExpired("systemctl", 1)
        self.assertIn("Still syncing", server.fetch_mail())
        self.outputs["systemctl"] = (1, "")
        with mock.patch.object(server.pathlib.Path, "home",
                               return_value=self.maildir):
            (self.maildir / ".cache").mkdir()
            (self.maildir / ".cache" / "mail-sync.log").write_text(
                "old\nApplication-specific password required\n")
            with self.assertRaisesRegex(ToolError,
                                        "exit 1(.|\n)*password required"):
                server.fetch_mail()
            (self.maildir / ".cache" / "mail-sync.log").unlink()
            with self.assertRaisesRegex(ToolError, "boom$"):
                server.fetch_mail()

    def test_fetch_does_not_wait_for_a_sync_already_running(self):
        self.outputs[("systemctl", "--user", "show")] = (0, "activating\n")
        self.assertIn("already running", server.fetch_mail())
        self.assertEqual([argv for argv, _ in self.calls],
                         [["systemctl", "--user", "show",
                           "--property=ActiveState", "--value",
                           server._SYNC_UNIT]])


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

    # The real app behind the check: lifespan events pass through, and
    # a request without the token is refused.
    def test_app_starts_and_refuses_requests_without_the_token(self):
        with testclient.TestClient(server._app("s3cret", "127.0.0.1")) as app:
            self.assertEqual(app.post("/mcp").status_code, 401)

    def test_server_refuses_to_start_without_a_token(self):
        with self.assertRaisesRegex(ValueError, "MAIL_MCP_TOKEN"):
            server._app("", "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
