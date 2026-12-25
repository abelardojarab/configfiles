"""Downloads the game, its loader, mods, a shader and a resource pack.

Run at image build: install.py <folder>. Leaves there libraries/, assets/,
mods/, shaderpacks/, resourcepacks/, classpath and asset_index.
"""
import concurrent.futures
import hashlib
import io
import json
import pathlib
import platform
import re
import sys
import urllib.parse
import urllib.request
import zipfile

GAME = "26.2"
LOADER = "0.20.1"
# Modrinth project: version. Those that must fit the server's recordings
# are Flashback (reads them) and the game version.
MODS = {
    "fabric-api": "0.161.2+26.2",
    "flashback": "0.43.6",
    "iris": "1.11.4+26.2-fabric",
    # Iris 1.11.4 refuses Sodium 0.9.4
    "sodium": "mc26.2-0.9.2-fabric",
    # how the characters look: skins with depth, arms that hold and use
    # things, and (for Fresh Animations) faces and limbs that move
    "3dskinlayers": "1.12.0",
    "not-enough-animations": "1.12.8",
    "entity-model-features": "3.3.17-fabric-26.2",
    "entitytexturefeatures": "7.2.11-fabric-26.2",
    # a torch in the hand lights the mine
    "lambdynamiclights": "4.12.5+26.2",
}
_RESOURCE_PACKS = {"fresh-animations": "1.11.3"}
SHADERS = {"complementary-reimagined": "r5.10.1"}
# Its blur grows with the blocks between a thing and the focus, however far
# off both are: a whole city looks like a toy. A lens blurs less the
# further away it is focused; full strength up to 12 blocks here.
_BLUR_FILE = "shaders/program/composite3.glsl"
_BLUR = "clamp(abs(lViewPos0 * 0.005 - pow2(vsBrightness)), 0.0, 0.1)"
_LENS = "pow2(min(1.0, 0.06 / max(pow2(vsBrightness), 0.001)))"
# Mojang and Flashback bring native code for x86 only. On ARM it comes from
# LWJGL's and JavaCV's own builds.
_ARM = platform.machine() == "aarch64"
# Flashback has ffmpeg 8.1.2, whose NVENC needs driver 610. That of 8.0.1
# needs 570, and ubuntu05 has 595.
_JAVACV_NATIVES = ("javacpp:1.5.14", "ffmpeg:8.0.1-1.5.13")
_MAVEN = "https://repo1.maven.org/maven2"
MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
FABRIC = "https://meta.fabricmc.net/v2/versions/loader"
MODRINTH = "https://api.modrinth.com/v2/project"
ASSETS = "https://resources.download.minecraft.net"


def fetch(url):
    """Returns the bytes at url. Raises OSError after three failed tries."""
    request = urllib.request.Request(
        url, headers={"User-Agent": "minecraft-live-build"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as reply:
                return reply.read()
        except OSError:
            if attempt == 2:
                raise
    raise AssertionError("unreachable")


def save(url, path, algorithm=None, digest=None):
    """Writes the file at url to path, and returns path.

    Raises ValueError when it does not have the digest, if one is given,
    and OSError when it cannot be downloaded or written.
    """
    data = fetch(url)
    if digest and hashlib.new(algorithm, data).hexdigest() != digest:
        raise ValueError(f"wrong {algorithm} for {url}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def for_linux(library):
    """Returns whether the game loads library on 64-bit Linux."""
    name = library["name"]
    if "natives-" in name and not name.endswith("natives-linux"):
        return False
    rules = library.get("rules")
    if not rules:
        return True
    allowed = False
    for rule in rules:
        if rule.get("os", {}).get("name", "linux") == "linux":
            allowed = rule["action"] == "allow"
    return allowed


def maven_path(name):
    """Returns the path of group:artifact:version in a Maven repository."""
    group, artifact, version = name.split(":")
    return (f"{group.replace('.', '/')}/{artifact}/{version}/"
            f"{artifact}-{version}.jar")


def _arm_natives(name):
    """Returns (url, path) of LWJGL's ARM build of a library for x86.

    name is Mojang's, as in org.lwjgl:lwjgl-glfw:3.4.1:natives-linux.
    """
    _, artifact, version, _ = name.split(":")
    # Mojang has a version of its own of one: 3.4.1-mojang-2.15.0.3
    version = re.match(r"[\d.]+", version)[0]
    path = (f"org/lwjgl/{artifact}/{version}/"
            f"{artifact}-{version}-natives-linux-arm64.jar")
    return f"{_MAVEN}/{path}", path


def _add_arm_natives(jar):
    """Adds JavaCV's native code for ARM to Flashback's jar.

    Raises what fetch raises.
    """
    with zipfile.ZipFile(jar, "a", zipfile.ZIP_DEFLATED) as mod:
        for name in _JAVACV_NATIVES:
            artifact, version = name.split(":")
            url = (f"{_MAVEN}/org/bytedeco/{artifact}/{version}/"
                   f"{artifact}-{version}-linux-arm64.jar")
            with zipfile.ZipFile(io.BytesIO(fetch(url))) as pack:
                for path in pack.namelist():
                    if path.endswith("/") or not path.startswith("org/"):
                        continue
                    mod.writestr(path, pack.read(path))


def modrinth(project, version, folder):
    """Saves a Modrinth project's file for one version into folder.

    Returns its path. Raises LookupError when GAME has no such version,
    and what fetch and save raise.
    """
    choices = json.loads(fetch(f"{MODRINTH}/{project}/version"))
    for each in choices:
        fits = GAME in each["game_versions"]
        if each["version_number"] == version and fits:
            files = each["files"]
            file = next((some for some in files if some.get("primary")),
                        files[0])
            path = folder / file["filename"]
            return save(file["url"], path, "sha512",
                        file["hashes"]["sha512"])
    raise LookupError(f"{project} {version} for {GAME}")


def _soften(path):
    """Makes the shader pack at path blur distant shots less.

    Raises ValueError, and leaves the pack, when _BLUR is not once
    in its _BLUR_FILE.
    """
    with zipfile.ZipFile(path) as pack:
        files = [(name, pack.read(name)) for name in pack.namelist()]
    if [data.count(_BLUR.encode()) for name, data in files
            if name == _BLUR_FILE] != [1]:
        raise ValueError(f"another blur in {path}")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as pack:
        for name, data in files:
            if name == _BLUR_FILE:
                data = data.replace(_BLUR.encode(),
                                    f"({_BLUR} * {_LENS})".encode())
            pack.writestr(name, data)


def main(root):
    """Fills root with all that the client needs.

    Raises what fetch, save and modrinth raise, and StopIteration when
    Mojang does not list GAME.
    """
    versions = json.loads(fetch(MANIFEST))["versions"]
    url = next(each["url"] for each in versions if each["id"] == GAME)
    game = json.loads(fetch(url))
    profile = json.loads(fetch(
        f"{FABRIC}/{urllib.parse.quote(GAME)}/{LOADER}/profile/json"))
    libraries = root / "libraries"
    index = game["assetIndex"]
    client = game["downloads"]["client"]
    # url, path, algorithm, digest
    files = [(client["url"], libraries / "client.jar", "sha1",
              client["sha1"])]
    loader_names = {each["name"].rsplit(":", 1)[0]
                    for each in profile["libraries"]}
    for library in filter(for_linux, game["libraries"]):
        # the loader brings its own version of some
        if library["name"].rsplit(":", 1)[0] in loader_names:
            continue
        jar = library["downloads"]["artifact"]
        if _ARM and re.fullmatch(r"org\.lwjgl:.*:natives-linux",
                                 library["name"]):
            url, path = _arm_natives(library["name"])
            files.append((url, libraries / path, None, None))
            continue
        files.append((jar["url"], libraries / jar["path"], "sha1",
                      jar["sha1"]))
    for library in profile["libraries"]:
        path = maven_path(library["name"])
        files.append((library["url"] + path, libraries / path,
                      "sha1", library.get("sha1")))
    classpath = ":".join(str(path) for _, path, _, _ in files)
    index_path = save(index["url"],
                      root / "assets/indexes" / f"{index['id']}.json",
                      "sha1", index["sha1"])
    objects = json.loads(index_path.read_text())["objects"].values()
    for digest in {each["hash"] for each in objects}:
        part = f"{digest[:2]}/{digest}"
        files.append((f"{ASSETS}/{part}", root / "assets/objects" / part,
                      "sha1", digest))
    with concurrent.futures.ThreadPoolExecutor(24) as pool:
        for done in [pool.submit(save, *each) for each in files]:
            done.result()
    for project, version in MODS.items():
        jar = modrinth(project, version, root / "mods")
        if _ARM and project == "flashback":
            _add_arm_natives(jar)
    for project, version in SHADERS.items():
        _soften(modrinth(project, version, root / "shaderpacks"))
    for project, version in _RESOURCE_PACKS.items():
        modrinth(project, version, root / "resourcepacks")
    (root / "classpath").write_text(classpath)
    (root / "asset_index").write_text(index["id"])


if __name__ == "__main__":
    main(pathlib.Path(sys.argv[1]))
