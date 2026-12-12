"""Tests for server.py; pandoc runs for real, network calls are mocked.

Run inside the image, which has its dependencies (from stack/):
  docker run --rm -v "$PWD/office-mcp:/app" -w /app stack-office-mcp \
      python -m unittest test_server
"""

import email.parser
import email.policy
import json
import re
import tempfile
import unittest
import urllib.error
import zipfile
import zlib
from pathlib import Path
from unittest import mock

import server

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
_PDF_STREAM = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.S)


def _plain_bytes(path):
    """Return a file's bytes with docx members and PDF streams inflated,
    so a search for leaked text cannot miss it inside compression."""
    data = path.read_bytes()
    if path.suffix == ".docx":
        with zipfile.ZipFile(path) as docx:
            return b"".join(docx.read(name) for name in docx.namelist())
    if path.suffix == ".pdf":
        for stream in _PDF_STREAM.findall(data):
            try:
                data += zlib.decompress(stream)
            except zlib.error:  # an uncompressed stream is already searched
                pass
    return data


class FileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.out = self.root / "agent-files"
        patcher = mock.patch.multiple(server, _WORKSPACE=self.root,
                                      _OUT_DIR=self.out)
        patcher.start()
        self.addCleanup(patcher.stop)
        no_share = mock.patch.object(server, "_share",
                                     return_value="Link: x")
        self.share = no_share.start()
        self.addCleanup(no_share.stop)

    def test_out_path_is_slugged_and_unique(self):
        first = server._out_path("My plan: v2/final?", ".pdf")
        self.assertRegex(first.name, r"^\d{8}-\d{6}-final\.pdf$")
        first.write_bytes(b"x")
        with mock.patch.object(server.datetime, "datetime") as clock:
            clock.now.return_value.strftime.return_value = (
                first.name[:15])
            second = server._out_path("final", ".pdf")
        self.assertNotEqual(first, second)

    def test_share_file_refuses_files_outside_agent_files(self):
        env = self.root / "configfiles" / "stack" / ".env"
        env.parent.mkdir(parents=True)
        env.write_text("SECRET=1")
        for bad in (str(env), "/etc/passwd", str(self.out / ".." / "x")):
            with self.assertRaises(ValueError):
                server.share_file(bad)
        self.share.assert_not_called()

    def test_document_may_not_embed_other_files(self):
        with self.assertRaises(ValueError):
            server.make_document("![x](/etc/hostname)", "html")
        with self.assertRaises(ValueError):
            server.make_document("![x][r]\n\n[r]: /proc/self/environ",
                                 "docx")

    def test_document_may_embed_a_generated_image_inline(self):
        self.out.mkdir()
        image = self.out / "b.png"
        image.write_bytes(_PNG)
        reply = server.make_document(f"![x]({image})", "html")
        html = Path(reply.splitlines()[0].removeprefix("Saved: "))
        self.assertIn("data:image/png;base64,",
                      html.read_text(encoding="utf-8"))

    def test_no_route_reads_another_file(self):
        for name in ("canary.txt", "canary"):
            canary = self.root / name
            canary.write_text("CANARY-SECRET")
            attempts = (
                f"---\ncss: {canary}\n---\nhi",
                f"% {canary}\n\nhi",
                f"[x](file://{canary}){{rel=attachment}}",
                f"[x]{{src={canary}}}",
                f"[x]{{data-src={canary}}}",
                f"::: {{src={canary}}}\nhi\n:::",
                f"# Hi {{poster={canary}}}",
                f"<img src=\"{canary}\">",
            )
            for markdown in attempts:
                for file_format in ("html", "pdf", "docx"):
                    with self.subTest(markdown=markdown, fmt=file_format):
                        reply = server.make_document(markdown, file_format)
                        out = Path(
                            reply.splitlines()[0].removeprefix("Saved: "))
                        plain = _plain_bytes(out)
                        self.assertNotIn(b"CANARY-SECRET", plain)
                        if file_format == "html":
                            # An embedded file is a data: URI, percent-
                            # or base64-encoded; none may appear at all.
                            self.assertNotIn(b"data:", plain)

    def test_attribute_syntax_is_off(self):
        reply = server.make_document("[x]{src=/etc/hostname}", "html")
        html = Path(reply.splitlines()[0].removeprefix("Saved: "))
        self.assertNotIn("<span", html.read_text(encoding="utf-8"))

    def test_later_guards_hold_with_attributes_on(self):
        # Attribute syntax back on, so the canary reaches the renderers:
        # only "no --embed-resources" and WeasyPrint's data:-only fetcher
        # stand between it and the output.
        canary = self.root / "canary.txt"
        canary.write_text("CANARY-SECRET")
        attributes_on = ("markdown-raw_html-raw_attribute"
                         "-yaml_metadata_block-pandoc_title_block"
                         "+lists_without_preceding_blankline")
        cases = ((f"[x]{{src={canary}}}", "html"),
                 (f"[x](file://{canary}){{rel=attachment}}", "pdf"))
        with mock.patch.object(server, "_PANDOC_FROM", attributes_on):
            for markdown, file_format in cases:
                with self.subTest(fmt=file_format):
                    reply = server.make_document(markdown, file_format)
                    out = Path(reply.splitlines()[0].removeprefix("Saved: "))
                    plain = _plain_bytes(out)
                    self.assertNotIn(b"CANARY-SECRET", plain)
                    self.assertNotIn(b"data:", plain)

    def test_pdf_is_a_pdf(self):
        reply = server.make_document("# Hi\n\ncaf\u00e9", "pdf")
        path = Path(reply.splitlines()[0].removeprefix("Saved: "))
        self.assertTrue(path.read_bytes().startswith(b"%PDF"))

    def test_edit_image_sends_prompt_and_image(self):
        self.out.mkdir()
        source = self.out / "c.png"
        source.write_bytes(_PNG)
        with mock.patch.object(server, "_image_request",
                               return_value=_PNG) as call:
            reply = server.edit_image(str(source), "caf\u00e9 green")
        route, body, content_type = call.call_args.args
        self.assertEqual(route, "edits")
        head = f"Content-Type: {content_type}\r\n\r\n".encode()
        form = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            head + body)
        prompt, image = form.iter_parts()
        self.assertEqual(prompt.get_payload(decode=True).decode(),
                         "caf\u00e9 green")
        self.assertEqual(image.get_content_type(), "image/png")
        self.assertEqual(image.get_payload(decode=True), _PNG)
        self.assertTrue(reply[0].splitlines()[0].endswith(".png"))

    def test_edit_image_refuses_a_non_image(self):
        text = self.root / "notes.txt"
        text.write_text("hello")
        with self.assertRaisesRegex(ValueError, "not a PNG"):
            server.edit_image(str(text), "make it green")

    def test_list_after_text_line_is_a_list(self):
        reply = server.make_document("Items:\n- one\n- two", "html",
                                     title="T")
        html = Path(reply.splitlines()[0].removeprefix("Saved: "))
        self.assertIn("<li>one</li>", html.read_text(encoding="utf-8"))

    def test_markdown_document_keeps_text_and_title(self):
        reply = server.make_document("café", "md", title="Notes")
        path = Path(reply.splitlines()[0].removeprefix("Saved: "))
        self.assertEqual(path.read_text(encoding="utf-8"),
                         "# Notes\n\ncafé")

    def test_image_is_saved_under_its_real_format(self):
        reply = server._image_reply(_PNG, "logo")
        self.assertTrue(reply[0].splitlines()[0].endswith(".png"))
        self.assertEqual(server._image_format(b"\xff\xd8\xff\xe0"), "jpeg")
        self.assertIsNone(server._image_format(b"GIF89a"))


class ShareTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "a.pdf"
        self.file.write_bytes(b"pdf")
        patcher = mock.patch.multiple(
            server, _NC_URL="https://nc.test", _NC_USER="u",
            _NC_PASSWORD="p")
        patcher.start()
        self.addCleanup(patcher.stop)

    def nc(self, *replies):
        return mock.patch.object(server, "_nc_request", side_effect=replies)

    def test_success_returns_the_share_url(self):
        share = json.dumps({"ocs": {"data": {"url": "https://l/s/x"}}})
        with self.nc(b"", b"", share.encode()) as call:
            self.assertEqual(server._share(self.file), "Link: https://l/s/x")
        self.assertEqual([each.args[0] for each in call.call_args_list],
                         ["MKCOL", "PUT", "POST"])

    def test_existing_folder_is_not_an_error(self):
        exists = urllib.error.HTTPError("u", 405, "exists", {}, None)
        share = json.dumps({"ocs": {"data": {"url": "https://l/s/y"}}})
        with self.nc(exists, b"", share.encode()):
            self.assertEqual(server._share(self.file), "Link: https://l/s/y")

    def test_failure_is_reported_not_raised(self):
        denied = urllib.error.HTTPError("u", 401, "denied", {}, None)
        with self.nc(denied):
            self.assertIn("upload failed", server._share(self.file))
        with self.nc(b"", b"", b'{"ocs": {"data": []}}'):
            self.assertIn("upload failed", server._share(self.file))

    def test_without_password_nothing_is_sent(self):
        with mock.patch.object(server, "_NC_PASSWORD", ""), \
                self.nc() as call:
            self.assertEqual(server._share(self.file),
                             "Link: none (Nextcloud is not configured)")
        call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
