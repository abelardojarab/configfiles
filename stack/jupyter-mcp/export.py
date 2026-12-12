"""export_notebook: a notebook as PDF, HTML, Markdown or a script.

Jupyter converts it (its /nbconvert endpoint, PDF through XeLaTeX). The
notebook is read and sent in the request, after repair(), because cells
the MCP server writes lack fields nbconvert's validation demands. The
result is saved through Jupyter's contents API into EXPORT_DIR, the
folder office-mcp shares from, so office's share_file can link it.
"""
import base64
import datetime
import os
import re
import secrets
import urllib.parse
from typing import Literal

import httpx

# Each format and the extension of what Jupyter returns for it.
_FORMATS = {"pdf": ".pdf", "html": ".html", "markdown": ".md",
            "python": ".py"}
# An image a Markdown cell links by path, in Markdown or HTML syntax.
_LINKED_IMAGE = re.compile(r"!\[[^\]]*\]\(\s*(?:<([^>]+)>|([^)\s]+))"
                           r"|<img\b[^>]*\bsrc=[\"']([^\"']+)")


def _url(path):
    """Return the full Jupyter URL for an API path."""
    return os.environ["JUPYTER_URL"].rstrip("/") + path


def _headers():
    """Return the header that authenticates to Jupyter."""
    return {"Authorization": "token " + os.environ["JUPYTER_TOKEN"]}


def notebook_path(path):
    """Return path relative to Jupyter's root; refuse anything outside."""
    root = os.environ["JUPYTER_ROOT"].rstrip("/") + "/"
    if path.startswith(root):
        path = path[len(root):]
    parts = path.split("/")
    if not path.endswith(".ipynb") or ".." in parts or "" in parts:
        raise ValueError(f"not a notebook under {root}: {path}")
    return path


def repair(notebook):
    """Fill in the cell fields nbformat requires, where missing."""
    for cell in notebook.get("cells", []):
        if cell.get("cell_type") == "code":
            cell.setdefault("execution_count", None)
            cell.setdefault("outputs", [])
        cell.setdefault("metadata", {})
    return notebook


def linked_images(notebook):
    """Return the files Markdown cells link as images by relative path.

    The notebook is sent to Jupyter without its folder, so these are
    left out of the export; embedded outputs and URLs are not affected.
    Inline links and quoted <img src> are found; reference-style links
    are not.
    """
    found = []
    for cell in notebook.get("cells", []):
        if cell.get("cell_type") != "markdown":
            continue
        source = cell.get("source", "")
        if isinstance(source, list):
            source = "".join(source)
        for match in _LINKED_IMAGE.finditer(source):
            link = next(group for group in match.groups() if group)
            if (not re.match(r"[a-z][a-z0-9+.-]*:|/", link, re.I)
                    and link not in found):
                found.append(link)
    return found


def saved_name(disposition, notebook, stamp, suffix):
    """Return a new stamp-stem-random name with Jupyter's extension.

    The random part keeps two exports in the same second (or of
    notebooks whose names slug alike) from replacing each other, which
    office's share_file relies on.
    """
    match = re.search(r"filename\*=utf-8''([^;]+)", disposition or "")
    if match:
        suffix = os.path.splitext(urllib.parse.unquote(match.group(1)))[1]
    stem = os.path.splitext(os.path.basename(notebook))[0]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-.")[:60]
    return f"{stamp}-{slug or 'notebook'}-{secrets.token_hex(3)}{suffix}"


async def export_notebook(
        path: str,
        file_format: Literal["pdf", "html", "markdown", "python"] = "pdf",
) -> str:
    """Export a notebook as PDF, HTML, Markdown or a Python script.

    path is relative to Jupyter's root (~/workspace) or absolute under
    it. Outputs are included as saved in the notebook; images that
    Markdown cells link by relative path are not, and the result names
    them. When the result has separate output files, such as Markdown
    with plots, it is saved as one .zip. The file goes under
    agent-files; call office's share_file on the returned path for a
    link.
    """
    rel = notebook_path(path)
    quoted = urllib.parse.quote(rel)
    async with httpx.AsyncClient(headers=_headers(), timeout=300) as client:
        model = await client.get(_url(f"/api/contents/{quoted}"),
                                 params={"content": "1", "type": "notebook"})
        if model.status_code != 200:
            raise ValueError(f"Jupyter could not open {rel} "
                             f"({model.status_code}): {model.text[:500]}")
        notebook = model.json()["content"]
        missing = linked_images(notebook)
        converted = await client.post(
            _url(f"/nbconvert/{file_format}"),
            json={"name": os.path.basename(rel),
                  "content": repair(notebook)})
        if converted.status_code != 200:
            raise ValueError(f"Jupyter could not convert {rel} "
                             f"({converted.status_code}): "
                             f"{converted.text[-1500:]}")
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        name = saved_name(converted.headers.get("content-disposition"),
                          rel, stamp, _FORMATS[file_format])
        target = f"{os.environ['EXPORT_DIR']}/{name}"
        saved = await client.put(
            _url("/api/contents/" + urllib.parse.quote(target)),
            json={"type": "file", "format": "base64",
                  "content": base64.b64encode(converted.content).decode()})
        if saved.status_code not in (200, 201):
            raise ValueError(f"saving {target} failed "
                             f"({saved.status_code}): {saved.text[:500]}")
    root = os.environ["JUPYTER_ROOT"].rstrip("/")
    note = ("" if not missing else
            " Not included (linked by relative path): "
            + ", ".join(missing) + ".")
    return (f"Saved: {root}/{target} ({len(converted.content)} bytes). "
            "Use share_file (office) on this path for a link." + note)
