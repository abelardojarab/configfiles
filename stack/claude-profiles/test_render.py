"""Tests for render.py, on the checked-in planners.json and template.

Run from stack/claude-profiles: python3 -m unittest test_render
"""
import contextlib
import io
import pathlib
import re
import tempfile
import unittest

import render

_NO_SELF = {"deepseek": {"deepseek-implementer"},
            "glimmer": {"glimmer-implementer"},
            "mistral5": {"mistral5-implementer"},
            "qwen": {"qwen4-implementer"}}

_HELPERS = ("repos-ci", "ops", "mail", "minecraft", "nextcloud", "browser",
            "3d-print", "live-data", "documents")


def _agents(text):
    """Returns the Agent(...) names of a rendered profile's tools line."""
    return re.search(r"^tools: Agent\(([^)]*)\)", text, re.M)[1].split(", ")


class RenderTest(unittest.TestCase):

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.out = pathlib.Path(scratch.name) / "agents"

    def test_renders_the_six_planners_only(self):
        self.assertEqual(
            sorted(render.render_profiles("host")),
            [f"orchestrator-{name}.md" for name in
             ("astra", "deepseek", "glimmer", "mistral5", "qwen",
              "sonnet")])

    def test_a_planner_never_lists_its_own_model_as_a_worker(self):
        profiles = render.render_profiles("host")
        for name, own in _NO_SELF.items():
            text = profiles[f"orchestrator-{name}.md"]
            with self.subTest(planner=name):
                self.assertFalse(own & set(_agents(text)))

    def test_the_other_planners_can_use_mistral5(self):
        profiles = render.render_profiles("host")
        for name in ("astra", "deepseek", "glimmer", "qwen", "sonnet"):
            text = profiles[f"orchestrator-{name}.md"]
            with self.subTest(planner=name):
                self.assertIn("mistral5-implementer", _agents(text))

    def test_the_other_planners_know_deepseek_is_paid(self):
        profiles = render.render_profiles("host")
        for name in ("astra", "glimmer", "mistral5", "qwen", "sonnet"):
            text = profiles[f"orchestrator-{name}.md"]
            with self.subTest(planner=name):
                self.assertIn("deepseek-implementer", _agents(text))
                self.assertIn("deepseek-implementer (DeepSeek V4.1 Flash on "
                              "DeepInfra) costs money per token", text)

    def test_cloud_planners_try_the_local_implementers_first(self):
        profiles = render.render_profiles("host")
        for name in ("astra", "deepseek", "sonnet"):
            text = profiles[f"orchestrator-{name}.md"]
            order = text[text.index("Delegate implementation in this order"):]
            found = re.findall(r"(?:qwen4|mistral5|glimmer)-implementer"
                               r"|aider-(?:gemini|sonnet)", order)
            with self.subTest(planner=name):
                self.assertEqual(
                    list(dict.fromkeys(found)),
                    ["qwen4-implementer", "mistral5-implementer",
                     "glimmer-implementer", "aider-gemini", "aider-sonnet"])

    def test_every_planner_may_call_the_shared_helper_subagents(self):
        for name, text in render.render_profiles("host").items():
            with self.subTest(planner=name):
                self.assertTrue(set(_HELPERS) <= set(_agents(text)))

    def test_every_planner_may_stop_a_backgrounded_aider_run(self):
        for name, text in render.render_profiles("host").items():
            with self.subTest(planner=name):
                self.assertIn(", TaskStop, ", text)
                self.assertNotIn("no TaskStop tool", text)

    def test_no_planner_loads_the_live_data_or_diagram_tools(self):
        for name, text in render.render_profiles("host").items():
            with self.subTest(planner=name):
                self.assertNotRegex(
                    text, r"mcp__(flights|stocks|weather|drawio)__")
                self.assertIn("mcp__office__make_document", text)

    def test_every_planner_drafts_mail_only(self):
        for text in render.render_profiles("host").values():
            self.assertNotIn("drafting or sending", text)
            self.assertIn("draft only", text)

    def test_notebook_wording_follows_the_target(self):
        host = render.render_profiles("host")["orchestrator-astra.md"]
        editor = render.render_profiles("code-server")["orchestrator-astra.md"]
        self.assertIn("needs the Jupyter server", host)
        self.assertIn("must run on the host", editor)

    def check(self):
        """Runs --check on self.out; returns (exit code, stderr)."""
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = render.main(["host", str(self.out), "--check"])
        return code, stderr.getvalue()

    def test_check_reports_a_missing_directory_without_creating_it(self):
        code, report = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(
            report.splitlines(),
            [f"missing: {self.out / name}"
             for name in render.render_profiles("host")])
        self.assertFalse(self.out.exists())

    def test_check_passes_after_a_render(self):
        self.assertEqual(render.main(["host", str(self.out)]), 0)
        self.assertEqual(self.check(), (0, ""))

    def test_check_flags_a_stale_file_and_does_not_rewrite_it(self):
        render.main(["host", str(self.out)])
        stale = self.out / "orchestrator-qwen.md"
        stale.write_text("old")
        code, report = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(report, f"stale: {stale}\n")
        self.assertEqual(stale.read_text(), "old")

    def test_check_flags_crlf_and_non_utf8_bytes(self):
        render.main(["host", str(self.out)])
        path = self.out / "orchestrator-astra.md"
        for content in (path.read_bytes().replace(b"\n", b"\r\n"),
                        b"\xff\xfe"):
            with self.subTest(content=content[:4]):
                path.write_bytes(content)
                code, report = self.check()
                self.assertEqual((code, report), (1, f"stale: {path}\n"))

    def test_render_repairs_a_stale_file_and_keeps_other_files(self):
        render.main(["host", str(self.out)])
        sentinel = self.out / "mail.md"
        sentinel.write_text("keep")
        (self.out / "orchestrator-qwen.md").write_text("old")
        self.assertEqual(render.main(["host", str(self.out)]), 0)
        self.assertEqual(self.check(), (0, ""))
        self.assertEqual(sentinel.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
