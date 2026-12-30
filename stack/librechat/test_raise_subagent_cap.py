"""Tests for raise_subagent_cap.js, run on a small copy of the app's layout."""
import gzip
import hashlib
import pathlib
import subprocess
import tempfile
import unittest

_SCRIPT = pathlib.Path(__file__).with_name("raise_subagent_cap.js")
_SERVER = "const MAX_SUBAGENTS = 10;\n"
_BUNDLE = ("other.length<10&&x;function A({currentAgentId:t}){"
           "a.length<10&&b;c.length<10&&d;" + " " * 800 +
           "f({currentAgentId:t});`com_ui_agent_subagents_subtitle`;"
           "e.length>=10&&g;({max:10});`com_ui_agent_subagents_max`,{0:10}"
           ";z.length<10&&y")
_PATCHED = ("other.length<10&&x;function A({currentAgentId:t}){"
            "a.length<12&&b;c.length<12&&d;" + " " * 800 +
            "f({currentAgentId:t});`com_ui_agent_subagents_subtitle`;"
            "e.length>=12&&g;({max:12});`com_ui_agent_subagents_max`,{0:12}"
            ";z.length<10&&y")
_WORKER = ('[{url:"assets/index.a-b.js",revision:null},'
           '{url:"assets/other.js",revision:null}]')


class RaiseSubagentCapTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.dist = self.root / "packages/data-provider/dist"
        self.client = self.root / "client/dist"
        self.bundle = self.client / "assets/index.a-b.js"
        self.dist.mkdir(parents=True)
        self.bundle.parent.mkdir(parents=True)
        self.server_files = [self.dist / "data-service-a.js",
                             self.dist / "data-service-b.mjs"]
        for path in self.server_files:
            path.write_text(_SERVER)
        (self.dist / "data-service-a.js.map").write_text("{}")
        self.bundle.write_text(_BUNDLE)
        (self.client / "sw.js").write_text(_WORKER)

    def run_script(self, cap="12"):
        return subprocess.run(
            ["node", str(_SCRIPT), cap, str(self.root)], check=False,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True)

    def assert_fails(self, reason, cap="12"):
        result = self.run_script(cap)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(reason, result.stderr)

    def test_patches_server_and_client(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in self.server_files:
            self.assertEqual(path.read_text(), _SERVER.replace("10", "12"))
        self.assertEqual(self.bundle.read_text(), _PATCHED)
        self.assertEqual(len(list(self.bundle.parent.iterdir())), 1)

    def test_regenerates_compressed_copies(self):
        for suffix in (".gz", ".br"):
            pathlib.Path(str(self.bundle) + suffix).write_bytes(b"old")
        self.assertEqual(self.run_script().returncode, 0)
        packed = pathlib.Path(str(self.bundle) + ".gz").read_bytes()
        self.assertEqual(gzip.decompress(packed).decode(), _PATCHED)
        text = subprocess.run(
            ["node", "-e", "process.stdout.write(require('zlib')"
             ".brotliDecompressSync(require('fs').readFileSync("
             "process.argv[1])))", str(self.bundle) + ".br"],
            check=True, stdout=subprocess.PIPE).stdout
        self.assertEqual(text.decode(), _PATCHED)

    def test_service_worker_gets_the_new_revision(self):
        self.assertEqual(self.run_script().returncode, 0)
        digest = hashlib.md5(_PATCHED.encode()).hexdigest()
        self.assertEqual((self.client / "sw.js").read_text(),
                         _WORKER.replace("null", '"%s"' % digest, 1))

    def test_stops_when_service_worker_entry_is_missing(self):
        (self.client / "sw.js").write_text("[]")
        self.assert_fails("sw.js")

    def test_stops_on_changed_server_constant(self):
        (self.dist / "data-service-a.js").write_text(
            "const MAX_SUBAGENTS = 20;")
        self.assert_fails("data-service-a.js")

    def test_stops_on_wrong_number_of_server_files(self):
        extra = self.dist / "data-service-c.js"
        extra.write_text(_SERVER)
        self.assert_fails("expected 2 data-service files")
        extra.unlink()
        (self.dist / "data-service-a.js").unlink()
        self.assert_fails("expected 2 data-service files")

    def test_stops_on_changed_client_component(self):
        self.bundle.write_text(_BUNDLE.replace("c.length<10", "c.length<9"))
        self.assert_fails("expected x2")

    def test_stops_on_wrong_number_of_bundles(self):
        extra = self.bundle.with_name("extra.js")
        extra.write_text(_BUNDLE)
        self.assert_fails("expected 1 client bundle")

    def test_stops_without_a_bundle(self):
        self.bundle.unlink()
        self.assert_fails("expected 1 client bundle")

    def test_rejects_a_bad_cap(self):
        for cap in ("9", "12.5", "x"):
            with self.subTest(cap=cap):
                self.assert_fails("10 or more", cap)


if __name__ == "__main__":
    unittest.main()
