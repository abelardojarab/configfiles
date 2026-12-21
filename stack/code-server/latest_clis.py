#!/usr/bin/env python3
"""Prints --build-arg flags that move code-server's agent CLIs to latest.

systemd/code-server-rebuild.service passes them to `docker compose
build`, so the weekly rebuild installs the newest stable Claude Code,
Gemini CLI, opencode, Grok, Codex and Copilot CLI. Each flag overrides
an ARG pin in Dockerfile with the release's version and the checksum
its publisher lists for it, which the Dockerfile still checks.

A tool whose release cannot be read, or whose reply does not hold a
well-formed version and checksum, keeps its Dockerfile pin: a line on
stderr names it, and the other tools still move. aider is not here: it
comes from PyPI by version alone.

Usage: latest_clis.py
"""
import base64
import http.client
import json
import re
import sys
import urllib.request

_CLAUDE = ("https://storage.googleapis.com/"
           "claude-code-dist-86c565f3-f756-42ad-8dfa-d59b1c096819/"
           "claude-code-releases")
_GITHUB = "https://api.github.com/repos"
_NPM = "https://registry.npmjs.org/@xai-official"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SHA512 = re.compile(r"[0-9a-f]{128}")
# A value goes through sh's word splitting in the service, so it may
# hold no space, quote or glob character.
_PLAIN = re.compile(r"[A-Za-z0-9._/:-]+")


def _fetch(url):
    """Returns the body at url; raises OSError when it cannot be read.

    http.client's errors for a truncated or garbled reply, or a bad URL,
    are not OSErrors, so they are raised as one.
    """
    request = urllib.request.Request(
        url, headers={"User-Agent": "code-server-rebuild"})
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return reply.read()
    except http.client.HTTPException as error:
        raise OSError(f"{type(error).__name__}: {error}") from error


def _get_json(url):
    """Returns the JSON at url; raises OSError or ValueError on failure."""
    return json.loads(_fetch(url))


def _removeprefix(text, prefix):
    """Returns text without prefix, as Python 3.9's str.removeprefix."""
    return text[len(prefix):] if text.startswith(prefix) else text


def _github(repo, names):
    """Returns (tag, {name: sha256}) of repo's newest release with names.

    Drafts, prereleases and releases missing any of the named assets
    are skipped, since some repositories publish other products' releases
    beside the CLI's. Raises LookupError when none of the newest 30
    qualifies.
    """
    for release in _get_json(f"{_GITHUB}/{repo}/releases?per_page=30"):
        if release["draft"] or release["prerelease"]:
            continue
        digests = {asset["name"]: asset.get("digest") or ""
                   for asset in release["assets"]}
        if all(name in digests for name in names):
            return release["tag_name"], {
                name: _removeprefix(digests[name], "sha256:")
                for name in names}
    raise LookupError(f"no stable release of {repo} has {names}")


def _claude():
    """Returns Claude Code's latest version and its manifest's SHA-256."""
    version = _fetch(f"{_CLAUDE}/latest").decode().strip()
    manifest = _get_json(f"{_CLAUDE}/{version}/manifest.json")
    return {"CLAUDE_VERSION": version,
            "CLAUDE_SUM": manifest["platforms"]["linux-x64"]["checksum"]}


def _gemini():
    """Returns the Gemini CLI's latest bundle path and SHA-256."""
    name = "gemini-cli-bundle.zip"
    tag, sums = _github("google-gemini/gemini-cli", [name])
    return {"GEMINI_ZIP": f"{tag}/{name}", "GEMINI_SUM": sums[name]}


def _opencode():
    """Returns opencode's latest tarball path and SHA-256."""
    name = "opencode-linux-x64.tar.gz"
    tag, sums = _github("anomalyco/opencode", [name])
    return {"OC_TGZ": f"{tag}/{name}", "OC_SUM": sums[name]}


def _grok():
    """Returns Grok's latest tarball name and SHA-512, in hex.

    The version is the main package's latest tag: the platform
    package's own latest tag lags behind it. Raises ValueError when the
    integrity is not SHA-512.
    """
    version = _get_json(f"{_NPM}/grok")["dist-tags"]["latest"]
    dist = _get_json(f"{_NPM}/grok-linux-x64/{version}")["dist"]
    integrity = dist["integrity"]
    if not integrity.startswith("sha512-"):
        raise ValueError(f"grok's integrity is not SHA-512: {integrity}")
    digest = base64.b64decode(_removeprefix(integrity, "sha512-"))
    return {"GROK_TGZ": dist["tarball"].rsplit("/", 1)[1],
            "GROK_SUM": digest.hex()}


def _codex():
    """Returns Codex's latest release URL and both binaries' SHA-256s."""
    cli = "codex-x86_64-unknown-linux-musl.tar.gz"
    host = "codex-code-mode-host-x86_64-unknown-linux-musl.tar.gz"
    tag, sums = _github("openai/codex", [cli, host])
    return {"CODEX_URL": f"https://github.com/openai/codex/releases/"
                         f"download/{tag}",
            "CODEX_SUM": sums[cli], "CODEX_HSUM": sums[host]}


def _copilot():
    """Returns the Copilot CLI's latest tarball path and SHA-256."""
    name = "copilot-linux-x64.tar.gz"
    tag, sums = _github("github/copilot-cli", [name])
    return {"COPILOT_TGZ": f"{tag}/{name}", "COPILOT_SUM": sums[name]}


# (name in the stderr line, resolver) for each tool.
_RESOLVERS = (("claude", _claude), ("gemini", _gemini),
              ("opencode", _opencode), ("grok", _grok), ("codex", _codex),
              ("copilot", _copilot))


def _check(args):
    """Returns args; raises ValueError on a malformed value.

    GROK_SUM must be 128 hex digits and every other *SUM 64; every
    value must be plain enough to survive the service's word splitting.
    """
    for name, value in args.items():
        if not _PLAIN.fullmatch(value):
            raise ValueError(f"{name} is not a plain value: {value!r}")
        if name.endswith("SUM"):
            digits = _SHA512 if name == "GROK_SUM" else _SHA256
            if not digits.fullmatch(value):
                raise ValueError(f"{name} is not a checksum: {value!r}")
    return args


def build_args():
    """Returns the --build-arg flags for every tool that resolves.

    A tool that fails (network, HTTP, JSON, a missing field, a field of
    the wrong type or a malformed value) is reported on stderr and left
    out.
    """
    flags = []
    for tool, resolve in _RESOLVERS:
        try:
            args = _check(resolve())
        except (OSError, ValueError, LookupError, TypeError,
                AttributeError) as error:
            print(f"latest_clis: keeping the Dockerfile pin for "
                  f"{tool}: {error}", file=sys.stderr)
            continue
        for name, value in args.items():
            flags += ["--build-arg", f"{name}={value}"]
    return flags


if __name__ == "__main__":
    print(" ".join(build_args()))
