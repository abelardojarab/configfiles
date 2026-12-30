"""Tests for server.py, with the upstream call stubbed.

Run from the repository root:
  python3 -m unittest discover -s stack/image-gen
"""

import http.client
import json
import os
import threading
import unittest
from unittest import mock

import server

# pylint: disable=protected-access

_KEYS = {"LITELLM_MASTER_KEY": "litellm", "IMAGE_GEN_KEY": "caller"}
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
        for size, word in (("1536x1024", "landscape"),
                           ("1024x1536", "portrait"),
                           ("1024x1024", "square")):
            with self.subTest(size=size):
                self.assertIn(word, server._orientation_hint(size))
        self.assertEqual(server._orientation_hint("auto"), "")
        self.assertEqual(server._orientation_hint(None), "")


def _events(*events):
    """Return a Responses API event stream, as lines."""
    return [b"event: x\n"] + [b"data: " + json.dumps(event).encode() + b"\n"
                              for event in events] + [b"data: [DONE]\n"]


_IMAGE = {"type": "response.output_item.done",
          "item": {"type": "image_generation_call", "result": "QUJD"}}
_STARTED = {"type": "response.output_item.added",
            "item": {"type": "image_generation_call"}}
_COMPLETED = {"type": "response.completed", "response": {"id": "r"}}


class GenerateTest(unittest.TestCase):
    """What reaches litellm, and what its event stream becomes."""

    def test_sends_prompt_images_and_the_litellm_key(self):
        reply = mock.MagicMock()
        reply.__enter__.return_value = _events(_STARTED, _IMAGE)
        with mock.patch.dict(os.environ, _KEYS), mock.patch.object(
                server.urllib.request, "urlopen",
                return_value=reply) as urlopen:
            b64 = server._generate("an apple", [("image/png", b"ABC")])
        self.assertEqual(b64, "QUJD")
        req = urlopen.call_args[0][0]
        body = json.loads(req.data)
        self.assertEqual(req.get_header("Authorization"), "Bearer litellm")
        self.assertEqual(body["input"][0]["content"], [
            {"type": "input_text", "text": "an apple"},
            {"type": "input_image",
             "image_url": "data:image/png;base64,QUJD"}])
        self.assertEqual(body["tools"], [
            {"type": "image_generation", "output_format": "jpeg"}])
        self.assertEqual(
            (body["model"], body["stream"], body["instructions"]),
            (server._MODEL, True, server._INSTRUCTIONS))
        self.assertEqual(urlopen.call_args[1], {"timeout": server._TIMEOUT})

    def test_refusal_gives_the_models_text(self):
        with self.assertRaisesRegex(server.BadRequest, "cannot draw"):
            server._read_events(_events(
                {"type": "response.output_text.done",
                 "text": "I cannot draw"}, _COMPLETED))

    def test_failed_reply_gives_its_reason(self):
        for event in (
                {"type": "response.failed", "response": {
                    "id": "r" * 400, "error": {"message": "usage limit"}}},
                {"type": "response.incomplete", "response": {
                    "incomplete_details": {"reason": "usage limit"}}},
                {"type": "error", "error": {"message": "usage limit"}},
                {"type": "error", "message": "usage limit"},
                {"type": "error", "code": "usage limit"}):
            with self.subTest(event=event), self.assertRaisesRegex(
                    ValueError, "usage limit"):
                server._read_events(_events(event))

    def test_reply_that_stops_early_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "stopped"):
            server._read_events(_events(_STARTED))


class HandlerTest(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(os.environ, _KEYS)
        patch.start()
        self.addCleanup(patch.stop)
        self.httpd = server.http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever,
                         daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def post(self, path, body, auth="Bearer caller"):
        conn = http.client.HTTPConnection(*self.httpd.server_address)
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = auth
        conn.request("POST", path, body, headers)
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

    def test_wrong_or_missing_key_is_401_and_makes_no_image(self):
        for auth in ("Bearer no", None):
            with self.subTest(auth=auth), mock.patch.object(
                    server, "_generate") as generate:
                status, _ = self.post("/v1/images/generations",
                                      json.dumps({"prompt": "x"}), auth)
                self.assertEqual(status, 401)
                generate.assert_not_called()

    def test_unreachable_upstream_is_502(self):
        with mock.patch.object(server, "_generate",
                               side_effect=OSError("refused")):
            status, _ = self.post("/v1/images/generations",
                                  json.dumps({"prompt": "an apple"}))
        self.assertEqual(status, 502)


if __name__ == "__main__":
    unittest.main()
