"""Tests of what the image build downloads, without a network.

Run in this folder: python3 -m unittest test_install
"""
import hashlib
import io
import json
import os
import pathlib
import tempfile
import unittest
import zipfile
from unittest import mock

import install

# pylint: disable=protected-access


def library(name, *rules):
    found = {"name": name}
    if rules:
        found["rules"] = [
            {"action": action, **({"os": {"name": system}} if system else {})}
            for action, system in rules]
    return found


class InstallTest(unittest.TestCase):
    def test_libraries_for_linux(self):
        for wanted, each in (
                (True, library("a:b:1")),
                (True, library("a:b:1:natives-linux")),
                (False, library("a:b:1:natives-linux-arm64")),
                (False, library("a:b:1:natives-windows")),
                (True, library("a:b:1", ("allow", "linux"))),
                (False, library("a:b:1", ("allow", "osx"))),
                (True, library("a:b:1", ("allow", None),
                               ("disallow", "osx"))),
                (False, library("a:b:1", ("allow", None),
                                ("disallow", "linux")))):
            with self.subTest(each=each):
                self.assertEqual(install.for_linux(each), wanted)

    def test_maven_path(self):
        self.assertEqual(install.maven_path("net.fabricmc:loader:0.20.1"),
                         "net/fabricmc/loader/0.20.1/loader-0.20.1.jar")

    def test_a_wrong_digest_is_refused(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(install, "fetch", return_value=b"jar"):
            path = pathlib.Path(folder, "deep", "a.jar")
            with self.assertRaises(ValueError):
                install.save("url", path, "sha1", "0" * 40)
            self.assertFalse(path.exists())
            install.save("url", path, "sha1",
                         hashlib.sha1(b"jar").hexdigest())
            self.assertEqual(path.read_bytes(), b"jar")

    def test_a_mod_must_fit_the_game(self):
        file = {"url": "url", "filename": "mod.jar",
                "hashes": {"sha512": hashlib.sha512(b"jar").hexdigest()}}
        listing = json.dumps([{"version_number": "1", "files": [file],
                               "game_versions": ["1.0"]}]).encode()
        with mock.patch.object(install, "fetch", return_value=listing), \
                self.assertRaises(LookupError):
            install.modrinth("mod", "1", pathlib.Path("unused"))

    def test_the_right_version_of_a_mod_is_saved(self):
        def version(number, game, kinds=("sources", "mod")):
            files = [{"url": f"{number}-{game}-{kind}",
                      "filename": f"{kind}.jar", "primary": kind == "mod",
                      "hashes": {"sha512": hashlib.sha512(b"jar").hexdigest()}}
                     for kind in kinds]
            return {"version_number": number, "game_versions": [game],
                    "files": files}
        listing = json.dumps([version("2", install.GAME), version("1", "1.0"),
                              version("1", install.GAME),
                              version("3", install.GAME, ["one", "other"])
                              ]).encode()
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(install, "fetch",
                                  side_effect=[listing, b"jar"] * 2) as fetch:
            path = install.modrinth("mod", "1", pathlib.Path(folder))
            self.assertEqual(path, pathlib.Path(folder, "mod.jar"))
            self.assertEqual(path.read_bytes(), b"jar")
            fetch.assert_called_with(f"1-{install.GAME}-mod")
            # none is marked as the primary file
            path = install.modrinth("mod", "3", pathlib.Path(folder))
            self.assertEqual(path, pathlib.Path(folder, "one.jar"))

    def soften(self, *files):
        """Returns {name: text} of a pack of files after soften()."""
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder, "pack.zip")
            with zipfile.ZipFile(path, "w") as pack:
                for name, text in files:
                    pack.writestr(name, text)
            before = path.read_bytes()
            try:
                install._soften(path)
            except ValueError:
                self.assertEqual(path.read_bytes(), before)
                raise
            with zipfile.ZipFile(path) as pack:
                return {name: pack.read(name).decode()
                        for name in pack.namelist()}

    def test_the_blur_is_changed_and_nothing_else(self):
        self.assertEqual(
            self.soften(("other.glsl", install._BLUR),
                        (install._BLUR_FILE, f"a {install._BLUR};")),
            {"other.glsl": install._BLUR,
             install._BLUR_FILE: f"a ({install._BLUR} * {install._LENS});"})

    def test_a_pack_with_another_blur_is_refused_and_left(self):
        for files in ([("other.glsl", install._BLUR)],
                      [(install._BLUR_FILE, "a other;")],
                      [(install._BLUR_FILE, install._BLUR * 2)]):
            with self.subTest(files=files), self.assertRaises(ValueError):
                self.soften(("first.glsl", ""), *files)

    def build(self, root, arm=False):
        """Runs main(root) on a machine and a network that are not real.

        Returns the urls fetched.
        """
        jar = {"url": "x86.jar", "path": "x86.jar", "sha1": ""}
        answers = {
            install.MANIFEST: {"versions": [
                {"id": install.GAME, "url": "game"}]},
            "game": {"assetIndex": {"id": "1", "url": "index", "sha1": ""},
                     "downloads": {"client": jar}, "libraries": [
                         {"name": f"org.lwjgl:lwjgl:3.4.1{kind}",
                          "downloads": {"artifact": jar}}
                         for kind in ("", ":natives-linux")]},
            "index": {"objects": {}}}
        fetched, natives = [], io.BytesIO()
        with zipfile.ZipFile(natives, "w") as pack:
            for path in ("org/bytedeco/", "org/bytedeco/a.so", "META-INF/a"):
                pack.writestr(path, "")

        def fetch(url):
            fetched.append(url)
            if url.startswith(install.FABRIC):
                return b'{"libraries": []}'
            answer = answers.get(url)
            if answer:
                return json.dumps(answer).encode()
            return natives.getvalue()

        def modrinth(project, _, folder):
            path = folder / f"{project}.jar"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(natives.getvalue())
            return path
        with mock.patch.multiple(
                install, fetch=fetch, modrinth=modrinth, _soften=mock.Mock(),
                _ARM=arm):
            install.main(root)
        return fetched

    def test_the_resource_packs(self):
        with tempfile.TemporaryDirectory() as folder:
            self.build(pathlib.Path(folder))
            self.assertEqual(os.listdir(folder + "/resourcepacks"),
                             ["fresh-animations.jar"])

    def native_code(self, arm):
        """Runs build() and returns what it does about native code.

        That is the urls fetched, the names in Flashback's jar and the paths
        in the classpath.
        """
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            fetched = self.build(root, arm)
            with zipfile.ZipFile(root / "mods/flashback.jar") as mod:
                return (fetched, mod.namelist(),
                        (root / "classpath").read_text().split(":"))

    def test_native_code_for_x86(self):
        fetched, inside, classpath = self.native_code(arm=False)
        self.assertEqual(fetched.count("x86.jar"), 3)
        self.assertEqual(inside, ["org/bytedeco/", "org/bytedeco/a.so",
                                  "META-INF/a"])
        self.assertEqual(len(classpath), 3)

    def test_native_code_for_arm(self):
        with mock.patch("warnings.warn"):  # the same name twice in a zip
            fetched, inside, classpath = self.native_code(arm=True)
        lwjgl = "org/lwjgl/lwjgl/3.4.1/lwjgl-3.4.1-natives-linux-arm64.jar"
        self.assertEqual(fetched.count("x86.jar"), 2)
        self.assertIn(f"{install._MAVEN}/{lwjgl}", fetched)
        self.assertEqual(len(classpath), 3)
        self.assertTrue(classpath[2].endswith(lwjgl))
        for name in ("javacpp/1.5.14/javacpp-1.5.14",
                     "ffmpeg/8.0.1-1.5.13/ffmpeg-8.0.1-1.5.13"):
            self.assertIn(f"{install._MAVEN}/org/bytedeco/{name}"
                          "-linux-arm64.jar", fetched)
        self.assertEqual(inside.count("org/bytedeco/a.so"), 3)
        self.assertEqual(inside.count("META-INF/a"), 1)
        self.assertEqual(inside.count("org/bytedeco/"), 1)

    def test_the_arm_build_of_mojangs_own_version(self):
        _, path = install._arm_natives(
            "org.lwjgl:lwjgl-freetype:3.4.1-mojang-2.15.0.3:natives-linux")
        self.assertTrue(path.endswith(
            "/3.4.1/lwjgl-freetype-3.4.1-natives-linux-arm64.jar"))

    def test_a_file_without_a_digest_is_saved(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(install, "fetch", return_value=b"jar"):
            path = install.save("url", pathlib.Path(folder, "a.jar"), "sha1")
            self.assertEqual(path.read_bytes(), b"jar")

    def test_a_failed_download_is_tried_again(self):
        reply = mock.MagicMock()
        reply.__enter__.return_value.read.return_value = b"jar"
        with mock.patch("urllib.request.urlopen",
                        side_effect=[OSError, OSError, reply]):
            self.assertEqual(install.fetch("https://a.test"), b"jar")
        with mock.patch("urllib.request.urlopen",
                        side_effect=OSError) as tries:
            with self.assertRaises(OSError):
                install.fetch("https://a.test")
        self.assertEqual(tries.call_count, 3)


if __name__ == "__main__":
    unittest.main()
