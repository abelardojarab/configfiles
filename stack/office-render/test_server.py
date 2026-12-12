"""Tests for office-render: real renders, the HTTP API, a compose guard.

Run inside the image under compose's restrictions, with stack/ mounted
so the guard can read the compose file (from stack/):
  docker run --rm --init --read-only --tmpfs /tmp:size=2g,mode=1777 \
      --cap-drop ALL --network none -v "$PWD:/stack:ro" \
      -w /stack/office-render stack-office-render \
      python3 -m unittest test_server
"""

import base64
import http.client
import json
import re
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import chart
import matplotlib.pyplot as plt
import server

_TIKZ = r"""\documentclass[tikz]{standalone}
\usepackage{pgfplots}\pgfplotsset{compat=1.18}
\begin{document}
\begin{tikzpicture}
\begin{axis}[width=6cm]\addplot {x^2};\end{axis}
\end{tikzpicture}
\end{document}
"""
# Fails the LaTeX run unless shell escape is fully off (0; 2 would be
# TeX Live's default restricted mode).
_NO_SHELL = (r"\directlua{if status.shell_escape ~= 0 then "
             r"error('shell escape is on') end}")


def _markdown_json(text):
    return subprocess.run(["pandoc", "-t", "json"], input=text.encode(),
                          capture_output=True, check=True).stdout.decode()


def _b64(data):
    return base64.b64encode(data).decode()


def _processes(word):
    """Command lines of running processes that contain word."""
    found = []
    for entry in Path("/proc").iterdir():
        try:
            cmd = (entry / "cmdline").read_bytes().replace(b"\0", b" ")
        except OSError:
            continue
        if entry.name.isdigit() and word.encode() in cmd:
            found.append(cmd)
    return found


class RenderTest(unittest.TestCase):
    def test_markdown_with_math_becomes_pdf(self):
        name, data, _ = server.render({
            "job": "markdown", "to": "pdf", "title": "Caf\u00e9",
            "source": _markdown_json("# Euler\n\n$e^{i\\pi} + 1 = 0$\n")})
        self.assertEqual(name, "main.pdf")
        self.assertTrue(data.startswith(b"%PDF"))

    def test_markdown_falls_back_to_dejavu_in_each_shape(self):
        # Cyrillic, accented Greek and a star: none are in TeX Gyre.
        word = "\u041f\u0440\u0438\u0432\u0435\u0442 \u03ac \u2605"
        _, data, log = server.render({
            "job": "markdown", "to": "pdf", "source": _markdown_json(
                f"{word} **{word}** *{word}* ***{word}***\n")})
        self.assertNotIn("Missing character", log)
        with tempfile.NamedTemporaryFile(suffix=".pdf") as pdf:
            pdf.write(data)
            pdf.flush()
            fonts = subprocess.run(["pdffonts", pdf.name], check=True,
                                   capture_output=True, text=True).stdout
        used = set(re.findall(r"\+(DejaVu\S*)", fonts))
        self.assertEqual(used, {
            "DejaVuSerif", "DejaVuSerif-Bold", "DejaVuSerif-Italic",
            "DejaVuSerif-BoldItalic", "DejaVuSans", "DejaVuSans-Bold",
            "DejaVuSans-Oblique", "DejaVuSans-BoldOblique"})

    def test_template_without_its_font_section_is_an_error(self):
        server._template.cache_clear()
        self.addCleanup(server._template.cache_clear)
        with mock.patch.object(server, "_FONT_ANCHOR", "no such line\n"), \
                self.assertRaisesRegex(server.JobError, "found 0"):
            server.render({"job": "markdown", "to": "pdf",
                           "source": _markdown_json("x")})

    def test_template_pandoc_failure_is_a_job_error(self):
        server._template.cache_clear()
        self.addCleanup(server._template.cache_clear)
        failure = subprocess.CalledProcessError(1, "pandoc", stderr="boom")
        with mock.patch.object(server.subprocess, "run",
                               side_effect=failure), \
                self.assertRaisesRegex(server.JobError, "-D latex failed"):
            server._template()

    def test_markdown_image_comes_from_inputs(self):
        png = server.render({"job": "latex", "to": "png",
                             "source": _TIKZ})[1]
        _, data, _ = server.render({
            "job": "markdown", "to": "pdf",
            "source": _markdown_json("![plot](img-1.png)\n"),
            "files": {"img-1.png": _b64(png)}})
        self.assertTrue(data.startswith(b"%PDF"))

    def test_tikz_to_pdf_and_png(self):
        self.assertTrue(server.render({"job": "latex", "to": "pdf",
                                       "source": _TIKZ})[1]
                        .startswith(b"%PDF"))
        self.assertTrue(server.render({"job": "latex", "to": "png",
                                       "source": _TIKZ})[1]
                        .startswith(b"\x89PNG"))

    def test_latex_error_returns_the_log(self):
        with self.assertRaises(server.JobError) as caught:
            server.render({"job": "latex", "source":
                           "\\documentclass{article}\\begin{document}"
                           "\\undefinedmacro\\end{document}"})
        self.assertIn("Undefined control sequence", caught.exception.log)

    def test_shell_escape_is_off_for_latex_and_markdown(self):
        server.render({"job": "latex", "source":
                       "\\documentclass{article}\\begin{document}"
                       + _NO_SHELL + "x\\end{document}"})
        server.render({"job": "markdown", "to": "pdf",
                       "source": _markdown_json(_NO_SHELL + "\n\nx\n")})

    def test_runaway_job_is_stopped(self):
        with mock.patch.object(server, "_TIMEOUT", 3), \
                self.assertRaisesRegex(server.JobError, "ran over 3s"):
            server.render({"job": "latex", "source":
                           "\\documentclass{article}\\begin{document}"
                           "\\def\\loop{\\loop}\\loop\\end{document}"})

    def test_detached_child_holding_output_is_stopped(self):
        # setsid leaves the process group and keeps stdout open, so only
        # the timeout and the stray sweep can end it.
        with mock.patch.object(server, "_TIMEOUT", 3), \
                self.assertRaisesRegex(server.JobError, "ran over 3s"):
            server.render({"job": "gnuplot", "to": "png", "source":
                           "system('setsid sleep 300 &')\nplot x"})
        self.assertEqual(_processes("sleep 300"), [])

    def test_background_command_ends_with_its_job(self):
        server.render({"job": "gnuplot", "to": "png", "source":
                       "system('setsid sleep 301 </dev/null >/dev/null "
                       "2>&1 &')\nplot x"})
        self.assertEqual(_processes("sleep 301"), [])

    def test_chart_from_spec(self):
        spec = {"chart": "bar", "csv": "month,a,b\nJan,3,4\nFeb,5,2\n",
                "x": "month", "title": "Sales"}
        name, data, _ = server.render({"job": "chart", "to": "png",
                                       "source": json.dumps(spec)})
        self.assertEqual(name, "chart.png")
        self.assertTrue(data.startswith(b"\x89PNG"))

    def test_chart_with_unknown_column_says_so(self):
        spec = {"chart": "line", "csv": "a,b\n1,2\n", "y": ["c"]}
        with self.assertRaises(server.JobError) as caught:
            server.render({"job": "chart", "to": "png",
                           "source": json.dumps(spec)})
        self.assertIn("no such column: c", caught.exception.log)

    def test_gnuplot_reads_its_data_file(self):
        name, out, _ = server.render({
            "job": "gnuplot", "to": "svg",
            "source": "plot 'points.dat' with linespoints",
            "files": {"points.dat": _b64(b"1 1\n2 4\n3 9\n")}})
        self.assertEqual(name, "plot.svg")
        self.assertIn(b"<svg", out)

    def test_gnuplot_changing_output_or_format_is_an_error(self):
        for script in ("set output 'mine.png'\nplot x",
                       "set terminal svg\nplot x"):
            with self.subTest(script=script), \
                    self.assertRaisesRegex(server.JobError, "must not set"):
                server.render({"job": "gnuplot", "to": "png",
                               "source": script})

    def test_files_left_in_tmp_are_removed(self):
        server.render({"job": "gnuplot", "to": "png", "source":
                       "system('echo x > /tmp/leftover.txt')\nplot x"})
        self.assertFalse(Path("/tmp/leftover.txt").exists())

    def test_output_over_the_cap_is_refused(self):
        with mock.patch.object(server, "_MAX_OUTPUT", 10), \
                self.assertRaisesRegex(server.JobError, "output over"):
            server.render({"job": "latex", "source": _TIKZ})

    def test_docx_with_a_picture_converts_to_pdf(self):
        png = server.render({"job": "latex", "to": "png",
                             "source": _TIKZ})[1]
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "p.png").write_bytes(png)
            docx = subprocess.run(
                ["pandoc", "-t", "docx", "-o", "-"], cwd=tmp,
                input=b"# Hello\n\n![plot](p.png)\n",
                capture_output=True, check=True).stdout
        name, data, _ = server.render({
            "job": "convert", "to": "pdf", "files": {"hello.docx": _b64(docx)}})
        self.assertEqual(name, "hello.pdf")
        self.assertTrue(data.startswith(b"%PDF"))

    def test_bad_jobs_are_refused(self):
        tikz = {"main2.tex": _b64(b"x")}
        jobs = (
            ({"job": "python"}, "job must be one of"),
            ({"job": "latex", "to": "svg", "source": _TIKZ}, "pdf or png"),
            ({"job": "markdown", "to": "png", "source": "{}"}, "only to pdf"),
            ({"job": "chart", "to": "jpg", "source": "{}"}, "png, svg or pdf"),
            ({"job": "gnuplot", "to": "eps", "source": ""}, "png, svg or pdf"),
            ({"job": "convert", "to": "html", "files": tikz}, "convert to"),
            ({"job": "convert", "to": "pdf"}, "exactly one"),
            ({"job": "convert", "to": "pdf",
              "files": {"a.txt": "", "b.txt": ""}}, "exactly one"),
        )
        for job, reason in jobs:
            with self.subTest(job=job), \
                    self.assertRaisesRegex(server.JobError, reason):
                server.render(job)

    def test_unsafe_input_names_are_refused(self):
        for name in ("../x", ".hidden", "latexmkrc", "a/b", "lo",
                     "template.latex"):
            with self.subTest(name=name), \
                    self.assertRaisesRegex(server.JobError, "bad input"):
                server.render({"job": "latex", "source": _TIKZ,
                               "files": {name: ""}})


class ChartTest(unittest.TestCase):
    """chart.draw in-process, so the figure's labels can be read."""

    def draw(self, spec):
        with tempfile.TemporaryDirectory() as tmp:
            chart.draw(spec, str(Path(tmp, "c.png")))
            self.assertGreater(Path(tmp, "c.png").stat().st_size, 0)
        axes = plt.gcf().axes[0]
        labels = axes.get_xlabel(), axes.get_ylabel()
        plt.close("all")
        return labels

    def test_every_chart_type_draws(self):
        for kind in chart._CHARTS:
            with self.subTest(chart=kind):
                self.draw({"chart": kind, "csv": "k,v\na,3\nb,5\nc,2\n",
                           "y": ["v"]})

    def test_one_column_histogram(self):
        self.assertEqual(self.draw({"chart": "hist",
                                    "csv": "value\n1\n2\n2\n3\n"}),
                         ("value", "count"))

    def test_barh_puts_categories_down_the_side(self):
        self.assertEqual(self.draw({"chart": "barh", "csv": "k,v\na,3\n",
                                    "ylabel": "sales", "logy": True}),
                         ("sales", "k"))

    def test_bad_specs_are_refused(self):
        specs = (
            ({"chart": "pie", "csv": "k,v,w\na,1,2\n"}, "exactly one"),
            ({"chart": "pie", "csv": "k,v\na,1\n", "logy": True},
             "without logy"),
            ({"chart": "line", "csv": "a,b\n"}, "no rows"),
            ({"chart": "hist", "csv": "name\nx\n"}, "no column to plot"),
            ({"chart": "radar", "csv": "a\n1\n"}, "chart must be"),
        )
        for spec, reason in specs:
            with self.subTest(spec=spec), \
                    self.assertRaisesRegex(ValueError, reason):
                self.draw(spec)

    def test_histogram_skips_text_columns(self):
        self.assertEqual(self.draw({"chart": "hist",
                                    "csv": "name,score\na,1\nb,3\n"}),
                         ("score", "count"))


class HandlerTest(unittest.TestCase):
    """The HTTP API office-mcp calls, with render stubbed."""

    def setUp(self):
        self.httpd = server.http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1",
                                          self.httpd.server_port, timeout=10)
        self.addCleanup(conn.close)
        conn.request(method, path, body, headers or {})
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read())

    def test_success_returns_the_file(self):
        with mock.patch.object(server, "render",
                               return_value=("a.pdf", b"%PDF", "ok")):
            status, reply = self.request("POST", "/render", b"{}")
        self.assertEqual(status, 200)
        self.assertEqual(reply, {"name": "a.pdf", "log": "ok",
                                 "b64": _b64(b"%PDF")})

    def test_statuses(self):
        cases = (
            (server.JobError("broke", "log tail"), 400,
             {"error": "broke", "log": "log tail"}),
            (OSError("disk full"), 500,
             {"error": "office-render: disk full", "log": ""}),
        )
        for raised, code, body in cases:
            with self.subTest(code=code), \
                    mock.patch.object(server, "render", side_effect=raised):
                self.assertEqual(self.request("POST", "/render", b"{}"),
                                 (code, body))
        self.assertEqual(self.request("POST", "/render", b"not json")[0],
                         400)
        self.assertEqual(self.request("POST", "/other", b"{}")[0], 404)
        self.assertEqual(self.request("GET", "/health"),
                         (200, {"ok": True}))

    def test_bad_lengths(self):
        for length, code in (("-1", 411), ("x", 411),
                             (str(server._MAX_BODY + 1), 413)):
            with self.subTest(length=length):
                status, _ = self.request("POST", "/render", None,
                                         {"Content-Length": length})
                self.assertEqual(status, code)


class ComposeGuardTest(unittest.TestCase):
    """The isolation the module docstring relies on, as compose sets it."""

    def setUp(self):
        text = (Path(__file__).resolve().parent.parent
                / "docker-compose.yml").read_text()
        service = re.search(r"\n  office-render:\n(.*?)(?=\n  \S)",
                            text, re.S).group(1)
        self.keys = self.parse(service, "    ")
        network = re.search(r"\nnetworks:\n.*?\n  render:\n(.*?)(?=\n  \S|\Z)",
                            text, re.S).group(1)
        self.network = [line.strip() for line in network.splitlines()
                        if line.strip() and not line.strip().startswith("#")]

    @staticmethod
    def parse(block, indent):
        """Map each key at indent to its scalar or list of items."""
        keys, current = {}, None
        for line in block.splitlines():
            if not line.strip() or line.strip().startswith("#"):
                continue
            if re.match(indent + r"\S", line):
                current, _, value = line.strip().partition(":")
                keys[current] = value.strip() or []
            elif line.strip().startswith("- ") and current:
                keys[current].append(line.strip()[2:])
        return keys

    def test_only_the_expected_keys(self):
        self.assertEqual(set(self.keys), {
            "build", "container_name", "restart", "init", "read_only",
            "tmpfs", "cap_drop", "security_opt", "pids_limit", "mem_limit",
            "networks"})

    def test_locked_down(self):
        self.assertEqual(self.keys["networks"], ["render"])
        self.assertEqual(self.keys["cap_drop"], ["ALL"])
        self.assertEqual(self.keys["security_opt"],
                         ["no-new-privileges:true"])
        self.assertEqual((self.keys["read_only"], self.keys["init"]),
                         ("true", "true"))

    def test_render_network_is_internal_and_isolated(self):
        self.assertEqual(self.network, [
            "internal: true", "driver_opts:",
            "com.docker.network.bridge.gateway_mode_ipv4: isolated"])


if __name__ == "__main__":
    unittest.main()
