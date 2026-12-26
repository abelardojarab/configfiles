"""MCP server that takes a 3D model to the QIDI i-fast printer.

It exchanges files with the _NC_FOLDER folder in the user's Nextcloud,
slices with the user's own Cura and profiles (cura.py) and controls the
printer (qidi.py). openscad-mcp designs the parts; the two share _ROOT, at
the path every app mounts, so a reply can name a file.

Thingiverse and Printables let only a person download, so the user puts
those files in _NC_FOLDER and fetch_model takes them from there. It also
downloads direct links, through browser-gateway, which reaches public
addresses only.

Only G-code this server sliced is sent to the printer: G-code can set any
temperature and move. So it stays in _GCODE, a volume that no other
container has; the user gets a copy in Nextcloud.
"""

# The host's pylint knows neither Literal nor a tuple of exceptions.
# pylint: disable=unsubscriptable-object,catching-non-exception

import base64
import contextlib
import datetime
import http.client
import io
import math
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree
import zipfile
import zlib
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated
from typing import Literal

import pydantic  # pylint: disable=import-error
import trimesh  # pylint: disable=import-error
import vtk  # pylint: disable=import-error
from mcp.server.mcpserver import Image  # pylint: disable=import-error
from mcp.server.mcpserver import MCPServer  # pylint: disable=import-error
# A ToolError's message reaches the caller; any other exception shows
# only "Error executing tool <name>".
from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)
from mcp.types import ToolAnnotations  # pylint: disable=import-error

import cura
import qidi

_ROOT = Path("/home/abelardojara/workspace/3d-print")
_GCODE = Path("/gcode")
_MESHES = (".stl", ".3mf", ".obj")
_MODELS = _MESHES + (".scad", ".mcstructure")
_NC_URL = os.environ.get("NEXTCLOUD_URL", "").rstrip("/")
_NC_USER = os.environ.get("NEXTCLOUD_USER", "")
_NC_PASSWORD = os.environ.get("NEXTCLOUD_APP_PASSWORD", "")
_NC_FOLDER = "3D Prints"
_PRINTER = os.environ.get("QIDI_IP", "")
# Held for a whole tool call: the printer answers one socket at a time, and a
# second call must not start between another's check and its action.
_PRINTER_LOCK = threading.Lock()
_LOCK_WAIT = 30  # Seconds; an upload holds the lock for minutes.
_PROXY = "http://browser-gateway:3128"
_MAX_BYTES = 200 * 1024 * 1024
_TIMEOUT = 120
# The end of a name this server made.
_STAMP = r"-\d{8}-\d{6}-\d{3}$"
_KEEP_DAYS = 30
_SCENE_LIGHT = 4
_DAV = "{DAV:}"
_OC = "{http://owncloud.org/ns}"
# What a request to Nextcloud raises when it, or the network, fails.
_NC_ERRORS = (OSError, http.client.HTTPException,
              xml.etree.ElementTree.ParseError)

# What a client may run without asking the user: a tool that only reads, and
# at its choice one that only adds files. The rest move the printer.
_READS = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_ADDS = ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                        openWorldHint=False)
# As _ADDS, but it may contact any public address.
_DOWNLOADS = ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                             openWorldHint=True)
_ACTS = ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                        openWorldHint=False)

mcp = MCPServer("print", instructions=(
    "Takes a 3D model to the user's QIDI i-fast printer: fetch_model, "
    "preview_model, slice_model, then upload_gcode and start_print. Design "
    "parts with the openscad server, in " + str(_ROOT) + ". Thingiverse and "
    "Printables block automated downloads: ask the user to put the file in "
    f"the \"{_NC_FOLDER}\" folder in Nextcloud. Start a print only when the "
    "user asks for that print."))


def _clean(name):
    """Return a file name safe for the printer, a URL and a shell."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "model"


def _new_path(folder, stem, suffix):
    """Make an empty file in folder, named after the time; return it."""
    stem = _clean(re.sub(_STAMP, "", stem))
    folder.mkdir(parents=True, exist_ok=True)
    while True:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
        path = folder / f"{stem}-{stamp}{suffix}"
        try:
            path.touch(exist_ok=False)
            return path
        except FileExistsError:
            pass  # Taken in this millisecond; the next one is free.


def _existing(path, folder, suffixes):
    """Return the real path of a file in folder, given from there or whole.

    Raises ToolError if it is elsewhere, of another type or not there.
    """
    real = (folder / path).resolve()
    if not real.is_relative_to(folder.resolve()):
        raise ToolError(f"{path} is not under {folder}")
    if real.suffix.lower() not in suffixes:
        raise ToolError(f"{path} is not one of: {', '.join(suffixes)}")
    if not real.is_file():
        raise ToolError(f"{path} does not exist")
    return real


def _read(reply):
    """Return a reply's body; ToolError if it is over the size limit."""
    data = reply.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ToolError("the file is over 200 MB")
    return data


def _nextcloud(method, name="", data=None, headers=None):
    """Send one request about _NC_FOLDER, or a file in it; return the body.

    Raises ToolError if there is no login or the body is too big, and
    _NC_ERRORS.
    """
    if not (_NC_URL and _NC_USER and _NC_PASSWORD):
        raise ToolError("Nextcloud is not configured")
    path = "/".join(urllib.parse.quote(part, safe="")
                    for part in (_NC_USER, _NC_FOLDER, name) if part)
    request = urllib.request.Request(
        f"{_NC_URL}/remote.php/dav/files/{path}", data=data, method=method,
        headers=headers or {})
    token = base64.b64encode(f"{_NC_USER}:{_NC_PASSWORD}".encode()).decode()
    request.add_header("Authorization", f"Basic {token}")
    with urllib.request.urlopen(request, timeout=_TIMEOUT) as reply:
        return _read(reply)


def _entries(name="", depth="1"):
    """Return {file name: Nextcloud file id} for _NC_FOLDER or one file.

    Raises what _nextcloud does.
    """
    body = _nextcloud(
        "PROPFIND", name, headers={"Depth": depth}, data=(
            b'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
            b"<d:prop><oc:fileid/></d:prop></d:propfind>"))
    found = {}
    for entry in xml.etree.ElementTree.fromstring(body):
        href = urllib.parse.unquote(entry.findtext(f"{_DAV}href", ""))
        number = entry.findtext(f".//{_OC}fileid")
        if number:
            found[href.rsplit("/", 1)[-1]] = number
    return found


def _publish(path, name):
    """Copy a file to _NC_FOLDER as name; return its private link.

    A PNG gets a second line, which embeds it in a chat: the link opens a
    page, not an image. Both need a browser signed in to Nextcloud.

    Never raises, so a Nextcloud problem does not lose a file already made.
    """
    try:
        try:
            _nextcloud("MKCOL")
        except urllib.error.HTTPError as error:
            if error.code != 405:  # 405: the folder already exists
                raise
        # If-None-Match: never replace a file of the user's.
        _nextcloud("PUT", name, path.read_bytes(),
                   {"If-None-Match": "*"})
        number = _entries(name, "0")[name]
        link = f"Nextcloud: {_NC_URL}/index.php/f/{number}"
        if path.suffix == ".png":
            link += ("\nTo show it in a chat, copy this: ![picture]("
                     f"{_NC_URL}/index.php/core/preview?fileId={number}"
                     "&x=1024&y=1024&a=1)")
        return link
    except (ToolError, LookupError, *_NC_ERRORS) as error:
        return f"Nextcloud: no copy ({error})"


def _download(url):
    """Return a public link's bytes, fetched through browser-gateway.

    Raises ToolError if that fails or the file is too big.
    """
    # ftp too, as a redirect may lead there: without a proxy it would be
    # fetched from this network.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(
        {"http": _PROXY, "https": _PROXY, "ftp": _PROXY}))
    request = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
    try:
        with opener.open(request, timeout=_TIMEOUT) as reply:
            return _read(reply)
    except (OSError, http.client.HTTPException) as error:
        raise ToolError(
            f"could not download it ({error}). If the site needs a person, ask "
            f"the user to put the file in \"{_NC_FOLDER}\" in Nextcloud"
            ) from None


def _unpack(data):
    """Return [(name, bytes)] for the models in a zip, without its folders.

    Raises ToolError if the zip is broken or its models are too big.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = [info for info in archive.infolist()
                     if not info.is_dir()
                     and Path(info.filename).suffix.lower() in _MODELS]
            models = []
            left = _MAX_BYTES
            for info in infos:
                # The size a zip states may be false, so it is not used.
                with archive.open(info) as member:
                    content = member.read(left + 1)
                left -= len(content)
                if left < 0:
                    raise ToolError("the zip holds over 200 MB of models")
                models.append((Path(info.filename).name, content))
            return models
    except (zipfile.BadZipFile, RuntimeError, EOFError, zlib.error) as error:
        raise ToolError(f"cannot read the zip: {error}") from None


def _load(path):
    """Return a model file as one mesh; ToolError if it holds none."""
    try:
        mesh = trimesh.load(path, force="mesh")
    except Exception as error:  # pylint: disable=broad-except
        # Its readers raise whatever a broken file makes them raise.
        raise ToolError(f"cannot read {path.name}: {error}") from None
    if mesh.is_empty:
        raise ToolError(f"{path.name} holds no solid shape")
    return mesh


def _describe(mesh):
    """Return a line on a mesh's size and whether it is a closed solid."""
    size = " x ".join(f"{side:.1f}" for side in mesh.extents)
    closed = "closed solid" if mesh.is_watertight else (
        "NOT a closed solid: it may slice wrongly")
    return f"Size: {size} mm, {len(mesh.faces)} triangles, {closed}"


def _draw(mesh, path):
    """Draw a mesh from the front right, above, into a PNG file."""
    with tempfile.NamedTemporaryFile(suffix=".stl") as stl:
        mesh.export(stl.name)
        reader = vtk.vtkSTLReader()
        reader.SetFileName(stl.name)
        reader.Update()
    # Shades curves smoothly but keeps edges over 30 degrees sharp.
    normals = vtk.vtkPolyDataNormals()
    normals.SetInputConnection(reader.GetOutputPort())
    normals.SetFeatureAngle(30)
    mapper = vtk.vtkPolyDataMapper()
    mapper.SetInputConnection(normals.GetOutputPort())
    mapper.ScalarVisibilityOff()
    actor = vtk.vtkActor()
    actor.SetMapper(mapper)
    actor.GetProperty().SetColor(0.95, 0.6, 0.2)
    renderer = vtk.vtkRenderer()
    renderer.AddActor(actor)
    _photograph(renderer, _window(renderer), path, (1, -1.6, 1.1), (0, 0, 1))


def _draw_scene(source, path):
    """Draw a GLB file in its own colours, as _draw does; its y is up.

    Raises ToolError if it cannot be read or shows nothing.
    """
    renderer = vtk.vtkRenderer()
    window = _window(renderer)
    importer = vtk.vtkGLTFImporter()
    importer.SetFileName(str(source))
    importer.SetRenderWindow(window)
    importer.Update()
    if not renderer.GetActors().GetNumberOfItems():
        raise ToolError(f"cannot read {source.name}, or it shows nothing")
    # The usual light, at the camera, is too dim for a GLB's materials.
    light = vtk.vtkLight()
    light.SetLightTypeToHeadlight()
    light.SetIntensity(_SCENE_LIGHT)
    renderer.AddLight(light)
    _photograph(renderer, window, path, (1, 1.1, 1.6), (0, 1, 0))


def _window(renderer):
    """Return a window without a screen that shows renderer's scene."""
    renderer.SetBackground(1, 1, 1)
    window = vtk.vtkRenderWindow()
    window.SetOffScreenRendering(1)
    window.SetMultiSamples(8)
    window.SetSize(1000, 800)
    window.AddRenderer(renderer)
    return window


def _photograph(renderer, window, path, position, view_up):
    """Write window as a PNG file, with all of the scene seen from position."""
    camera = renderer.GetActiveCamera()
    camera.SetPosition(*position)
    camera.SetFocalPoint(0, 0, 0)
    camera.SetViewUp(*view_up)
    renderer.ResetCamera()
    window.Render()
    grab = vtk.vtkWindowToImageFilter()
    grab.SetInput(window)
    writer = vtk.vtkPNGWriter()
    writer.SetFileName(str(path))
    writer.SetInputConnection(grab.GetOutputPort())
    writer.Write()


@contextlib.contextmanager
def _printer():
    """Give a connected qidi.Printer, to one tool call at a time.

    Raises ToolError if the printer is in use, does not answer or refuses.
    """
    if not _PRINTER_LOCK.acquire(timeout=_LOCK_WAIT):
        raise ToolError("another call is using the printer; an upload takes "
                        "minutes, so try again later")
    try:
        with qidi.Printer(_PRINTER) as printer:
            try:
                printer.connect()
            except (qidi.QidiError, OSError) as error:
                raise ToolError(
                    f"the printer does not answer ({error}); it may be off or "
                    "its address may have changed") from None
            yield printer
    except (qidi.QidiError, OSError) as error:
        raise ToolError(str(error)) from None
    finally:
        _PRINTER_LOCK.release()


@mcp.tool(annotations=_READS)
def list_models() -> str:
    """List the user's files in Nextcloud, and the models and G-code here.

    Copies that preview_model put in Nextcloud are left out.
    """
    try:
        waiting = sorted(name for name in _entries()
                         if Path(name).suffix.lower() in _MODELS + (".zip",)
                         and not re.search(_STAMP, Path(name).stem))
    except urllib.error.HTTPError as error:
        if error.code != 404:  # 404: nobody has made the folder yet
            raise ToolError(f"Nextcloud: {error}") from None
        waiting = []
    except _NC_ERRORS as error:
        raise ToolError(f"Nextcloud: {error}") from None
    here = sorted(str(path.relative_to(_ROOT)) for path in _ROOT.rglob("*")
                  if path.suffix.lower() in _MODELS and path.is_file())
    sliced = sorted(path.name for path in _GCODE.glob("*.gcode"))
    return "\n".join([f"In Nextcloud's \"{_NC_FOLDER}\" (for fetch_model):",
                      *waiting, f"In {_ROOT}:", *here,
                      "Sliced (for upload_gcode):", *sliced])


@mcp.tool(annotations=_DOWNLOADS)
def fetch_model(source: str) -> str:
    """Bring in a model (STL, 3MF, OBJ, SCAD, or a zip of them).

    A .mcstructure file, alone or in a zip, is only saved: that is a
    building from Minecraft, which the tools here cannot draw or slice.

    source is a file name in the "3D Prints" folder in Nextcloud, or a
    direct http(s) link to a file, up to 200 MB. A page on Thingiverse or
    Printables is not a direct link: ask the user to download the file and
    put it in that folder.
    """
    is_link = re.match(r"https?://", source, re.IGNORECASE)
    if is_link:
        name = urllib.parse.unquote(urllib.parse.urlsplit(source).path)
        name = name.rsplit("/", 1)[-1]
    else:
        name = source
    suffix = Path(name).suffix.lower()
    if suffix not in _MODELS + (".zip",):
        raise ToolError("not a link to, or the name of, an STL, 3MF, OBJ, "
                        "SCAD, mcstructure or zip file")
    if is_link:
        data = _download(source)
    else:
        try:
            data = _nextcloud("GET", name)
        except _NC_ERRORS as error:
            raise ToolError(f"Nextcloud has no {name} there: {error}") from None
    files = _unpack(data) if suffix == ".zip" else [(name, data)]
    if not files:
        raise ToolError("the zip holds no STL, 3MF, OBJ, SCAD or "
                        "mcstructure file")
    lines = []
    for inner, content in files:
        path = _new_path(_ROOT / "models", Path(inner).stem,
                         Path(inner).suffix.lower())
        path.write_bytes(content)
        lines.append(f"Saved: {path}")
    return "\n".join(lines)


@mcp.tool(annotations=_ADDS)
def preview_model(path: str) -> list:
    """Draw an STL, 3MF, OBJ or GLB file and put it in Nextcloud.

    path is under /home/abelardojara/workspace/3d-print. Returns its size,
    whether it is a closed solid, a picture, and Nextcloud links to the
    picture and to the model, which opens in a 3D viewer. Give the user the
    links. Export a SCAD file to STL with the openscad server first.

    A GLB file is drawn in its own colours. It is only for viewing: the
    reply gives neither its size nor whether it is closed, and slice_model
    does not take it.
    """
    source = _existing(path, _ROOT, _MESHES + (".glb",))
    is_scene = source.suffix.lower() == ".glb"
    mesh = None if is_scene else _load(source)
    picture = _new_path(_ROOT / "pictures", source.stem, ".png")
    if is_scene:
        _draw_scene(source, picture)
        about = "A model in colour, for viewing only"
    else:
        _draw(mesh, picture)
        about = _describe(mesh)
    model = picture.with_suffix(source.suffix.lower()).name
    return ["\n".join([f"Picture: {picture}", about,
                       f"Picture in {_publish(picture, picture.name)}",
                       f"3D view in {_publish(source, model)}"]),
            Image(path=picture)]


@mcp.tool(annotations=_ADDS)
def slice_model(path: str,
                quality: Literal["quick", "fine", "high",
                                 "extra_high"] = "fine",
                material: str = "pla", supports: bool | None = None,
                infill: int | None = None, brim: bool = False,
                scale: float = 1.0,
                rotate: Annotated[Sequence[float], pydantic.Field(
                    min_length=3, max_length=3)] = (0, 0, 0)) -> str:
    """Slice an STL, 3MF or OBJ file into G-code with the user's Cura.

    path is under /home/abelardojara/workspace/3d-print. material is one of
    Cura's for this printer: pla, petg, abs, tpu, nylon, pc... supports and
    infill (0 to 100 percent) are as in the user's Cura unless given. scale
    is 0.01 to 100; rotate is degrees around x, y and z. The part is centred
    on the bed, one colour, first nozzle. Returns the G-code's name
    for upload_gcode, print time and filament, and fails if the part does
    not fit the bed. Printing is a separate step.
    """
    source = _existing(path, _ROOT, _MESHES)
    if infill is not None and not 0 <= infill <= 100:
        raise ToolError("infill is a percentage, 0 to 100")
    if not 0.01 <= scale <= 100:
        raise ToolError("scale is a factor, 0.01 to 100")
    changes = {}
    if supports is not None:
        changes["support_enable"] = str(supports)
    if infill is not None:
        changes["infill_sparse_density"] = str(infill)
    if brim:
        changes["adhesion_type"] = "brim"
    mesh = _load(source)
    mesh.apply_scale(scale)
    for degrees, axis in zip(rotate, ((1, 0, 0), (0, 1, 0), (0, 0, 1))):
        mesh.apply_transform(trimesh.transformations.rotation_matrix(
            math.radians(degrees), axis))
    low, high = mesh.bounds
    mesh.apply_translation([-(low[0] + high[0]) / 2,
                            -(low[1] + high[1]) / 2, -low[2]])
    # The user has a copy of each in Nextcloud.
    for old in _GCODE.glob("*.gcode"):
        # Another slice may remove one first.
        with contextlib.suppress(FileNotFoundError):
            if time.time() - old.stat().st_mtime > _KEEP_DAYS * 86400:
                old.unlink()
    gcode = _new_path(_GCODE, source.stem, ".gcode")
    try:
        with tempfile.NamedTemporaryFile(suffix=".stl") as stl:
            mesh.export(stl.name)
            result = cura.slice_stl(Path(stl.name), gcode, quality,
                                    material.lower(), changes)
    except cura.SliceError as error:
        gcode.unlink(missing_ok=True)
        raise ToolError(str(error)) from None
    hours, minutes = divmod(round(result["seconds"] / 60), 60)
    return "\n".join([
        f"G-code: {gcode.name}", _describe(mesh),
        f"Print: {hours} h {minutes} min, {result['metres']:.2f} m "
        f"({result['grams']:.0f} g) of {material}, {quality}",
        f"G-code in {_publish(gcode, gcode.name)}"])


@mcp.tool(annotations=_READS)
def printer_status() -> str:
    """Show the printer's temperatures, progress and stored files."""
    with _printer() as printer:
        status = printer.status()
        files = printer.files()
    return "\n".join([*(f"{key}: {value}" for key, value in status.items()),
                      "Files on the printer:", *(name for name, _ in files)])


@mcp.tool(annotations=_ADDS)
def upload_gcode(name: str) -> str:
    """Send G-code to the printer, without printing it.

    name is what slice_model returned. Returns the name to give
    start_print. Refused while the printer prints.
    """
    source = _existing(name, _GCODE, (".gcode",))
    with _printer() as printer:
        if printer.status()["printing"]:
            raise ToolError("the printer is printing; upload when it is done")
        printer.upload(str(source), source.name)
    return f"On the printer: {source.name}"


@mcp.tool(annotations=_ACTS)
def start_print(name: str, bed_is_clear: bool) -> str:
    """Start printing a file that upload_gcode put on the printer.

    This heats and moves a real machine. Call it only when the user asked
    for this print, and set bed_is_clear only when they said the bed is
    empty and the right filament is loaded. Refused while it prints.
    """
    if not bed_is_clear:
        raise ToolError("ask the user whether the bed is empty first")
    size = _existing(name, _GCODE, (".gcode",)).stat().st_size
    with _printer() as printer:
        if printer.status()["printing"]:
            raise ToolError("the printer is already printing")
        # A lost connection may leave the first part of a file there.
        if (name, size) not in printer.files():
            raise ToolError(f"{name} is not on the printer, or not all of "
                            "it; use upload_gcode")
        printer.start(name)
    return f"Printing {name}"


@mcp.tool(annotations=_ACTS)
def control_print(action: Literal["pause", "resume", "stop"]) -> str:
    """Pause, resume or stop the running print. A stop cannot be undone."""
    with _printer() as printer:
        printer.control(action)
    return f"Sent: {action}"


if __name__ == "__main__":
    mcp.run("streamable-http", host="0.0.0.0", port=8000)
