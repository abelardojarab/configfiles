"""Renders documents and plots for office-mcp, in isolation.

LuaLaTeX, gnuplot and LibreOffice can all read files, and LaTeX and
gnuplot can run commands, so they run here rather than in office-mcp:
this container holds no secrets, mounts nothing, and sits alone on an
internal network with an isolated gateway, so it reaches neither the
internet nor the host's own services; office-mcp joins that network
to use it (see docker-compose.yml, checked by test_server.py). Each
job still runs in its own temporary folder (also its HOME and TMPDIR),
with a minimal environment, LaTeX shell escape off and 120 s per tool
(a png from LaTeX runs two tools, and a job may first wait for one of
the two slots). When no job is running, every other process of this
user is killed and /tmp emptied, so nothing a job started outlives the
last job that overlapped it. Overlapping jobs can see each other's
folders; all jobs come from office-mcp alone.

A gnuplot script must not set its own output or change the terminal's
format: both are set for it, and a script that changes them returns
an error.

POST /render with a JSON body:
  {"job": "markdown" | "latex" | "chart" | "gnuplot" | "convert",
   "source": str,               # pandoc JSON, LaTeX, chart spec JSON or
                                # gnuplot script; unused for convert
   "files": {name: base64},     # inputs: images, data, the file to convert
   "to": "pdf" | "png" | "svg" | a LibreOffice format,
   "title": str}                # markdown only
replies 200 {"name": str, "b64": str, "log": str} with the one output
file, 400 {"error": str, "log": str} when the job fails, and 500 with
the same shape when this server itself fails.
"""

import base64
import functools
import http.server
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from pathlib import Path

_TIMEOUT = 120
_MAX_BODY = 64 * 1024 * 1024
# An output over this is refused: it and its base64 copy are held in
# memory, under the container's 4 GB limit.
_MAX_OUTPUT = 48 * 1024 * 1024
# Two jobs at a time: a LaTeX or LibreOffice run can take a core and a
# few hundred MB on its own.
_SLOTS = threading.BoundedSemaphore(2)
_ACTIVE = {"jobs": 0}
_ACTIVE_LOCK = threading.Lock()
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,100}")
# Names the jobs themselves use: latexmk's rc file (it would run Perl;
# -norc ignores it too), LaTeX's input and output, and the folders
# LibreOffice writes its output and profile to.
_RESERVED = {"latexmkrc", "main.tex", "main.pdf", "out", "lo",
             "template.latex"}
# pandoc's LaTeX output, typeset with LuaLaTeX: TeX Gyre Pagella text
# and math (headings too), DejaVu Sans Mono code, coloured links, and
# figures kept where the text puts them instead of floating away.
_MARKDOWN_VARS = (
    "geometry:margin=2.4cm", "fontsize=11pt", "linestretch=1.12",
    "mainfont=TeX Gyre Pagella",
    "monofont=DejaVu Sans Mono", "mathfont=TeX Gyre Pagella Math",
    "colorlinks=true", "linkcolor=blue", "urlcolor=blue",
    "header-includes=\\usepackage{float}\\floatplacement{figure}{H}")
# First bytes of each output format the plot jobs make.
_MAGIC = {"png": (b"\x89PNG",), "pdf": (b"%PDF",), "svg": (b"<?xml", b"<svg")}
# Glyphs the TeX Gyre fonts lack (Cyrillic, accented Greek, stars...)
# come from DejaVu, in the matching weight and slant: one luaotfload
# fallback table per shape (/B bold, /I italic), each named in that
# shape's font features. luaotfload needs the tables defined before the
# fonts are set, earlier than pandoc's header-includes, so they go into
# pandoc's own template just ahead of its font selection.
_SHAPES = {"Upright": "", "Bold": "/B", "Italic": "/I", "BoldItalic": "/BI"}
_FALLBACK = "\\directlua{" + " ".join(
    f'luaotfload.add_fallback("fallback{shape}", {{"DejaVu Serif{suffix}:'
    f'mode=node;", "DejaVu Sans{suffix}:mode=node;"}})'
    for shape, suffix in _SHAPES.items()) + "}"
_FONT_ANCHOR = "  % xetex/luatex font selection\n"
_MARKDOWN_VARS += tuple(
    f"mainfontoptions={shape}Features={{RawFeature={{fallback=fallback"
    f"{shape}}}}}" for shape in _SHAPES)
_GNUPLOT_TERMINALS = {
    "png": 'pngcairo size 1600,1000 enhanced font "DejaVu Sans,13"',
    "svg": 'svg size 1200,750 enhanced font "DejaVu Sans,13"',
    "pdf": 'pdfcairo size 10in,6.25in enhanced font "DejaVu Sans,12"',
}
# No html: LibreOffice writes its pictures as separate files beside it.
_CONVERT_TO = {"pdf", "docx", "odt", "rtf", "txt", "xlsx", "ods", "csv",
               "pptx", "odp", "png"}


class JobError(Exception):
    """A job that failed; str() is the reason, .log the tool's output."""

    def __init__(self, message, log=""):
        super().__init__(message)
        self.log = log


def _kill_group(proc):
    """Kill whatever is left of a tool's process group."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _ancestors():
    """This process, its parents up to PID 1, and PID 1 itself: never
    strays, even where they share this user (a docker build's shell)."""
    pids, pid = {1}, os.getpid()
    while pid > 1:
        pids.add(pid)
        status = Path(f"/proc/{pid}/status").read_text()
        pid = int(re.search(r"^PPid:\s+(\d+)", status, re.M).group(1))
    return pids


def _kill_strays():
    """Kill every process of this user but this server, its parents and
    PID 1, then empty /tmp.

    Called when no job is running, so it can only hit what jobs left
    behind, for example a child that left its job's process group
    (setsid), or a file a killed tool wrote. The sweep repeats, up to
    five passes, until a pass finds nothing, to catch late forks.
    """
    spared = _ancestors()
    for _ in range(5):
        killed = 0
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit() or int(entry.name) in spared:
                continue
            try:
                status = (entry / "status").read_text()
                uid = int(re.search(r"^Uid:\s+(\d+)", status,
                                    re.M).group(1))
                if uid == os.getuid() and "State:\tZ" not in status:
                    os.kill(int(entry.name), signal.SIGKILL)
                    killed += 1
            except (OSError, AttributeError):  # gone, or not ours to read
                continue
        if not killed:
            break
    for leftover in Path(tempfile.gettempdir()).iterdir():
        if leftover.is_dir() and not leftover.is_symlink():
            shutil.rmtree(leftover, ignore_errors=True)
        else:
            leftover.unlink(missing_ok=True)


def _run(args, folder, stdin=None):
    """Run a tool in folder with a minimal environment and a time limit.

    The tool gets its own process group, killed when the tool ends or
    times out, so what it started (latexmk's lualatex, soffice's
    workers, a script's background command) ends with it. Returns its
    output; raises JobError with the output's tail if it fails or runs
    too long.
    """
    # LuaTeX reads font caches from TEXMFSYSVAR, filled when the image
    # was built, and writes new ones under HOME, the job's folder.
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(folder),
           "TMPDIR": str(folder), "LANG": "C.UTF-8"}
    proc = subprocess.Popen(args, cwd=folder, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True)
    try:
        out, _ = proc.communicate(stdin, timeout=_TIMEOUT)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        try:
            out, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:  # a setsid child holds stdout
            proc.stdout.close()
            proc.wait()
            out = b""
        raise JobError(f"{args[0]} ran over {_TIMEOUT}s",
                       out.decode(errors="replace")[-3000:]) from None
    finally:
        _kill_group(proc)
    log = out.decode(errors="replace")[-3000:]
    if proc.returncode != 0:
        raise JobError(f"{args[0]} failed (exit {proc.returncode})", log)
    return log


def _write_inputs(folder, files):
    """Save the job's input files; raise JobError for an unsafe name."""
    for name, b64 in files.items():
        if not _NAME.fullmatch(name) or name.lower() in _RESERVED:
            raise JobError(f"bad input file name: {name!r}")
        (folder / name).write_bytes(base64.b64decode(b64))


def _pdf_to_png(folder, pdf):
    """Render a PDF's first page to a 200 dpi PNG; return its path."""
    _run(["pdftoppm", "-png", "-r", "200", "-singlefile", pdf.name, "page"],
         folder)
    return folder / "page.png"


def _latex(folder, job, to):
    """Typeset a full LaTeX document (TikZ, pgfplots, math...)."""
    if to not in ("pdf", "png"):
        raise JobError("latex renders to pdf or png")
    (folder / "main.tex").write_text(job["source"], encoding="utf-8")
    log = _run(["latexmk", "-norc", "-lualatex", "-interaction=nonstopmode",
                "-halt-on-error", "-file-line-error", "-no-shell-escape",
                "main.tex"], folder)
    pdf = folder / "main.pdf"
    return (_pdf_to_png(folder, pdf) if to == "png" else pdf), log


@functools.cache
def _template():
    """pandoc's default LaTeX template with the font fallback added.

    Raises JobError if pandoc fails or its template has no single font
    section to add it to.
    """
    try:
        text = subprocess.run(["pandoc", "-D", "latex"], capture_output=True,
                              check=True, text=True).stdout
    except subprocess.CalledProcessError as err:
        raise JobError("pandoc -D latex failed", err.stderr) from None
    found = text.count(_FONT_ANCHOR)
    if found != 1:
        raise JobError("pandoc's LaTeX template: expected one font "
                       f"section, found {found}")
    return text.replace(_FONT_ANCHOR, _FONT_ANCHOR + _FALLBACK + "\n")


def _markdown(folder, job, to):
    """Typeset office-mcp's pandoc JSON with LuaLaTeX via pandoc."""
    if to != "pdf":
        raise JobError("markdown renders only to pdf")
    (folder / "template.latex").write_text(_template(), encoding="utf-8")
    args = ["pandoc", "-f", "json", "-o", "main.pdf",
            "--template", "template.latex",
            "--pdf-engine=lualatex", "--pdf-engine-opt=-no-shell-escape",
            "--resource-path", str(folder)]
    for var in _MARKDOWN_VARS:
        args += ["-V", var]
    if job.get("title"):
        args += ["--metadata", f"title={job['title']}"]
    log = _run(args, folder, job["source"].encode())
    return folder / "main.pdf", log


def _chart(folder, job, to):
    """Draw a matplotlib chart from a JSON spec (data, not code)."""
    if to not in _GNUPLOT_TERMINALS:
        raise JobError("charts render to png, svg or pdf")
    (folder / "spec.json").write_text(job["source"], encoding="utf-8")
    out = folder / f"chart.{to}"
    log = _run(["python3", "/app/chart.py", "spec.json", out.name], folder)
    return out, log


def _gnuplot(folder, job, to):
    """Run a gnuplot script; its data files come in job["files"]."""
    if to not in _GNUPLOT_TERMINALS:
        raise JobError("gnuplot renders to png, svg or pdf")
    out = folder / f"plot.{to}"
    script = (f"set terminal {_GNUPLOT_TERMINALS[to]}\n"
              f"set output '{out.name}'\n" + job["source"] + "\nunset output\n")
    log = _run(["gnuplot"], folder, script.encode())
    head = b""
    if out.is_file():
        with out.open("rb") as handle:  # the size cap is checked later
            head = handle.read(5)
    if not head.startswith(_MAGIC[to]):
        raise JobError("gnuplot drew no " + to + ": the script must plot, "
                       "and must not set its own output or terminal", log)
    return out, log


def _convert(folder, job, to):
    """Convert the one input file with headless LibreOffice."""
    if to not in _CONVERT_TO:
        raise JobError(f"convert to one of {', '.join(sorted(_CONVERT_TO))}")
    names = list(job.get("files", {}))
    if len(names) != 1:
        raise JobError("convert takes exactly one input file")
    (folder / "out").mkdir()
    log = _run(["soffice", f"-env:UserInstallation=file://{folder}/lo",
                "--headless", "--norestore", "--convert-to", to,
                "--outdir", "out", names[0]], folder)
    made = folder / "out" / f"{Path(names[0]).stem}.{to}"
    if not made.is_file():
        raise JobError("LibreOffice made no file", log)
    return made, log


_JOBS = {"latex": _latex, "markdown": _markdown, "chart": _chart,
         "gnuplot": _gnuplot, "convert": _convert}


def render(job):
    """Run one job in a fresh folder; return (name, bytes, log)."""
    kind = job.get("job")
    if kind not in _JOBS:
        raise JobError(f"job must be one of {', '.join(_JOBS)}")
    with _SLOTS:
        with _ACTIVE_LOCK:
            _ACTIVE["jobs"] += 1
        try:
            # A stray still writing in the folder must not turn a good
            # result into an error; the idle sweep removes what is left.
            with tempfile.TemporaryDirectory(
                    prefix="job-", ignore_cleanup_errors=True) as tmp:
                folder = Path(tmp)
                _write_inputs(folder, job.get("files") or {})
                out, log = _JOBS[kind](folder, job, job.get("to", "pdf"))
                if not out.is_file() or out.stat().st_size == 0:
                    raise JobError(f"no output from the {kind} job", log)
                if out.stat().st_size > _MAX_OUTPUT:
                    raise JobError(f"output over {_MAX_OUTPUT >> 20} MB")
                return out.name, out.read_bytes(), log
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE["jobs"] -= 1
                if _ACTIVE["jobs"] == 0:
                    _kill_strays()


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
            self.reply(200, {"ok": True})
        else:
            self.reply(404, {"error": "not found"})

    def do_POST(self):
        """200 with the output file, 400 for a failed or bad job, 404
        for another path, 411 without a valid Content-Length, 413 over
        64 MB, 500 when this server fails."""
        if self.path != "/render":
            return self.reply(404, {"error": "not found"})
        try:
            length = int(self.headers["Content-Length"])
            if length < 0:
                raise ValueError(length)
        except (TypeError, ValueError):
            return self.reply(411, {"error": "length required"})
        if length > _MAX_BODY:
            return self.reply(413, {"error": "request over 64 MB"})
        try:
            job = json.loads(self.rfile.read(length))
            name, data, log = render(job)
        except JobError as err:
            return self.reply(400, {"error": str(err), "log": err.log})
        except (ValueError, TypeError, KeyError, AttributeError) as err:
            return self.reply(400, {"error": f"bad request: {err}",
                                    "log": ""})
        except OSError as err:
            self.log_error("render failed: %s", err)
            return self.reply(500, {"error": f"office-render: {err}",
                                    "log": ""})
        self.reply(200, {"name": name, "log": log,
                         "b64": base64.b64encode(data).decode()})


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(
        ("0.0.0.0", 8000), Handler).serve_forever()
