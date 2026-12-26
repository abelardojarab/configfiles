"""MCP server that makes images and documents for the chat apps.

LibreChat, OpenHands and Hermes call it over streamable HTTP. Every
file it makes is written under _OUT_DIR in ~/workspace, at the path
all three apps (and code-server) mount, so a reply can name it. When
a Nextcloud app password is set, the file is also uploaded to
_NC_FOLDER and a public share link is returned; without one, files
stay local.

Only files under _OUT_DIR are shared, and only files from there are
ever read for a document: images in Markdown, images and data files
named in a LaTeX or gnuplot job, and files to convert. For
docx and html, pandoc runs here (sandboxed, without this server's
secrets) with images inlined as data: URIs and YAML metadata, raw
HTML and attribute syntax off. Everything that can read files or run
commands on its own (LuaLaTeX, gnuplot, LibreOffice) runs in the
office-render container, which holds nothing else and has no network
but this server's; it receives only the files listed above.

Images come from the image-gen service (stack/image-gen); PDFs,
charts, plots and conversions from office-render (stack/office-render).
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
# A ToolError's message reaches the caller; any other exception shows
# only "Error executing tool <name>".
from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)

_WORKSPACE = Path("/home/abelardojara/workspace")
_OUT_DIR = _WORKSPACE / "agent-files"
_IMAGE_GEN = "http://image-gen:8000/v1/images"
_RENDER = "http://office-render:8000/render"
_IMAGE_KEY = os.environ.get("CLI_PROXY_API_KEY", "")
_NC_URL = os.environ.get("NEXTCLOUD_URL", "").rstrip("/")
_NC_USER = os.environ.get("NEXTCLOUD_USER", "")
_NC_PASSWORD = os.environ.get("NEXTCLOUD_APP_PASSWORD", "")
_NC_FOLDER = "Agent Files"
_TIMEOUT = 300
_PANDOC_TIMEOUT = 120
# Markdown in: raw HTML, YAML or title-block metadata and attribute
# syntax ({src=...} on spans, divs, headings, links, code) off, since
# each can name a file to load; raw TeX off, so a stray backslash
# (C:\Users) is text, not a command that stops LuaLaTeX ($...$ math is
# separate and stays on); lists may follow a line of text without a
# blank line, as chat models write them.
_PANDOC_FROM = ("markdown-raw_html-raw_tex-raw_attribute-yaml_metadata_block"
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
    """Resolve a path; raise ToolError unless it is a file under root."""
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ToolError(f"not a file under {root}: {path}")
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
    """Upload a file from _OUT_DIR to Nextcloud and return its link.

    A picture gets a second line, which embeds it in a chat: the link opens
    a page, not an image.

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
        url = json.loads(reply)["ocs"]["data"]["url"]
        line = "Link: " + url  # Not an f-string: None must raise.
        if _image_format(path.read_bytes()):
            line += ("\nTo show it in a chat, copy this: "
                     f"![picture]({url}/preview)")
        return line
    except (OSError, http.client.HTTPException, LookupError, TypeError,
            ValueError) as err:
        return f"Link: none (Nextcloud upload failed: {err})"


def _image_request(route, data, content_type):
    """Call image-gen and return the image bytes it made.

    Raises ToolError with image-gen's message when it refuses, and
    when it is unreachable or times out.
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
        raise ToolError(f"image-gen {err.code}: {detail}") from err
    except OSError as err:  # refused, reset or timed out
        raise ToolError(f"image-gen unreachable or timed out: {err}"
                        ) from err
    return base64.b64decode(b64)


def _image_reply(data, name):
    """Save image bytes under their real format, share, build the reply."""
    kind = _image_format(data) or "jpeg"
    path = _out_path(name, ".jpg" if kind == "jpeg" else f".{kind}")
    path.write_bytes(data)
    return [f"Saved: {path}\n{_share(path)}", Image(data=data, format=kind)]


def _run_pandoc(args, stdin):
    """Run pandoc in _PANDOC_ENV and return its output.

    Raises ToolError with pandoc's own message if it fails, and when
    it runs past _PANDOC_TIMEOUT seconds.
    """
    try:
        return subprocess.run(["pandoc", *args], input=stdin, check=True,
                              capture_output=True, timeout=_PANDOC_TIMEOUT,
                              env=_PANDOC_ENV).stdout
    except subprocess.CalledProcessError as err:
        detail = err.stderr.decode(errors="replace").strip()[:300]
        raise ToolError(f"pandoc failed: {detail}") from err
    except subprocess.TimeoutExpired:
        raise ToolError(f"pandoc took over {_PANDOC_TIMEOUT}s") from None


def _image_nodes(ast):
    """Yield every Image node of a pandoc JSON document."""
    stack = [ast]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            if node.get("t") == "Image":
                yield node
            stack.extend(node.values())


def _parse_markdown(markdown, for_pdf=False):
    """Parse Markdown to pandoc JSON; return it and its images.

    Each image target becomes a plain name (img-1.png, ...) and the
    returned dict maps those names to the image bytes. Raises ToolError
    for an image that is not a PNG, JPEG or WebP file under _OUT_DIR
    (only PNG and JPEG when for_pdf, since LuaLaTeX cannot read WebP).
    """
    ast = json.loads(_run_pandoc(["--sandbox", "-f", _PANDOC_FROM,
                                  "-t", "json"], markdown.encode()))
    images = {}
    for node in _image_nodes(ast):
        target = node["c"][2][0]
        data = _file_under(target, _OUT_DIR).read_bytes()
        kind = _image_format(data)
        if kind is None:
            raise ToolError(f"not an image: {target}")
        if for_pdf and kind == "webp":
            raise ToolError(f"a pdf cannot hold a WebP image: {target}; "
                            "use a PNG or JPEG")
        name = f"img-{len(images) + 1}.{kind}"
        images[name] = data
        node["c"][2][0] = name
    return ast, images


def _inline(ast, images):
    """Return pandoc JSON bytes with image names replaced by data URIs."""
    for node in _image_nodes(ast):
        name = node["c"][2][0]
        kind = name.rsplit(".", 1)[1]
        b64 = base64.b64encode(images[name]).decode()
        node["c"][2][0] = f"data:image/{kind};base64,{b64}"
    return json.dumps(ast).encode()


def _inputs(paths):
    """Read files under _OUT_DIR for a render job, keyed by base name.

    Raises ToolError for a path outside _OUT_DIR or two files with the
    same name.
    """
    files = {}
    for path in paths:
        source = _file_under(path, _OUT_DIR)
        if source.name in files:
            raise ToolError(f"two input files named {source.name}")
        files[source.name] = source.read_bytes()
    return files


def _render(job, files=None):
    """Run a job in office-render; return the output's bytes and notes.

    The notes are LaTeX's "Missing character" warnings, text a font
    lacked and left out, for the reply to pass on. Raises ToolError
    with office-render's reason and the end of the tool's log (a LaTeX
    error, say) when the job fails or office-render cannot be reached.
    """
    job = dict(job, files={name: base64.b64encode(data).decode()
                           for name, data in (files or {}).items()})
    req = urllib.request.Request(
        _RENDER, data=json.dumps(job).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            reply = json.load(resp)
    except urllib.error.HTTPError as err:
        try:
            reply = json.loads(err.read())
            detail = f"{reply['error']}\n{reply.get('log', '')[-1500:]}"
        except (ValueError, LookupError):
            detail = f"HTTP {err.code}"
        raise ToolError(f"office-render: {detail}") from err
    except OSError as err:  # refused, reset or timed out
        raise ToolError(f"office-render unreachable or timed out: {err}"
                        ) from err
    missing = re.findall(r"Missing character: [^\n]*", reply.get("log", ""))
    return base64.b64decode(reply["b64"]), list(dict.fromkeys(missing))[:5]


def _file_reply(rendered, name, suffix):
    """Save a rendered file, share it, and build the tool's reply list.

    rendered is what _render returned. Any notes are added to the text,
    and a PNG comes back as an image too, so the chat can show it.
    """
    data, notes = rendered
    path = _out_path(name, suffix)
    path.write_bytes(data)
    text = f"Saved: {path}\n{_share(path)}"
    if notes:
        text += ("\nWarning, the font lacked some characters, left out:\n"
                 + "\n".join(notes))
    reply = [text]
    if suffix == ".png":
        reply.append(Image(data=data, format="png"))
    return reply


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
        raise ToolError(f"not a PNG, JPEG or WebP image: {image_path}")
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

    Use Markdown headings, lists and tables; $...$ and $$...$$ are LaTeX
    math, typeset properly in the pdf. A title, if given, is shown at
    the top. Images may only be files under /home/abelardojara/
    workspace/agent-files, such as ones generate_image or make_chart
    saved (PNG or JPEG for a pdf; WebP too otherwise). Raw LaTeX
    commands are text. The pdf is typeset with LuaLaTeX. Returns the
    saved path and a share link.
    """
    ast, images = _parse_markdown(markdown, for_pdf=file_format == "pdf")
    name = filename or title or "document"
    if file_format == "pdf":
        rendered = _render({"job": "markdown", "to": "pdf", "title": title,
                            "source": json.dumps(ast)}, images)
        return _file_reply(rendered, name, ".pdf")[0]
    path = _out_path(name, f".{file_format}")
    if file_format == "md":
        heading = f"# {title}\n\n" if title else ""
        path.write_text(heading + markdown, encoding="utf-8")
        return f"Saved: {path}\n{_share(path)}"
    ast = _inline(ast, images)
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
        path.write_bytes(_run_pandoc(["--sandbox", "-f", "json", "-t",
                                      "html", "--standalone", *meta], ast))
    return f"Saved: {path}\n{_share(path)}"


@mcp.tool()
def render_latex(latex: str, output: Literal["pdf", "png"] = "pdf",
                 input_files: list[str] | None = None,
                 filename: str = "") -> list:
    """Typeset a complete LaTeX document with LuaLaTeX.

    Use for equations, TikZ diagrams and pgfplots charts. For a picture
    alone use \\documentclass[tikz]{standalone} and output png (the
    first page, 200 dpi). input_files are absolute paths under
    /home/abelardojara/workspace/agent-files (images, data) whose names
    use only letters, digits, dot, dash and underscore; refer to them
    by base name, as in \\includegraphics{chart.png}. Shell escape is
    off. On an error, the message ends with LaTeX's log.
    """
    rendered = _render({"job": "latex", "to": output, "source": latex},
                       _inputs(input_files or []))
    return _file_reply(rendered, filename or "latex", f".{output}")


@mcp.tool()
def make_chart(chart: Literal["line", "bar", "barh", "scatter", "area",
                              "pie", "hist"],
               csv: str, x: str = "", y: list[str] | None = None,
               title: str = "", xlabel: str = "", ylabel: str = "",
               stacked: bool = False, log_y: bool = False,
               output: Literal["png", "svg", "pdf"] = "png",
               filename: str = "") -> list:
    """Draw a chart from CSV data (first row the header) with matplotlib.

    x is the column for the x axis (default: the first), y the columns
    to plot (default: the rest); a hist ignores x and plots y, by
    default every numeric column. A pie plots one y column. Returns the
    path and link, and the image for png. Embed a png in make_document
    as ![caption](path).
    """
    spec = {"chart": chart, "csv": csv, "x": x, "y": y or [],
            "title": title, "xlabel": xlabel, "ylabel": ylabel,
            "stacked": stacked, "logy": log_y}
    rendered = _render({"job": "chart", "to": output,
                        "source": json.dumps(spec)})
    return _file_reply(rendered, filename or title or "chart", f".{output}")


@mcp.tool()
def render_gnuplot(script: str, output: Literal["png", "svg", "pdf"] = "png",
                   data: str = "", input_files: list[str] | None = None,
                   filename: str = "") -> list:
    """Run a gnuplot script, with the terminal and output set for you.

    A script that sets its own output or terminal fails. data, if
    given, is saved as data.dat for the script to plot (plot 'data.dat'
    using 1:2 with lines). input_files are absolute paths under
    /home/abelardojara/workspace/agent-files whose names use only
    letters, digits, dot, dash and underscore, read by base name.
    Returns the path and link, and the image for png.
    """
    files = _inputs(input_files or [])
    if data:
        if "data.dat" in files:
            raise ToolError("pass data or an input file named data.dat, "
                            "not both")
        files["data.dat"] = data.encode()
    rendered = _render({"job": "gnuplot", "to": output, "source": script},
                       files)
    return _file_reply(rendered, filename or "plot", f".{output}")


@mcp.tool()
def convert_document(path: str,
                     to: Literal["pdf", "docx", "odt", "rtf", "txt", "xlsx",
                                 "ods", "csv", "pptx", "odp"]
                     ) -> str:
    """Convert an office file (docx, xlsx, pptx, odt, csv...) to another.

    LibreOffice does the conversion. path is an absolute path under
    /home/abelardojara/workspace/agent-files. Returns the new file's
    path and link.
    """
    source = _file_under(path, _OUT_DIR)
    # Sent under a fixed name, so any file name works ("My report.docx").
    suffix = re.sub(r"[^a-z0-9.]", "", source.suffix.lower())
    files = {"input" + suffix: source.read_bytes()}
    rendered = _render({"job": "convert", "to": to}, files)
    return _file_reply(rendered, source.name, f".{to}")[0]


@mcp.tool()
def share_file(path: str) -> str:
    """Share a file saved under agent-files via Nextcloud.

    path is the absolute path of a file there, whichever server's tool
    returned it. Returns the link line.
    """
    return _share(_file_under(path, _OUT_DIR))


if __name__ == "__main__":
    mcp.run("streamable-http", host="0.0.0.0", port=8000)
