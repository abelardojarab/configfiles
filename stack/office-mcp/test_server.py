"""Tests for server.py; pandoc runs for real, network calls are mocked.

Run inside the image, which has its dependencies (from stack/):
  docker run --rm -v "$PWD/office-mcp:/app" -w /app stack-office-mcp \
      python -m unittest test_server
"""

# The tests check the module's private helpers directly.
# pylint: disable=protected-access

import email.parser
import email.policy
import io
import json
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)

import server

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _plain_bytes(path):
    """Return a file's bytes with docx members inflated, so a search for
    leaked text cannot miss it inside compression."""
    if path.suffix == ".docx":
        with zipfile.ZipFile(path) as docx:
            return b"".join(docx.read(name) for name in docx.namelist())
    return path.read_bytes()


def _saved(reply):
    """The path a tool's reply (text, or a list led by it) says it saved."""
    text = reply[0] if isinstance(reply, list) else reply
    return Path(text.splitlines()[0].removeprefix("Saved: "))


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
        # office-render stand-in: records each job and the files sent
        # with it, the only bytes that leave this server for rendering.
        self.jobs = []
        fake = mock.patch.object(server, "_render",
                                 side_effect=self._fake_render)
        fake.start()
        self.addCleanup(fake.stop)

    def _fake_render(self, job, files=None):
        self.jobs.append((job, dict(files or {})))
        return (_PNG if job["to"] == "png" else b"%PDF-1.7 fake"), []

    def _sent_bytes(self):
        """Every job and input file sent to office-render, as bytes."""
        return b"".join(json.dumps(job).encode() + b"".join(files.values())
                        for job, files in self.jobs)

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
            with self.assertRaises(ToolError):
                server.share_file(bad)
        self.share.assert_not_called()

    def test_document_may_not_embed_other_files(self):
        with self.assertRaises(ToolError):
            server.make_document("![x](/etc/hostname)", "html")
        with self.assertRaises(ToolError):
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
                        plain = _plain_bytes(_saved(reply))
                        self.assertNotIn(b"CANARY-SECRET", plain)
                        # A pdf is typeset in office-render, which holds
                        # no other files: nothing of the canary is sent.
                        self.assertNotIn(b"CANARY-SECRET",
                                         self._sent_bytes())
                        if file_format == "html":
                            # An embedded file is a data: URI, percent-
                            # or base64-encoded; none may appear at all.
                            self.assertNotIn(b"data:", plain)

    def test_attribute_syntax_is_off(self):
        reply = server.make_document("[x]{src=/etc/hostname}", "html")
        html = Path(reply.splitlines()[0].removeprefix("Saved: "))
        self.assertNotIn("<span", html.read_text(encoding="utf-8"))

    def test_html_guard_holds_with_attributes_on(self):
        # Attribute syntax back on, so the canary reaches pandoc: only
        # "no --embed-resources" stands between it and the html.
        canary = self.root / "canary.txt"
        canary.write_text("CANARY-SECRET")
        attributes_on = ("markdown-raw_html-raw_attribute"
                         "-yaml_metadata_block-pandoc_title_block"
                         "+lists_without_preceding_blankline")
        with mock.patch.object(server, "_PANDOC_FROM", attributes_on):
            reply = server.make_document(f"[x]{{src={canary}}}", "html")
        plain = _plain_bytes(_saved(reply))
        self.assertNotIn(b"CANARY-SECRET", plain)
        self.assertNotIn(b"data:", plain)

    def test_pdf_is_typeset_with_its_images_as_named_files(self):
        self.out.mkdir()
        image = self.out / "b.png"
        image.write_bytes(_PNG)
        reply = server.make_document(f"# Hi $x^2$\n\n![p]({image})", "pdf",
                                     title="T")
        self.assertTrue(_saved(reply).read_bytes().startswith(b"%PDF"))
        job, files = self.jobs[0]
        self.assertEqual((job["job"], job["to"], job["title"]),
                         ("markdown", "pdf", "T"))
        self.assertEqual(files, {"img-1.png": _PNG})
        self.assertIn('"img-1.png"', job["source"])
        self.assertIn("Math", job["source"])

    def test_pdf_treats_stray_backslashes_as_text(self):
        server.make_document("Save to C:\\Users\\bob, use \\n here", "pdf")
        source = self.jobs[0][0]["source"]
        self.assertNotIn("RawInline", source)
        self.assertIn("C:\\\\Users\\\\bob", source)

    def test_pdf_refuses_webp_images(self):
        self.out.mkdir()
        image = self.out / "w.webp"
        image.write_bytes(b"RIFF\0\0\0\0WEBPVP8 ")
        with self.assertRaisesRegex(ToolError, "cannot hold a WebP"):
            server.make_document(f"![w]({image})", "pdf")
        self.assertEqual(self.jobs, [])
        _saved(server.make_document(f"![w]({image})", "html"))

    def test_document_refuses_an_image_of_another_format(self):
        self.out.mkdir()
        image = self.out / "g.gif"
        image.write_bytes(b"GIF89a")
        with self.assertRaisesRegex(ToolError, "not an image"):
            server.make_document(f"![g]({image})", "html")

    def test_pandoc_failure_carries_its_message(self):
        failed = server.subprocess.CalledProcessError(
            1, ["pandoc"], stderr=b"bad table")
        with mock.patch.object(server.subprocess, "run", side_effect=failed):
            with self.assertRaisesRegex(ToolError, "pandoc failed: bad table"):
                server._run_pandoc(["-t", "json"], b"")

    def test_pandoc_timeout_is_reported(self):
        slow = server.subprocess.TimeoutExpired(["pandoc"], 1)
        with mock.patch.object(server.subprocess, "run", side_effect=slow):
            with self.assertRaisesRegex(
                    ToolError, f"pandoc took over {server._PANDOC_TIMEOUT}s"):
                server._run_pandoc(["-t", "json"], b"")

    def test_image_gen_refusal_carries_its_message(self):
        refused = urllib.error.HTTPError("u", 400, "Bad Request", {},
                                         io.BytesIO(b"prompt refused"))
        with mock.patch.object(server.urllib.request, "urlopen",
                               side_effect=refused):
            with self.assertRaisesRegex(ToolError,
                                        "image-gen 400: prompt refused"):
                server._image_request("generations", b"{}",
                                      "application/json")

    def test_image_gen_timeout_is_reported(self):
        with mock.patch.object(server.urllib.request, "urlopen",
                               side_effect=TimeoutError("timed out")):
            with self.assertRaisesRegex(ToolError,
                                        "image-gen unreachable or timed out"):
                server._image_request("generations", b"{}",
                                      "application/json")

    def test_missing_characters_are_reported(self):
        self._fake_render = lambda job, files=None: (
            b"%PDF", ["Missing character: There is no \u4e2d in font"])
        server._render.side_effect = self._fake_render
        reply = server.make_document("\u4e2d", "pdf")
        self.assertIn("lacked some characters", reply)
        self.assertIn("Missing character", reply)

    def test_two_inputs_with_one_name_are_refused(self):
        (self.out / "x").mkdir(parents=True)
        (self.out / "a.png").write_bytes(_PNG)
        (self.out / "x" / "a.png").write_bytes(_PNG)
        with self.assertRaisesRegex(ToolError, "two input files"):
            server.render_latex("x", input_files=[
                str(self.out / "a.png"), str(self.out / "x" / "a.png")])

    def test_render_inputs_must_come_from_agent_files(self):
        secret = self.root / "secret.png"
        secret.write_bytes(_PNG)
        calls = (lambda: server.render_latex("x", input_files=[str(secret)]),
                 lambda: server.render_gnuplot("plot 1",
                                               input_files=[str(secret)]),
                 lambda: server.convert_document(str(secret), "pdf"))
        for call in calls:
            with self.assertRaises(ToolError):
                call()
        self.assertEqual(self.jobs, [])

    def test_render_latex_sends_inputs_by_base_name(self):
        self.out.mkdir()
        (self.out / "chart.png").write_bytes(_PNG)
        reply = server.render_latex("\\documentclass{article}...", "png",
                                    [str(self.out / "chart.png")])
        self.assertEqual(_saved(reply).suffix, ".png")
        self.assertEqual(len(reply), 2)  # the text and the image
        job, files = self.jobs[0]
        self.assertEqual((job["job"], job["to"]), ("latex", "png"))
        self.assertEqual(files, {"chart.png": _PNG})

    def test_make_chart_sends_a_spec_not_code(self):
        server.make_chart("bar", "m,a\nJan,3\n", x="m", title="Sales",
                          stacked=True, log_y=True)
        job, files = self.jobs[0]
        spec = json.loads(job["source"])
        self.assertEqual((spec["chart"], spec["x"], spec["stacked"],
                          spec["logy"]), ("bar", "m", True, True))
        self.assertEqual(files, {})

    def test_gnuplot_data_is_saved_as_data_dat(self):
        reply = server.render_gnuplot("plot 'data.dat'", "svg",
                                      data="1 2\n")
        self.assertEqual(len(reply), 1)  # the text; only a png adds one
        job, files = self.jobs[0]
        self.assertEqual(job["to"], "svg")
        self.assertEqual(files, {"data.dat": b"1 2\n"})

    def test_gnuplot_data_and_a_data_dat_input_clash(self):
        self.out.mkdir()
        (self.out / "data.dat").write_bytes(b"1 1\n")
        with self.assertRaisesRegex(ToolError, "not both"):
            server.render_gnuplot("plot 'data.dat'", data="1 2\n",
                                  input_files=[str(self.out / "data.dat")])

    def test_convert_names_the_output_after_the_input(self):
        self.out.mkdir()
        source = self.out / "My report.v2.DOCX"
        source.write_bytes(b"PK docx")
        reply = server.convert_document(str(source), "pdf")
        self.assertRegex(_saved(reply).name, r"-My-report\.v2\.pdf$")
        self.assertEqual(self.jobs[0][1], {"input.docx": b"PK docx"})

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
        with self.assertRaisesRegex(ToolError, "not a PNG"):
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


class RenderClientTest(unittest.TestCase):
    def test_failure_reports_the_reason_and_log(self):
        body = json.dumps({"error": "latexmk failed (exit 12)",
                           "log": "! Undefined control sequence."}).encode()
        err = urllib.error.HTTPError(server._RENDER, 400, "Bad Request",
                                     {}, io.BytesIO(body))
        with mock.patch.object(server.urllib.request, "urlopen",
                               side_effect=err), \
                self.assertRaisesRegex(ToolError,
                                       "(?s)latexmk failed.*Undefined"):
            server._render({"job": "latex", "to": "pdf", "source": "x"})

    def test_other_failures_still_name_office_render(self):
        failures = (
            (urllib.error.HTTPError(server._RENDER, 502, "Bad Gateway", {},
                                    io.BytesIO(b"<html>")), "HTTP 502"),
            (urllib.error.URLError("Connection refused"), "unreachable"),
            (TimeoutError("timed out"), "unreachable or timed out"),
        )
        for err, reason in failures:
            with self.subTest(reason=reason), \
                    mock.patch.object(server.urllib.request, "urlopen",
                                      side_effect=err), \
                    self.assertRaisesRegex(ToolError,
                                           "office-render.*" + reason):
                server._render({"job": "latex", "to": "pdf", "source": "x"})

    def test_success_returns_the_file_and_sends_inputs_as_base64(self):
        log = ("Missing character: no x in font\nok\n"
               "Missing character: no x in font\n")
        reply = io.BytesIO(json.dumps({"name": "main.pdf", "log": log,
                                       "b64": "JVBERg=="}).encode())
        with mock.patch.object(server.urllib.request, "urlopen",
                               return_value=reply) as call:
            data = server._render({"job": "latex", "to": "pdf",
                                   "source": "x"}, {"a.png": _PNG})
        self.assertEqual(data, (b"%PDF", ["Missing character: no x in font"]))
        sent = json.loads(call.call_args.args[0].data)
        self.assertEqual(sent["files"]["a.png"],
                         "iVBORw0KGgoAAAAAAAAAAAAAAAAAAAAA")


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

    def test_a_picture_gets_a_line_that_shows_it(self):
        self.file.write_bytes(_PNG)
        share = json.dumps({"ocs": {"data": {"url": "https://l/s/x"}}})
        with self.nc(b"", b"", share.encode()):
            self.assertRegex(
                server._share(self.file),
                r"^Link: https://l/s/x\n.*: "
                r"!\[picture\]\(https://l/s/x/preview\)$")

    def test_existing_folder_is_not_an_error(self):
        exists = urllib.error.HTTPError("u", 405, "exists", {}, None)
        share = json.dumps({"ocs": {"data": {"url": "https://l/s/y"}}})
        with self.nc(exists, b"", share.encode()):
            self.assertEqual(server._share(self.file), "Link: https://l/s/y")

    def test_failure_is_reported_not_raised(self):
        denied = urllib.error.HTTPError("u", 401, "denied", {}, None)
        with self.nc(denied):
            self.assertIn("upload failed", server._share(self.file))
        for data in (b"[]", b'{"url": null}'):
            with self.nc(b"", b"", b'{"ocs": {"data": %s}}' % data):
                self.assertIn("upload failed", server._share(self.file))

    def test_without_password_nothing_is_sent(self):
        with mock.patch.object(server, "_NC_PASSWORD", ""), \
                self.nc() as call:
            self.assertEqual(server._share(self.file),
                             "Link: none (Nextcloud is not configured)")
        call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
