"""Tests for latest_clis: the weekly rebuild's latest-release build args.

Run from stack/code-server: python3 -m unittest test_latest_clis
"""
import base64
import contextlib
import http.client
import io
import json
import pathlib
import re
import unittest
from unittest import mock

import latest_clis

_HERE = pathlib.Path(__file__).resolve().parent
# The real endpoints, written out so a typo in the module's fails here.
_CLAUDE = ("https://storage.googleapis.com/"
           "claude-code-dist-86c565f3-f756-42ad-8dfa-d59b1c096819/"
           "claude-code-releases")
_GITHUB = "https://api.github.com/repos"
_NPM = "https://registry.npmjs.org/@xai-official"
_SHA_ONE = "a" * 64
_SHA_TWO = "b" * 64
_GROK = bytes(range(64))


def _release(tag, names, digest=_SHA_ONE, draft=False, prerelease=False):
    """Returns one GitHub release entry with the named assets."""
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease,
            "assets": [{"name": name, "digest": f"sha256:{digest}"}
                       for name in names]}


def _replies():
    """Returns {url: body} for a run where every tool has a release."""
    tail = "releases?per_page=30"
    codex = ["codex-x86_64-unknown-linux-musl.tar.gz",
             "codex-code-mode-host-x86_64-unknown-linux-musl.tar.gz"]
    replies = {
        f"{_CLAUDE}/latest": "2.1.9\n",
        f"{_CLAUDE}/2.1.9/manifest.json":
            {"platforms": {"linux-x64": {"checksum": _SHA_ONE}}},
        f"{_GITHUB}/google-gemini/gemini-cli/{tail}":
            [_release("v0.9.0", ["gemini-cli-bundle.zip"])],
        f"{_GITHUB}/anomalyco/opencode/{tail}":
            [_release("process-daemon-v0.6.1", ["daemon.tgz"]),
             _release("v2.6.6", ["opencode-linux-x64.tar.gz"])],
        f"{_NPM}/grok": {"dist-tags": {"latest": "1.0.116"}},
        f"{_NPM}/grok-linux-x64/1.0.116": {"dist": {
            "integrity": "sha512-" + base64.b64encode(_GROK).decode(),
            "tarball": "https://r/-/grok-linux-x64-1.0.116.tgz"}},
        f"{_GITHUB}/openai/codex/{tail}":
            [_release("rust-v0.180.0-alpha.1", codex, prerelease=True),
             _release("rust-v0.179.1", codex[:1]),
             _release("rust-v0.179.0", codex[:1], digest=_SHA_TWO)],
        f"{_GITHUB}/github/copilot-cli/{tail}":
            [_release("v1.0.130", ["copilot-linux-x64.tar.gz"],
                      draft=True),
             _release("v1.0.129", ["copilot-linux-x64.tar.gz"])],
    }
    # The code-mode host's digest differs from the CLI's.
    replies[f"{_GITHUB}/openai/codex/{tail}"][2]["assets"].extend(
        _release("", codex[1:])["assets"])
    return {url: body.encode() if isinstance(body, str)
            else json.dumps(body).encode()
            for url, body in replies.items()}


class BuildArgsTest(unittest.TestCase):

    def run_with(self, replies):
        """Returns ({name: value}, stderr) of a run on these replies."""
        def fetch(url):
            if url not in replies:
                raise OSError(f"HTTP 404 for {url}")
            return replies[url]
        stderr = io.StringIO()
        with mock.patch.object(latest_clis, "_fetch", fetch), \
                contextlib.redirect_stderr(stderr):
            flags = latest_clis.build_args()
        self.assertEqual(flags[::2], ["--build-arg"] * (len(flags) // 2))
        return dict(flag.split("=", 1) for flag in flags[1::2]), \
            stderr.getvalue()

    # Stable releases carrying every asset win over drafts, prereleases,
    # releases missing one and other products'; Grok's hex is from base64.
    def test_every_tool_resolves_to_its_newest_stable_release(self):
        args, stderr = self.run_with(_replies())
        self.assertEqual(stderr, "")
        self.assertEqual(args, {
            "CLAUDE_VERSION": "2.1.9", "CLAUDE_SUM": _SHA_ONE,
            "GEMINI_ZIP": "v0.9.0/gemini-cli-bundle.zip",
            "GEMINI_SUM": _SHA_ONE,
            "OC_TGZ": "v2.6.6/opencode-linux-x64.tar.gz", "OC_SUM": _SHA_ONE,
            "GROK_TGZ": "grok-linux-x64-1.0.116.tgz",
            "GROK_SUM": _GROK.hex(),
            "CODEX_URL": "https://github.com/openai/codex/releases/"
                         "download/rust-v0.179.0",
            "CODEX_SUM": _SHA_TWO, "CODEX_HSUM": _SHA_ONE,
            "COPILOT_TGZ": "v1.0.129/copilot-linux-x64.tar.gz",
            "COPILOT_SUM": _SHA_ONE})

    # A digest without its sha256: prefix is used whole, as
    # str.removeprefix would leave it, not cut short.
    def test_a_digest_without_its_prefix_is_used_whole(self):
        replies = _replies()
        release = _release("v0.9.0", ["gemini-cli-bundle.zip"])
        release["assets"][0]["digest"] = _SHA_TWO
        replies[f"{_GITHUB}/google-gemini/gemini-cli/"
                "releases?per_page=30"] = json.dumps([release]).encode()
        args, stderr = self.run_with(replies)
        self.assertEqual((args["GEMINI_SUM"], stderr), (_SHA_TWO, ""))

    # A null where npm should give a string keeps Grok on its pin;
    # opencode still moves.
    def test_a_null_grok_integrity_keeps_its_pin_and_opencode_moves(self):
        replies = _replies()
        url = f"{_NPM}/grok-linux-x64/1.0.116"
        metadata = json.loads(replies[url])
        metadata["dist"]["integrity"] = None
        replies[url] = json.dumps(metadata).encode()
        args, stderr = self.run_with(replies)
        self.assertNotIn("GROK_SUM", args)
        self.assertIn("OC_TGZ", args)
        self.assertIn("pin for grok: 'NoneType'", stderr)

    # One tool's failure leaves only that tool on its pin.
    def test_a_failing_tool_keeps_its_pin_and_the_others_move(self):
        replies = _replies()
        del replies[f"{_CLAUDE}/latest"]
        replies[f"{_GITHUB}/github/copilot-cli/"
                "releases?per_page=30"] = b"[]"
        args, stderr = self.run_with(replies)
        self.assertNotIn("CLAUDE_VERSION", args)
        self.assertNotIn("COPILOT_TGZ", args)
        self.assertIn("GEMINI_ZIP", args)
        self.assertIn("pin for claude: HTTP 404", stderr)
        self.assertIn("pin for copilot: no stable release", stderr)

    # A truncated reply raises no OSError from http.client; it must
    # still leave each tool on its pin rather than stop the build.
    def test_a_broken_http_reply_keeps_every_pin(self):
        stderr = io.StringIO()
        broken = http.client.IncompleteRead(b"partial")
        with mock.patch.object(latest_clis.urllib.request, "urlopen",
                               side_effect=broken), \
                contextlib.redirect_stderr(stderr):
            self.assertEqual(latest_clis.build_args(), [])
        self.assertEqual(stderr.getvalue().count(": IncompleteRead: "), 6)

    # A malformed checksum or a value with a space is not passed on.
    def test_a_malformed_value_keeps_the_pin(self):
        replies = _replies()
        replies[f"{_CLAUDE}/2.1.9/manifest.json"] = json.dumps(
            {"platforms": {"linux-x64": {"checksum": "abc"}}}).encode()
        replies[f"{_GITHUB}/google-gemini/gemini-cli/"
                "releases?per_page=30"] = json.dumps(
            [_release("v0.9 0", ["gemini-cli-bundle.zip"])]).encode()
        args, stderr = self.run_with(replies)
        self.assertNotIn("CLAUDE_SUM", args)
        self.assertNotIn("GEMINI_ZIP", args)
        self.assertIn("OC_TGZ", args)
        self.assertIn("CLAUDE_SUM is not a checksum", stderr)
        self.assertIn("GEMINI_ZIP is not a plain value", stderr)

    # A Grok digest of another algorithm is refused.
    def test_grok_needs_a_sha512_integrity(self):
        replies = _replies()
        url = f"{_NPM}/grok-linux-x64/1.0.116"
        dist = json.loads(replies[url])
        dist["dist"]["integrity"] = "sha1-" + base64.b64encode(
            b"x" * 20).decode()
        replies[url] = json.dumps(dist).encode()
        args, stderr = self.run_with(replies)
        self.assertNotIn("GROK_SUM", args)
        self.assertIn("grok's integrity is not SHA-512", stderr)

    # Replies of the wrong shape keep the pin: a null asset digest, a
    # null manifest and a SHA-512 integrity of the wrong length.
    def test_a_reply_of_the_wrong_shape_keeps_the_pin(self):
        replies = _replies()
        release = _release("v0.9.0", ["gemini-cli-bundle.zip"])
        release["assets"][0]["digest"] = None
        replies[f"{_GITHUB}/google-gemini/gemini-cli/"
                "releases?per_page=30"] = json.dumps([release]).encode()
        replies[f"{_CLAUDE}/2.1.9/manifest.json"] = b"null"
        url = f"{_NPM}/grok-linux-x64/1.0.116"
        metadata = json.loads(replies[url])
        metadata["dist"]["integrity"] = "sha512-" + base64.b64encode(
            b"x" * 32).decode()
        replies[url] = json.dumps(metadata).encode()
        args, stderr = self.run_with(replies)
        for name in ("GEMINI_SUM", "CLAUDE_SUM", "GROK_SUM"):
            self.assertNotIn(name, args)
        self.assertIn("OC_TGZ", args)
        self.assertIn("GEMINI_SUM is not a plain value: ''", stderr)
        self.assertIn("pin for claude: 'NoneType'", stderr)
        self.assertIn("GROK_SUM is not a checksum", stderr)

    # A name the Dockerfile does not declare would be ignored by the
    # build with only a warning, leaving that tool on its pin for good.
    def test_every_build_arg_is_an_arg_in_the_dockerfile(self):
        declared = set(re.findall(r"^ARG (\w+)=",
                                  (_HERE / "Dockerfile").read_text(),
                                  re.MULTILINE))
        args, _ = self.run_with(_replies())
        self.assertEqual(len(args), 13)
        self.assertEqual(set(args) - declared, set())


if __name__ == "__main__":
    unittest.main()
