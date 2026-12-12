"""OpenAI images API in front of cli-proxy-api's Gemini image model.

LibreChat's image tools (image_gen_oai, image_edit_oai) call
POST /v1/images/generations and /v1/images/edits and read
data[0].b64_json. cli-proxy-api only serves gpt-image-* models there,
and returns Gemini images from /v1/chat/completions in a nonstandard
message.images field that LibreChat's chat view ignores. This server
turns one into the other. It holds no key: the caller's Authorization
header goes to cli-proxy-api unchanged. Standard library only.

Of the request's options only prompt, the edit images and size are
used: a non-square size becomes an orientation hint in the prompt.
model, n, quality, background and output_format are ignored; the
model is always _MODEL and the reply is one image, usually JPEG.
"""

import base64
import email.parser
import email.policy
import http.client
import http.server
import json
import time
import urllib.error
import urllib.request

_UPSTREAM = "http://cli-proxy-api:8317/v1/chat/completions"
_MODEL = "gemini-nano-banana-3"
_TIMEOUT = 300


class BadRequest(Exception):
    """A request or model reply the caller cannot retry its way past."""


def _orientation_hint(size):
    """Return a prompt sentence for a non-square size such as 1536x1024."""
    try:
        width, height = (int(side) for side in str(size).lower().split("x"))
    except ValueError:
        return ""
    if width > height:
        return " Use a landscape (wide) composition."
    if height > width:
        return " Use a portrait (tall) composition."
    return ""


def _generate(auth, prompt, images):
    """Return one image's base64 from the model; images are (mime, bytes).

    Raises BadRequest when the model answers without an image, and lets
    urllib.error.HTTPError from cli-proxy-api propagate.
    """
    content = [{"type": "text", "text": prompt}]
    for mime, data in images:
        b64 = base64.b64encode(data).decode()
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"}})
    body = json.dumps({"model": _MODEL,
                       "messages": [{"role": "user", "content": content}]})
    req = urllib.request.Request(
        _UPSTREAM, body.encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization": auth})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        choices = json.load(resp)["choices"]
    if not choices:  # a blocked prompt can come back with no candidate
        raise BadRequest("model returned no image (no choices)")
    msg = choices[0]["message"]
    for part in msg.get("images") or []:
        url = part.get("image_url", {}).get("url", "")
        if url.startswith("data:") and "," in url:
            return url.split(",", 1)[1]
    text = (msg.get("content") or "").strip()
    raise BadRequest(f"model returned no image: {text[:300]}")


def _parse_edit_form(content_type, raw):
    """Parse prompt, size and image files from a multipart/form-data body.

    Text fields are decoded as UTF-8: LibreChat's FormData sends them
    without a charset, which the email parser would read as ASCII.
    """
    head = f"Content-Type: {content_type}\r\n\r\n".encode()
    form = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        head + raw)
    fields, images = {}, []
    for part in form.iter_parts():
        name = part.get_param("name", header="content-disposition") or ""
        data = part.get_payload(decode=True) or b""
        if name.startswith("image"):
            images.append((part.get_content_type(), data))
        else:
            fields[name] = data.decode("utf-8", errors="replace").strip()
    return fields.get("prompt", ""), fields.get("size", ""), images


def _parse_request(path, content_type, raw):
    """Return (prompt, images) for a request, or raise BadRequest."""
    if path.endswith("/images/generations"):
        try:
            req = json.loads(raw)
        except ValueError as err:
            raise BadRequest(f"body is not JSON: {err}") from err
        prompt, size, images = req.get("prompt", ""), req.get("size"), []
    else:
        prompt, size, images = _parse_edit_form(content_type, raw)
        if not images:
            raise BadRequest("no image to edit")
    if not prompt:
        raise BadRequest("no prompt")
    return prompt + _orientation_hint(size), images


class Handler(http.server.BaseHTTPRequestHandler):
    def reply(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            self.reply(200, {"ok": True, "model": _MODEL})
        else:
            self.reply(404, {"error": {"message": "not found"}})

    def do_POST(self):
        """Answer an images request with one generated image.

        200 with data[0].b64_json; 404 for another path; 411 without a
        valid Content-Length; 400 for a bad request or a reply without
        an image; cli-proxy-api's own error status passed through; 502
        when it is unreachable, times out or its reply is malformed.
        """
        path = self.path.split("?", 1)[0].rstrip("/")
        if not path.endswith(("/images/generations", "/images/edits")):
            return self.reply(404, {"error": {"message": "not found"}})
        # 4xx where a retry cannot help: the OpenAI client retries 5xx.
        try:
            length = int(self.headers["Content-Length"])
        except (TypeError, ValueError):
            return self.reply(411, {"error": {"message": "length required"}})
        raw = self.rfile.read(length)
        auth = self.headers.get("Authorization", "")
        try:
            prompt, images = _parse_request(
                path, self.headers.get("Content-Type", ""), raw)
            b64 = _generate(auth, prompt, images)
        except BadRequest as err:
            return self.reply(400, {"error": {"message": str(err)}})
        except urllib.error.HTTPError as err:
            detail = err.read().decode(errors="replace")[:500]
            return self.reply(err.code, {"error": {"message": detail}})
        except (OSError, LookupError, ValueError,
                http.client.HTTPException) as err:
            return self.reply(502, {"error": {"message": str(err)}})
        self.reply(200, {"created": int(time.time()),
                         "data": [{"b64_json": b64}]})


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(
        ("0.0.0.0", 8000), Handler).serve_forever()
