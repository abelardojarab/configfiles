"""Tests for server.py, with the upstream call stubbed.

Run from the repository root:
  python3 -m unittest discover -s stack/image-gen
"""

import http.client
import json
import threading
import unittest
from unittest import mock

import server

_BOUNDARY = "XBOUNDARYx"
_FORM_TYPE = f"multipart/form-data; boundary={_BOUNDARY}"


def _form(prompt, image=None):
    """Return a multipart body like LibreChat's FormData (no charset)."""
    body = (f"--{_BOUNDARY}\r\nContent-Disposition: form-data; "
            f'name="prompt"\r\n\r\n{prompt}\r\n').encode()
    if image is not None:
        body += (f"--{_BOUNDARY}\r\nContent-Disposition: form-data; "
                 'name="image[]"; filename="a.jpg"\r\n'
                 "Content-Type: image/jpeg\r\n\r\n").encode()
        body += image + b"\r\n"
    return body + f"--{_BOUNDARY}--\r\n".encode()


class ParseTest(unittest.TestCase):
    def test_edit_prompt_keeps_non_ascii(self):
        prompt, _, images = server._parse_edit_form(
            _FORM_TYPE, _form("caf\u00e9 \u65e5\u672c", b"\xff\xd8jpeg"))
        self.assertEqual(prompt, "caf\u00e9 \u65e5\u672c")
        self.assertEqual(images, [("image/jpeg", b"\xff\xd8jpeg")])

    def test_edit_without_image_is_refused(self):
        with self.assertRaisesRegex(server.BadRequest, "no image"):
            server._parse_request("/v1/images/edits", _FORM_TYPE,
                                  _form("make it green"))

    def test_generation_needs_no_image(self):
        prompt, images = server._parse_request(
            "/v1/images/generations", "application/json",
            json.dumps({"prompt": "an apple"}).encode())
        self.assertEqual((prompt, images), ("an apple", []))

    def test_bad_json_is_refused(self):
        with self.assertRaisesRegex(server.BadRequest, "not JSON"):
            server._parse_request("/v1/images/generations",
                                  "application/json", b"{")

    def test_size_becomes_orientation_hint(self):
        self.assertIn("landscape", server._orientation_hint("1536x1024"))
        self.assertIn("portrait", server._orientation_hint("1024x1536"))
        self.assertEqual(server._orientation_hint("1024x1024"), "")
        self.assertEqual(server._orientation_hint("auto"), "")


class HandlerTest(unittest.TestCase):
    def setUp(self):
        self.httpd = server.http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever,
                         daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def post(self, path, body, content_type="application/json"):
        conn = http.client.HTTPConnection(*self.httpd.server_address)
        conn.request("POST", path, body, {"Content-Type": content_type})
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read())

    def test_generation_returns_b64(self):
        with mock.patch.object(server, "_generate", return_value="QUJD"):
            status, data = self.post("/v1/images/generations",
                                     json.dumps({"prompt": "an apple"}))
        self.assertEqual(status, 200)
        self.assertEqual(data["data"][0]["b64_json"], "QUJD")

    def test_model_refusal_is_400_not_retried(self):
        refusal = server.BadRequest("model returned no image: no")
        with mock.patch.object(server, "_generate", side_effect=refusal):
            status, data = self.post("/v1/images/generations",
                                     json.dumps({"prompt": "an apple"}))
        self.assertEqual(status, 400)
        self.assertIn("no image", data["error"]["message"])

    def test_empty_choices_is_400(self):
        reply = mock.MagicMock()
        reply.__enter__.return_value.read.return_value = b'{"choices": []}'
        with mock.patch.object(server.urllib.request, "urlopen",
                               return_value=reply):
            status, data = self.post("/v1/images/generations",
                                     json.dumps({"prompt": "an apple"}))
        self.assertEqual(status, 400)
        self.assertIn("no choices", data["error"]["message"])

    def test_unreachable_upstream_is_502(self):
        with mock.patch.object(server, "_generate",
                               side_effect=OSError("refused")):
            status, _ = self.post("/v1/images/generations",
                                  json.dumps({"prompt": "an apple"}))
        self.assertEqual(status, 502)


if __name__ == "__main__":
    unittest.main()
