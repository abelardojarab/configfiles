"""Tests for export.py, against a fake Jupyter (httpx.MockTransport).

Run as test_launch.py says.
"""
import asyncio
import base64
import json
import typing
import unittest
from unittest import mock

import httpx

import export
import launch

_ROOT = "/home/abelardojara/workspace"
_ENV = {"JUPYTER_ROOT": _ROOT, "JUPYTER_URL": "http://jupyter/notebook",
        "JUPYTER_TOKEN": "secret", "EXPORT_DIR": "agent-files"}
_NOTEBOOK = {"cells": [{"cell_type": "code", "source": "1"}],
             "metadata": {}, "nbformat": 4, "nbformat_minor": 5}


class FakeJupyter:
    """Answers the three calls export_notebook makes; status per step."""

    def __init__(self, opened=200, converted=200, saved=201):
        self.status = {"GET": opened, "POST": converted, "PUT": saved}
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        code = self.status[request.method]
        if request.method == "GET":
            return httpx.Response(code, json={"content": _NOTEBOOK})
        if request.method == "POST":
            return httpx.Response(code, content=b"%PDF-fake")
        return httpx.Response(code, json={})


def _export(jupyter, path="work/a.ipynb", file_format="pdf"):
    """Run export_notebook against jupyter; return its result."""
    real = httpx.AsyncClient

    def client(**kwargs):
        return real(transport=httpx.MockTransport(jupyter), **kwargs)

    with mock.patch.dict("os.environ", _ENV), \
            mock.patch.object(export.httpx, "AsyncClient", client):
        return asyncio.run(export.export_notebook(path, file_format))


class PathTest(unittest.TestCase):
    def test_notebook_paths_stay_under_the_root(self):
        with mock.patch.dict("os.environ", _ENV):
            self.assertEqual(export.notebook_path("a/b.ipynb"), "a/b.ipynb")
            self.assertEqual(export.notebook_path(_ROOT + "/a/b.ipynb"),
                             "a/b.ipynb")
            for bad in ("../b.ipynb", "a/../../b.ipynb", "a//b.ipynb",
                        "a/b.py", "/etc/x.ipynb", "/b.ipynb"):
                with self.subTest(path=bad), self.assertRaises(ValueError):
                    export.notebook_path(bad)


class NameTest(unittest.TestCase):
    def test_saved_name(self):
        name = export.saved_name(None, "work/My Notes.ipynb", "S", ".pdf")
        self.assertRegex(name, r"^S-My-Notes-[0-9a-f]{6}\.pdf$")
        # A zip (outputs as separate files) comes with its own name.
        self.assertRegex(export.saved_name(
            "attachment; filename*=utf-8''x.zip", "x.ipynb", "S", ".md"),
            r"^S-x-[0-9a-f]{6}\.zip$")

    def test_names_that_slug_to_nothing_or_too_long(self):
        self.assertRegex(export.saved_name(
            None, "\u0440\u0430\u0431\u043e\u0442\u0430.ipynb", "S", ".pdf"),
                         r"^S-notebook-[0-9a-f]{6}\.pdf$")
        long_name = "-." + "x" * 70 + ".ipynb"
        self.assertRegex(export.saved_name(None, long_name, "S", ".pdf"),
                         r"^S-x{60}-[0-9a-f]{6}\.pdf$")

    def test_same_second_same_name_never_collide(self):
        names = {export.saved_name(None, "a/r.ipynb", "S", ".pdf"),
                 export.saved_name(None, "b/r.ipynb", "S", ".pdf")}
        self.assertEqual(len(names), 2)


class RepairTest(unittest.TestCase):
    def test_repair_adds_only_missing_fields(self):
        kept = {"output_type": "stream", "name": "stdout", "text": "kept"}
        notebook = {"cells": [
            {"cell_type": "code", "source": "1"},
            {"cell_type": "code", "source": "2", "execution_count": 3,
             "outputs": [kept], "metadata": {"m": 1}},
            {"cell_type": "markdown", "source": "x"}]}
        cells = export.repair(notebook)["cells"]
        self.assertEqual((cells[0]["execution_count"], cells[0]["outputs"],
                          cells[0]["metadata"]), (None, [], {}))
        self.assertEqual((cells[1]["execution_count"], cells[1]["outputs"],
                          cells[1]["metadata"]), (3, [kept], {"m": 1}))
        self.assertNotIn("execution_count", cells[2])
        self.assertEqual(cells[2]["metadata"], {})


class LinkedImageTest(unittest.TestCase):
    def test_only_relative_links_in_markdown_are_reported(self):
        notebook = {"cells": [
            {"cell_type": "markdown",
             "source": ["![a](fig.png) ![b](https://x/y.png)\n",
                        "![c](/abs.png) ![d](attachment:e.png) ",
                        '<img src="sub/g.jpg"> ![h](data:image/png;base64,x)',
                        " ![i](<my fig.png>) ![j](fig.png)"]},
            {"cell_type": "code", "source": "![no](code.png)"}]}
        self.assertEqual(export.linked_images(notebook),
                         ["fig.png", "sub/g.jpg", "my fig.png"])


class ExportTest(unittest.TestCase):
    def test_formats_offered_are_the_ones_mapped(self):
        hint = typing.get_type_hints(export.export_notebook)["file_format"]
        self.assertEqual(set(typing.get_args(hint)), set(export._FORMATS))

    def test_converts_the_repaired_notebook_and_saves_it(self):
        jupyter = FakeJupyter()
        result = _export(jupyter, _ROOT + "/work/a.ipynb")
        opened, converted, saved = jupyter.requests
        self.assertEqual(opened.url.path, "/notebook/api/contents/work/a.ipynb")
        self.assertEqual(converted.url.path, "/notebook/nbconvert/pdf")
        sent = json.loads(converted.content)
        self.assertEqual(sent["name"], "a.ipynb")
        self.assertIsNone(sent["content"]["cells"][0]["execution_count"])
        self.assertRegex(saved.url.path,
                         r"^/notebook/api/contents/agent-files/"
                         r"\d{8}-\d{6}-a-[0-9a-f]{6}\.pdf$")
        body = json.loads(saved.content)
        self.assertEqual(base64.b64decode(body["content"]), b"%PDF-fake")
        for request in jupyter.requests:
            self.assertEqual(request.headers["authorization"], "token secret")
        self.assertIn(_ROOT + "/agent-files/", result)
        self.assertNotIn("Not included", result)

    def test_result_names_images_it_could_not_include(self):
        with mock.patch.dict(_NOTEBOOK, cells=[
                {"cell_type": "markdown", "source": "![p](plot.png)"}]):
            result = _export(FakeJupyter())
        self.assertIn("Not included (linked by relative path): plot.png.",
                      result)

    def test_each_failed_step_is_an_error_not_a_saved_file(self):
        for step in ({"opened": 404}, {"converted": 500}, {"saved": 403}):
            with self.subTest(step=step), self.assertRaises(ValueError):
                _export(FakeJupyter(**step))

    def test_main_registers_the_tool(self):
        env = {"ALLOWED_HOSTS": "a:1", "BIND": "127.0.0.1"}
        with mock.patch.dict("os.environ", env), \
                mock.patch.object(launch.uvicorn, "run"), \
                mock.patch.object(launch, "serve", return_value=0):
            launch.main()
        names = [tool.name for tool in launch.mcp._tool_manager.list_tools()]
        self.assertIn("export_notebook", names)


if __name__ == "__main__":
    unittest.main()
