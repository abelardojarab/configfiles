"""MCP server that makes images and documents for the chat apps.

LibreChat, OpenHands and Hermes call it over streamable HTTP. Every
file it makes is written under _OUT_DIR in ~/workspace, at the path
all three apps (and code-server) mount, so a reply can name it. When
a Nextcloud app password is set, the file is also uploaded to
_NC_FOLDER and a public share link is returned; without one, files
stay local.

Only files under _OUT_DIR are shared. Documents cannot read other
files: images must come from _OUT_DIR and are inlined as data: URIs
before rendering; YAML metadata, raw HTML and attribute syntax are
off; pandoc never embeds resources and runs sandboxed for html and
pdf, without this server's secrets; WeasyPrint fetches only data:.

Images come from the image-gen service (stack/image-gen), documents
from pandoc (docx, html) and WeasyPrint (pdf).
"""

import base64
import datetime
import http.client
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import Image, MCPServer

_WORKSPACE = Path("/home/abelardojara/workspace")
_OUT_DIR = _WORKSPACE / "agent-files"
_IMAGE_GEN = "http://image-gen:8000/v1/images"
_IMAGE_KEY = os.environ.get("CLI_PROXY_API_KEY", "")
_NC_URL = os.environ.get("NEXTCLOUD_URL", "").rstrip("/")
_NC_USER = os.environ.get("NEXTCLOUD_USER", "")
_NC_PASSWORD = os.environ.get("NEXTCLOUD_APP_PASSWORD", "")
_NC_FOLDER = "Agent Files"
_TIMEOUT = 300
# Markdown in: raw HTML, YAML or title-block metadata and attribute
# syntax ({src=...} on spans, divs, headings, links, code) off, since
# each can name a file to load; lists may follow a line of text without
# a blank line, as chat models write them.
_PANDOC_FROM = ("markdown-raw_html-raw_attribute-yaml_metadata_block"
                "-pandoc_title_block-link_attributes-bracketed_spans"
                "-fenced_divs-native_divs-native_spans-header_attributes"
                "-inline_code_attributes-fenced_code_attributes"
                "+lists_without_preceding_blankline")
# pandoc gets no API key or Nextcloud password, whatever it is asked to read.
_PANDOC_ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "HOME": "/tmp"}
# First bytes of each image format image-gen may return.
_IMAGE_MAGIC = ((b"\x89PNG", "png"), (b"\xff\xd8\xff", "jpeg"),
                (b"RIFF", "webp"))

mcp = MCPServer(
    "office",
    instructions=(
        "Makes images and documents. Each tool saves the file under "
        f"{_OUT_DIR} and, when Nextcloud is set up, returns a share "
        "link. Always give the user the path and the link it returns."),
)


def _out_path(name, suffix):
    """Return a new, unused file path in _OUT_DIR for a name hint."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(name or "file").stem)
    slug = slug.strip("-.")[:60] or "file"
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    _OUT_DIR.mkdir(parents=True, exist_ok=True)
    path, count = _OUT_DIR / f"{stamp}-{slug}{suffix}", 1
    while path.exists():
        count += 1
        path = _OUT_DIR / f"{stamp}-{slug}-{count}{suffix}"
    return path


def _file_under(path, root):
    """Resolve a path; raise ValueError unless it is a file under root."""
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError(f"not a file under {root}: {path}")
    return resolved


def _image_format(data):
    """Return png, jpeg or webp from an image's first bytes, or None."""
    for magic, name in _IMAGE_MAGIC:
        if data.startswith(magic):
            return name
    return None


def _nc_request(method, url, data=None, headers=None):
    """Send one authenticated request to Nextcloud and return the body."""
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=headers or {})
    token = f"{_NC_USER}:{_NC_PASSWORD}".encode()
    req.add_header("Authorization",
                   "Basic " + base64.b64encode(token).decode())
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return resp.read()


def _share(path):
    """Upload a file from _OUT_DIR to Nextcloud and return its link line.

    Never raises, so a Nextcloud problem does not lose a file that was
    already made: the line says why there is no link instead. _OUT_DIR
    names are unique, so an upload never replaces another file.
    """
    if not (_NC_URL and _NC_USER and _NC_PASSWORD):
        return "Link: none (Nextcloud is not configured)"
    dav = f"{_NC_URL}/remote.php/dav/files/{urllib.parse.quote(_NC_USER)}"
    folder = urllib.parse.quote(_NC_FOLDER)
    try:
        try:
            _nc_request("MKCOL", f"{dav}/{folder}")
        except urllib.error.HTTPError as err:
            if err.code != 405:  # 405: the folder already exists
                raise
        _nc_request("PUT", f"{dav}/{folder}/{urllib.parse.quote(path.name)}",
                    data=path.read_bytes())
        body = urllib.parse.urlencode(
            {"path": f"/{_NC_FOLDER}/{path.name}", "shareType": 3}).encode()
        reply = _nc_request(
            "POST",
            f"{_NC_URL}/ocs/v2.php/apps/files_sharing/api/v1/shares"
            "?format=json",
            data=body,
            headers={"OCS-APIRequest": "true",
                     "Content-Type": "application/x-www-form-urlencoded"})
        return "Link: " + json.loads(reply)["ocs"]["data"]["url"]
    except (OSError, http.client.HTTPException, LookupError, TypeError,
            ValueError) as err:
        return f"Link: none (Nextcloud upload failed: {err})"


def _image_request(route, data, content_type):
    """Call image-gen and return the image bytes it made.

    Raises ValueError with image-gen's message when it refuses.
    """
    req = urllib.request.Request(
        f"{_IMAGE_GEN}/{route}", data=data, method="POST",
        headers={"Content-Type": content_type,
                 "Authorization": f"Bearer {_IMAGE_KEY}"})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            b64 = json.load(resp)["data"][0]["b64_json"]
    except urllib.error.HTTPError as err:
        detail = err.read().decode(errors="replace")[:300]
        raise ValueError(f"image-gen {err.code}: {detail}") from err
    return base64.b64decode(b64)


def _image_reply(data, name):
    """Save image bytes under their real format, share, build the reply."""
    kind = _image_format(data) or "jpeg"
    path = _out_path(name, ".jpg" if kind == "jpeg" else f".{kind}")
    path.write_bytes(data)
    return [f"Saved: {path}\n{_share(path)}", Image(data=data, format=kind)]


def _run_pandoc(args, stdin):
    """Run pandoc in _PANDOC_ENV and return its output.

    Raises ValueError with pandoc's own message if it fails.
    """
    try:
        return subprocess.run(["pandoc", *args], input=stdin, check=True,
                              capture_output=True, timeout=120,
                              env=_PANDOC_ENV).stdout
    except subprocess.CalledProcessError as err:
        detail = err.stderr.decode(errors="replace").strip()[:300]
        raise ValueError(f"pandoc failed: {detail}") from err


def _inline_images(markdown):
    """Parse Markdown to pandoc JSON with every image inlined as data:.

    Raises ValueError for an image that is not a PNG, JPEG or WebP file
    under _OUT_DIR, so every image a renderer sees is inline data.
    """
    ast = json.loads(_run_pandoc(["--sandbox", "-f", _PANDOC_FROM,
                                  "-t", "json"], markdown.encode()))
    stack = [ast]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            if node.get("t") == "Image":
                image = _file_under(node["c"][2][0], _OUT_DIR).read_bytes()
                kind = _image_format(image)
                if kind is None:
                    raise ValueError(f"not an image: {node['c'][2][0]}")
                b64 = base64.b64encode(image).decode()
                node["c"][2][0] = f"data:image/{kind};base64,{b64}"
            stack.extend(node.values())
    return json.dumps(ast).encode()


@mcp.tool()
def generate_image(prompt: str,
                   orientation: Literal["square", "landscape",
                                        "portrait"] = "square",
                   filename: str = "") -> list:
    """Generate an image from a text description.

    Returns the saved path, a share link when Nextcloud is set up, and
    the image itself.
    """
    size = {"landscape": "1536x1024", "portrait": "1024x1536"}.get(
        orientation, "1024x1024")
    data = _image_request(
        "generations", json.dumps({"prompt": prompt, "size": size}).encode(),
        "application/json")
    return _image_reply(data, filename or prompt)


@mcp.tool()
def edit_image(image_path: str, prompt: str, filename: str = "") -> list:
    """Change an existing PNG, JPEG or WebP image as the prompt describes.

    image_path is an absolute path under /home/abelardojara/workspace,
    such as one an earlier call saved. Returns the new image's path,
    link and image.
    """
    source = _file_under(image_path, _WORKSPACE)
    image = source.read_bytes()
    kind = _image_format(image)
    if kind is None:
        raise ValueError(f"not a PNG, JPEG or WebP image: {image_path}")
    boundary = "office-mcp-boundary"
    form = (f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="prompt"\r\n\r\n').encode() + prompt.encode() + (
            f"\r\n--{boundary}\r\nContent-Disposition: form-data; "
            f'name="image[]"; filename="{source.name}"\r\n'
            f"Content-Type: image/{kind}\r\n\r\n").encode()
    form += image + f"\r\n--{boundary}--\r\n".encode()
    data = _image_request("edits", form,
                          f"multipart/form-data; boundary={boundary}")
    return _image_reply(data, filename or source.stem + "-edited")


@mcp.tool()
def make_document(markdown: str,
                  file_format: Literal["docx", "pdf", "html", "md"],
                  title: str = "", filename: str = "") -> str:
    """Write Markdown out to a docx, pdf, html or md file.

    Use Markdown headings, lists and tables. A title, if given, is shown
    at the top. Images may only be files saved by generate_image or
    edit_image (absolute paths under /home/abelardojara/workspace/
    agent-files). Returns the saved path and a share link.
    """
    ast = _inline_images(markdown)
    path = _out_path(filename or title or "document", f".{file_format}")
    if file_format == "md":
        heading = f"# {title}\n\n" if title else ""
        path.write_text(heading + markdown, encoding="utf-8")
        return f"Saved: {path}\n{_share(path)}"
    meta = ["--metadata", f"pagetitle={title or path.stem}"]
    if title:
        meta += ["--metadata", f"title={title}"]
    if file_format == "docx":
        # No --sandbox: pandoc 3.1 then cannot read its own docx template.
        # Images, the only files docx output reads, are data: by now.
        path.write_bytes(_run_pandoc(["-f", "json", "-t", "docx", *meta],
                                     ast))
    else:
        # No --embed-resources: images are data: already, and it would
        # inline whatever file any src-like attribute names.
        html = _run_pandoc(["--sandbox", "-f", "json", "-t", "html",
                            "--standalone", *meta], ast)
        if file_format == "html":
            path.write_bytes(html)
        else:
            from weasyprint import HTML, URLFetcher  # slow; PDFs only
            HTML(string=html.decode(), url_fetcher=URLFetcher(
                allowed_protocols=("data",))).write_pdf(str(path))
    return f"Saved: {path}\n{_share(path)}"


@mcp.tool()
def share_file(path: str) -> str:
    """Share a file this server saved (under agent-files) via Nextcloud.

    path is the absolute path a tool returned. Returns the link line.
    """
    return _share(_file_under(path, _OUT_DIR))


if __name__ == "__main__":
    mcp.run("streamable-http", host="0.0.0.0", port=8000)
