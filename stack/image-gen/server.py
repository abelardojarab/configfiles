"""OpenAI images API backed by the ChatGPT plan's image generation.

LibreChat's image tools (image_gen_oai, image_edit_oai) and office-mcp
call POST /v1/images/generations and /v1/images/edits and read
data[0].b64_json. The ChatGPT plan has no such API: its models make
images with the image_generation tool of the Responses API, which
litellm's chatgpt/* routes reach with the plan's sign-in. This server
turns one into the other. Images count against the plan's limits; no
OpenAI API credits are used. Standard library only.

Callers send IMAGE_GEN_KEY as their bearer token; LITELLM_MASTER_KEY
goes to litellm. Of the request's options only prompt, the edit images
and size are used. The plan ignores the tool's size option (seen
2026-12-30), so a size becomes an orientation hint in the prompt. The
reply is one JPEG.
"""

import base64
import email.parser
import email.policy
import hmac
import http.client
import http.server
import json
import os
import time
import urllib.error
import urllib.request

_UPSTREAM = "http://litellm-claude-proxy:4000/v1/responses"
_MODEL = "gpt-6-luna"  # calls the tool; the plan picks the image model
_TIMEOUT = 280  # seconds without an event from the model
_INSTRUCTIONS = (
    "Call the image_generation tool exactly once to make or edit the image "
    "the user describes. Pass on the description faithfully. If you cannot, "
    "say why in one sentence.")


class BadRequest(Exception):
    """A request or model reply the caller cannot retry its way past."""


def _orientation_hint(size):
    """Return a prompt sentence for the shape of a size such as 1536x1024."""
    try:
        width, height = (int(side) for side in str(size).lower().split("x"))
    except ValueError:
        return ""
    if width > height:
        return " Use a landscape (wide) composition."
    if height > width:
        return " Use a portrait (tall) composition."
    return " Use a square composition."


def _reason(event):
    """Return the message of an error, response.failed or .incomplete event."""
    response = event.get("response") or {}
    error = response.get("error") or event.get("error") or event
    details = response.get("incomplete_details") or {}
    return (error.get("message") or details.get("reason")
            or json.dumps(event)[:300])


def _read_events(lines):
    """Return the image's base64 from a Responses API event stream.

    Raises BadRequest with the model's text when it finished without an
    image, and ValueError when the stream reports an error or stops early.
    """
    text = ""
    for line in lines:
        if not line.startswith(b"data: {"):
            continue
        event = json.loads(line[len(b"data: "):])
        kind = event.get("type")
        if kind in ("error", "response.failed", "response.incomplete"):
            raise ValueError(f"image failed: {_reason(event)}")
        if kind == "response.output_text.done":
            text = event.get("text", "")
        item = event.get("item") or {}
        if item.get("type") == "image_generation_call" and item.get("result"):
            return item["result"]
        if kind == "response.completed":
            raise BadRequest(f"model returned no image: {text.strip()[:300]}")
    raise ValueError("the reply stopped before an image")


def _generate(prompt, images):
    """Return one image's base64 from the model; images are (mime, bytes).

    Raises as _read_events, and lets urllib.error.HTTPError from litellm
    propagate.
    """
    content = [{"type": "input_text", "text": prompt}]
    for mime, data in images:
        b64 = base64.b64encode(data).decode()
        content.append({"type": "input_image",
                        "image_url": f"data:{mime};base64,{b64}"})
    body = json.dumps({
        "model": _MODEL, "stream": True, "instructions": _INSTRUCTIONS,
        "input": [{"role": "user", "content": content}],
        "tools": [{"type": "image_generation", "output_format": "jpeg"}]})
    req = urllib.request.Request(
        _UPSTREAM, body.encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization":
                 f"Bearer {os.environ['LITELLM_MASTER_KEY']}"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return _read_events(resp)


def _allowed(auth):
    """Return whether an Authorization header carries IMAGE_GEN_KEY."""
    return hmac.compare_digest(
        auth.encode(), f"Bearer {os.environ['IMAGE_GEN_KEY']}".encode())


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
        valid Content-Length; 401 without IMAGE_GEN_KEY; 400 for a bad
        request or a reply without an image; litellm's own error status
        passed through; 502 when it is unreachable, times out or its
        reply is malformed.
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
        if not _allowed(self.headers.get("Authorization", "")):
            return self.reply(401, {"error": {"message": "wrong key"}})
        try:
            prompt, images = _parse_request(
                path, self.headers.get("Content-Type", ""), raw)
            b64 = _generate(prompt, images)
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
