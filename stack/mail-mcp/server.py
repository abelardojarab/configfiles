# /// script
# requires-python = ">=3.12"
# dependencies = ["mcp==2.3.0"]
# ///
"""HTTP MCP server for the host's Gmail: fetch, search, read, draft, send.

It reads and writes the local Maildir that mbsync keeps in step with
Gmail, so it runs on the host, as systemd/mail-mcp.service, and
serves http://$BIND:$PORT/mcp. The service binds the Docker bridge
address 172.17.0.1, where the host and the stack's containers reach
it; it is not bound to a LAN address. Anyone who can call it can read
all synced mail and send as the user, so every request must carry
"Authorization: Bearer $MAIL_MCP_TOKEN" (stack/.env); the server will
not start without that token.

- fetch_mail starts mail-sync.service (systemd/ in this repository),
  which runs `mbsync gmail` and then `notmuch new`.
- search_mail and read_thread run notmuch over the Maildir.
- draft_mail adds a message to the Maildir's [Gmail].Drafts folder;
  the next sync uploads it to Gmail's Drafts.
- send_mail pipes a message to /usr/sbin/sendmail, the host's postfix,
  which relays it through Gmail; Gmail files it under Sent.

The sender's name and address, and the Maildir's path, come from
notmuch's config (user.name, user.primary_email, database.path).
"""

import email.message
import email.policy
import email.utils
import hmac
import html.parser
import json
import mailbox
import os
import pathlib
import re
import subprocess

import uvicorn
# The host's pylint lacks mcp; uv installs it for this script.
from mcp.server.mcpserver import MCPServer  # pylint: disable=import-error
from mcp.types import ToolAnnotations  # pylint: disable=import-error
# A ToolError's message reaches the caller; any other exception shows
# only "Error executing tool <name>".
from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)

_SYNC_UNIT = "mail-sync.service"
_SYNC_WAIT = 600
_SENDMAIL = ["/usr/sbin/sendmail", "-oi", "-t"]
_DRAFTS = "[Gmail].Drafts"
_MAX_RESULTS = 100
_MAX_BODY = 20_000
_MAX_THREAD = 60_000
_THREAD_ID = re.compile(r"[0-9a-f]{1,32}")
# A Message-ID without its angle brackets, as notmuch prints it.
_MESSAGE_ID = re.compile(r"[^\s<>]+@[^\s<>]+")

mcp = MCPServer(
    "mail",
    instructions=(
        "The user's Gmail through a local Maildir. fetch_mail syncs it, "
        "search_mail takes notmuch queries (folder:INBOX for the inbox, "
        "tag:unread, from:, subject:, date:7d..), read_thread shows a "
        "thread, draft_mail saves a draft to Gmail's Drafts and "
        "send_mail sends at once. Prefer a draft unless the user asked "
        "to send."),
)


class _TimedOut(ToolError):
    """A command ran past its timeout; fetch_mail's sync may go on."""


def _run(argv, stdin=None, timeout=120):
    """Run argv; return its stdout.

    Raises ToolError with its stderr when it exits non-zero, and
    _TimedOut, also a ToolError, when it runs past timeout seconds.
    """
    try:
        done = subprocess.run(argv, input=stdin, capture_output=True,
                              text=True, errors="replace", timeout=timeout,
                              check=False)
    except subprocess.TimeoutExpired:
        raise _TimedOut(f"{argv[0]} took over {timeout}s") from None
    if done.returncode != 0:
        raise ToolError(f"{argv[0]} failed (exit {done.returncode}): "
                        f"{done.stderr.strip() or done.stdout.strip()}")
    return done.stdout


def _config(key):
    """Return a notmuch config value; raises ToolError when unset."""
    value = _run(["notmuch", "config", "get", key]).strip()
    if not value:
        raise ToolError(f"notmuch config {key} is not set")
    return value


# ParserBase.error() was removed in Python 3.10; older pylint flags it.
class _TextOfHtml(html.parser.HTMLParser):  # pylint: disable=abstract-method
    """Collects the text of an HTML document, without style or script."""

    def __init__(self):
        super().__init__()
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self._skip += 1
        elif tag in ("br", "p", "div", "tr", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("style", "script") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _html_text(markup):
    """Return the text of HTML markup, blank-line runs squeezed."""
    parser = _TextOfHtml()
    parser.feed(markup)
    text = "".join(parser.parts)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _body(parts):
    """Return (text, attachment names) of a notmuch JSON body.

    Text is every text/plain part, forwarded messages' included; a
    message with no non-blank plain text gives the text of its
    text/html parts instead.
    """
    plain, markup, attachments = [], [], []

    def walk(part):
        # A forwarded message (message/rfc822) holds its own body.
        for child in part.get("body", []):
            walk(child)
        content = part.get("content")
        if isinstance(content, list):
            for child in content:
                walk(child)
            return
        kind = part.get("content-type", "").lower()
        if part.get("filename"):
            attachments.append(part["filename"])
        elif kind == "text/plain" and isinstance(content, str):
            plain.append(content)
        elif kind == "text/html" and isinstance(content, str):
            markup.append(content)

    for part in parts:
        walk(part)
    text = "\n".join(plain).strip()
    if not text:
        text = "\n".join(_html_text(page) for page in markup).strip()
    return text, attachments


def _messages(nodes):
    """Yield each message of a notmuch JSON thread, in reply order.

    With --entire-thread, notmuch gives every node a message, not null.
    """
    for message, replies in nodes:
        yield message
        yield from _messages(replies)


def _format(message):
    """Return one message as headers, attachment names and body text."""
    headers = message.get("headers", {})
    lines = [f"Message-ID: {message['id']}"]
    for name in ("Date", "From", "To", "Cc", "Subject"):
        if headers.get(name):
            lines.append(f"{name}: {headers[name]}")
    text, attachments = _body(message.get("body", []))
    if attachments:
        lines.append(f"Attachments: {', '.join(attachments)}")
    if len(text) > _MAX_BODY:
        text = text[:_MAX_BODY] + "\n... (body cut)"
    return "\n".join(lines) + "\n\n" + text


def _addresses(values, field):
    """Return values joined for a header.

    Raises ToolError unless each value is one address with text on
    both sides of its @.
    """
    for value in values:
        # getaddresses gives ('', '') for an address with nothing after
        # its @ ("user@"), and no pair at all for "" on some Pythons.
        parsed = email.utils.getaddresses([value])
        if len(parsed) != 1:
            raise ToolError(f"{field}: {value!r} is not one email address")
        local, at, _ = parsed[0][1].partition("@")
        if not (local and at):
            raise ToolError(f"{field}: {value!r} is not one email address")
    return ", ".join(values)


def _compose(to, subject, body, cc, in_reply_to):
    """Return a new message from the notmuch user to to.

    Raises ToolError for no recipient, a bad address, an empty
    subject, a malformed in_reply_to or a header holding a line break.
    """
    if not to:
        raise ToolError("to needs at least one address")
    if not subject.strip():
        raise ToolError("subject must not be empty")
    message = email.message.EmailMessage(policy=email.policy.default)
    sender = _config("user.primary_email")
    message["From"] = email.utils.formataddr(
        (_config("user.name"), sender))
    try:
        message["To"] = _addresses(to, "to")
        if cc:
            message["Cc"] = _addresses(cc, "cc")
        message["Subject"] = subject
    except ValueError as error:  # the email policy's, for a line break
        raise ToolError(str(error)) from None
    message["Date"] = email.utils.formatdate(localtime=True)
    message["Message-ID"] = email.utils.make_msgid(
        domain=sender.rpartition("@")[2])
    if in_reply_to:
        if not _MESSAGE_ID.fullmatch(in_reply_to):
            raise ToolError(f"in_reply_to {in_reply_to!r} is not a "
                            "Message-ID as read_thread shows it")
        message["In-Reply-To"] = f"<{in_reply_to}>"
        message["References"] = f"<{in_reply_to}>"
    message.set_content(body)
    return message


_READS = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False,
                                      destructiveHint=False,
                                      openWorldHint=True))
def fetch_mail() -> str:
    """Sync Gmail into the Maildir and index it; return the unread count.

    Waits up to _SYNC_WAIT seconds; past that the sync keeps running
    in the background and this says so. A sync already running (the
    timer's, or an earlier call's) is not waited for. Raises ToolError
    when the sync fails, with the end of its log.
    """
    # systemctl start would block until that sync ends, which after a
    # gap or an interrupted sync can take far longer than _SYNC_WAIT.
    state = _run(["systemctl", "--user", "show", "--property=ActiveState",
                  "--value", _SYNC_UNIT]).strip()
    if state == "activating":
        return ("A sync is already running; it goes on in the "
                "background. Search sees what is indexed so far.")
    try:
        _run(["systemctl", "--user", "start", _SYNC_UNIT],
             timeout=_SYNC_WAIT)
    except _TimedOut:
        return (f"Still syncing after {_SYNC_WAIT}s (the first sync "
                "downloads the whole archive); it goes on in the "
                "background. Search sees what is indexed so far.")
    except ToolError as error:
        log = pathlib.Path.home() / ".cache" / "mail-sync.log"
        tail = (log.read_text(errors="replace").splitlines()[-5:]
                if log.exists() else [])
        raise ToolError("\n".join([str(error), *tail])) from None
    unread = _run(["notmuch", "count", "--",
                   "folder:INBOX and tag:unread"]).strip()
    return f"Synced. Unread in the inbox: {unread}."


@mcp.tool(annotations=_READS)
def search_mail(query: str, limit: int = 20) -> str:
    """Return threads matching a notmuch query, newest first.

    One line per thread: thread id, date, matched/total messages,
    authors, subject and tags. Raises ToolError for an empty query,
    a limit outside 1.._MAX_RESULTS or a query notmuch rejects.
    """
    if not query.strip():
        raise ToolError("query must not be empty")
    if not 1 <= limit <= _MAX_RESULTS:
        raise ToolError(f"limit must be 1 to {_MAX_RESULTS}")
    threads = json.loads(_run(
        ["notmuch", "search", "--format=json", f"--limit={limit}",
         "--sort=newest-first", "--", query]))
    if not threads:
        return "No threads match."
    return "\n".join(
        f"{thread['thread']}  {thread['date_relative']}  "
        f"[{thread['matched']}/{thread['total']}]  {thread['authors']}  "
        f"| {thread['subject']}  ({' '.join(thread['tags'])})"
        for thread in threads)


@mcp.tool(annotations=_READS)
def read_thread(thread_id: str) -> str:
    """Return every message of a thread: headers, attachments and text.

    thread_id is the id search_mail prints. Bodies over _MAX_BODY
    characters, and threads over _MAX_THREAD, are cut and marked.
    Raises ToolError for a malformed or unknown thread id.
    """
    if not _THREAD_ID.fullmatch(thread_id):
        raise ToolError(f"{thread_id!r} is not a thread id from "
                        "search_mail")
    threads = json.loads(_run(
        ["notmuch", "show", "--format=json", "--entire-thread=true",
         "--include-html", "--", f"thread:{thread_id}"]))
    if not threads:
        raise ToolError(f"no thread {thread_id}")
    text = "\n\n----\n\n".join(
        _format(message) for message in _messages(threads[0]))
    if len(text) > _MAX_THREAD:
        text = text[:_MAX_THREAD] + "\n... (thread cut)"
    return text


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False,
                                      destructiveHint=False,
                                      openWorldHint=False))
def draft_mail(to: list[str], subject: str, body: str,
               cc: list[str] | None = None,
               in_reply_to: str | None = None) -> str:
    """Save a plain-text draft to Gmail's Drafts; return its Message-ID.

    in_reply_to is a Message-ID from read_thread, to thread a reply.
    The draft reaches Gmail at the next sync. Raises ToolError as
    _compose does, or when the Drafts folder is missing.
    """
    message = _compose(to, subject, body, cc, in_reply_to)
    drafts = pathlib.Path(_config("database.path")) / _DRAFTS
    if not drafts.is_dir():
        raise ToolError(f"no drafts folder at {drafts}; run fetch_mail")
    entry = mailbox.MaildirMessage(message)
    entry.set_subdir("cur")
    entry.set_flags("DS")
    mailbox.Maildir(drafts, create=False).add(entry)
    return (f"Draft saved: {message['Message-ID']}. It shows in Gmail "
            "after the next sync.")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False,
                                      destructiveHint=False,
                                      idempotentHint=False,
                                      openWorldHint=True))
def send_mail(to: list[str], subject: str, body: str,
              cc: list[str] | None = None,
              in_reply_to: str | None = None) -> str:
    """Send a plain-text message now; return its Message-ID.

    in_reply_to is a Message-ID from read_thread, to thread a reply.
    Raises ToolError as _compose does, or when sendmail fails.
    """
    message = _compose(to, subject, body, cc, in_reply_to)
    _run(_SENDMAIL, stdin=message.as_string())
    return f"Sent: {message['Message-ID']}."


class _RequireToken:
    """ASGI wrapper that answers 401 unless the request has the token."""

    def __init__(self, app, token):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            sent = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(sent, self.expected):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain")]})
                await send({"type": "http.response.body",
                            "body": b"missing or wrong bearer token\n"})
                return
        await self.app(scope, receive, send)


def _app(token, bind):
    """Return the MCP app behind the token check.

    Raises ValueError when token is empty, so the server never runs
    open.
    """
    if not token:
        raise ValueError("MAIL_MCP_TOKEN is not set")
    return _RequireToken(mcp.streamable_http_app(host=bind), token)


if __name__ == "__main__":
    _BIND = os.environ.get("BIND", "127.0.0.1")
    uvicorn.run(_app(os.environ.get("MAIL_MCP_TOKEN", ""), _BIND),
                host=_BIND, port=int(os.environ.get("PORT", "18109")))
