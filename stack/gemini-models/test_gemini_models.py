"""Tests for gemini_models.py's parsing and verdicts, without a network."""
import http.client
import unittest
from unittest import mock

import gemini_models

_LITELLM = """\
  # gemini-4-neon was here before
  - model_name: gemini-old
    litellm_params:
      model: openai/gemini-4-neon-xhigh
      api_base: http://cli-proxy-api:8317/v1
  - model_name: gemini-4-hydrogen
    litellm_params:
      model: openai/gemini-4-hydrogen
      api_base: http://cli-proxy-api:8317/v1
  - model_name: copilot/gemini-4-hydrogen
    litellm_params:
      model: openai/gemini-4-hydrogen
      api_base: https://api.githubcopilot.com
""".replace("gemini-old", "gemini-3.8-flash-high")


def _names(text):
    return [use.name for use in gemini_models.find_uses(text)]


def _renamed(text, old, new):
    return gemini_models.replace_name(
        text, gemini_models.find_uses(text), old, new)


class IsModelTest(unittest.TestCase):

    def test_takes_whole_names_only(self):
        for name, expected in (("gemini-4-neon", True),
                               ("copilot/gemini-helium", True),
                               ("openai/gemini-4-neon", False),
                               ("gemini-4-neon-mcp", False)):
            with self.subTest(name=name):
                self.assertEqual(gemini_models.is_model(name), expected)


class FindUsesTest(unittest.TestCase):

    def test_reads_the_spellings_of_configs_and_wrappers(self):
        for text, name in (
                ("model: 'gemini-4-neon-2-high'", "gemini-4-neon-2-high"),
                ("--alias neon:openai/gemini-4-neon \\", "gemini-4-neon"),
                ("X_MODEL=gemini-nano-banana-3", "gemini-nano-banana-3"),
                ('"openai/copilot/gemini-helium"', "copilot/gemini-helium"),
                ("use gemini-3.8-flash.", "gemini-3.8-flash")):
            with self.subTest(text=text):
                self.assertEqual(_names(text), [name])

    def test_skips_labels_paths_and_other_words(self):
        for text in ("name: 'gemini-4-neon-xhigh-mcp'",
                     '"usage_id": "copilot-gemini-4-hydrogen"',
                     '  "active_profile": "gemini-4-neon-xhigh"',
                     "profiles/gemini-4-neon.json", "gemini-worker"):
            with self.subTest(text=text):
                self.assertEqual(_names(text), [])

    def test_gives_line_and_comment(self):
        uses = gemini_models.find_uses("a\nx: 1  # gemini-4-a\ny: gemini-4-b")
        self.assertEqual([(use.line, use.comment) for use in uses],
                         [(2, True), (3, False)])

    def test_a_copilot_route_ends_with_its_block(self):
        fallback = "general:\n  - gemini-4-hydrogen: [x]"
        self.assertEqual(_names(_LITELLM + fallback)[-1], "gemini-4-hydrogen")

    def test_a_commented_url_makes_no_copilot_route(self):
        self.assertEqual(
            _names("- model_name: gemini-4-a\n"
                   "  # was https://api.githubcopilot.com"), ["gemini-4-a"])

    def test_reads_a_copilot_route_at_the_very_end(self):
        self.assertEqual(_names(_LITELLM.rstrip("\n"))[-1],
                         "copilot/gemini-4-hydrogen")

    def test_tells_a_copilot_upstream_from_the_proxys(self):
        self.assertEqual(_names(_LITELLM)[3:], [
            "gemini-4-hydrogen", "gemini-4-hydrogen",
            "copilot/gemini-4-hydrogen", "copilot/gemini-4-hydrogen"])


class ReplaceNameTest(unittest.TestCase):

    def test_leaves_copilots_route_comments_and_longer_names(self):
        text = _LITELLM + "# gemini-4-hydrogen\n- gemini-4-hydrogen-tiered\n"
        self.assertEqual(
            _renamed(
                text, "gemini-4-hydrogen", "gemini-helium-high"),
            text.replace("name: gemini-4-hydrogen", "name: gemini-helium-high")
            .replace("openai/gemini-4-hydrogen",
                     "openai/gemini-helium-high", 1))

    def test_renames_copilots_route_with_its_upstream(self):
        changed = _renamed(
            _LITELLM, "copilot/gemini-4-hydrogen", "copilot/gemini-helium")
        self.assertEqual(_names(changed)[3:], [
            "gemini-4-hydrogen", "gemini-4-hydrogen",
            "copilot/gemini-helium", "copilot/gemini-helium"])
        self.assertIn("model: openai/gemini-helium\n", changed)


class AnsweringTest(unittest.TestCase):

    def test_a_reply_without_a_model_is_an_error(self):
        for body in (None, [], {}, {"model": None}, {"model": ""},
                     {"model": 1}):
            with self.subTest(body=body), mock.patch.object(
                    gemini_models, "_ask", return_value=body):
                reply = gemini_models.answering("gemini-4-neon", "key")
                self.assertEqual(reply.error, "the reply names no model")

    def test_gives_the_model_that_replied(self):
        with mock.patch.object(gemini_models, "_ask",
                               return_value={"model": "gemini-4-b"}):
            self.assertEqual(gemini_models.answering("gemini-4-a", "key"),
                             gemini_models.Reply("gemini-4-b", None))

    def test_a_failed_request_is_an_error(self):
        for error in (OSError("502"), ValueError("502"),
                      http.client.HTTPException("502")):
            with self.subTest(error=error), mock.patch.object(
                    gemini_models, "_ask", side_effect=error):
                self.assertEqual(
                    gemini_models.answering("gemini-4-neon", "key").error,
                    f"{type(error).__name__}: 502")


class JudgeTest(unittest.TestCase):

    def test_verdict_for_each_state(self):
        offered = {"gemini-4-carbon-high", "gemini-4-neon-xhigh",
                   "copilot/gemini-helium"}
        aliases = gemini_models.litellm_aliases(_LITELLM)
        neon = gemini_models.Reply("gemini-4-neon-default", None)
        failed = gemini_models.Reply(None, "502")
        for name, answered, fine, words in (
                ("gemini-4-neon-xhigh", {"gemini-4-neon-xhigh": neon}, True,
                 "ok"),
                ("gemini-4-carbon-high", {"gemini-4-carbon-high": neon},
                 False, "SWAPPED: gemini-4-neon-default"),
                ("gemini-4-carbon-high", {"gemini-4-carbon-high": failed},
                 False, "FAILED: 502"),
                ("copilot/gemini-helium", {}, True, "offered"),
                ("gemini-3.8-flash-high", {}, True,
                 "alias of gemini-4-neon-xhigh"),
                ("gemini-3.7-flash", {}, False, "GONE")):
            with self.subTest(name=name, answered=answered):
                verdict = gemini_models.judge(
                    name, offered, answered, aliases)
                self.assertEqual(verdict[0], fine)
                self.assertIn(words, verdict[1])

    def test_aliases_hold_only_routes_under_another_name(self):
        self.assertEqual(gemini_models.litellm_aliases(_LITELLM),
                         {"gemini-3.8-flash-high": "gemini-4-neon-xhigh"})


if __name__ == "__main__":
    unittest.main()
