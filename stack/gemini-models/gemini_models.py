#!/usr/bin/python3
"""Checks the Gemini model names in use here, and renames one everywhere.

  gemini_models.py                    check every name in use
  gemini_models.py rename OLD NEW     show what a rename would change
  gemini_models.py rename OLD NEW --apply

The check compares the names with the live lists of cli-proxy-api (the
Antigravity and Gemini CLI logins) and GitHub Copilot, whose names start
with copilot/. It also sends each cli-proxy-api name still offered, but
for the image models, one small request, because Antigravity can answer
a listed name from another model. It exits 1 when a name is gone,
swapped or fails.

A rename leaves comments alone and prints them, copies each file to
_BACKUPS first, and ends with the restarts and rebuilds it needs. Names
that only label something, such as LibreChat's *-mcp specs, stay.
~/.gemini/settings.json is not covered: the Gemini CLI signs in to
Google itself, whose names differ from cli-proxy-api's.

The first line names the system's Python because the host's python3 on
PATH is Intel's, which has no CA certificates for Copilot's list.
"""
import argparse
import collections
import concurrent.futures
import glob
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

_HOME = os.path.expanduser("~")
_REPO = os.path.join(_HOME, "workspace/configfiles")
_BACKUPS = os.path.join(_HOME, ".local/state/gemini-models")
_PROXY = "http://127.0.0.1:8317/v1"
_COPILOT = "https://api.githubcopilot.com"
_LITELLM = "containers/litellm/config.yaml"
_MONGO = "LibreChat's saved agents and chats"
# (file pattern under the home directory, or container:pattern for files
# only that container's user can read; what a change there needs after)
_PLACES = (
    (_LITELLM, "docker restart litellm-claude-proxy"),
    ("containers/librechat/librechat.yaml", "docker restart librechat"),
    (".hermes/config.yaml", "docker restart hermes"),
    ("openhands:/home/openhands/.openhands/settings.json",
     "docker restart openhands"),
    ("openhands:/home/openhands/.openhands/profiles/*.json", ""),
    ("openhands:/home/openhands/.openhands/worker-profiles/*.json", ""),
    ("containers/ai-bots/config/npcs.json",
     "commit in ai-bots; docker restart ai-bots"),
    ("containers/ai-bots/config/behaviors.json",
     "commit in ai-bots; docker restart ai-bots"),
    ("containers/ai-bots/README.md", "commit in ai-bots"),
    (".gitconfig", ""),
    (".config/opencode/opencode.json", ""),
    (".copilot/providers.json", ""),
    ("containers/code-server/config/.copilot/providers.json", ""),
    ("containers/code-server/config/data/User/chatLanguageModels.json",
     "reload the code-server window"),
    (".local/bin/aider-*", ""),
    ("workspace/configfiles/review-kit/README.md", "commit in configfiles"),
    ("workspace/configfiles/stack/docker-compose.yml",
     "commit in configfiles; docker compose up -d librechat"),
    ("workspace/configfiles/stack/code-server/*aider*",
     "commit in configfiles; rebuild code-server"),
    ("workspace/configfiles/stack/hermes/aider-*",
     "commit in configfiles; rebuild hermes"),
    ("workspace/configfiles/stack/*-gemini/server.py",
     "commit in configfiles; restart the clients of ask-gemini"),
    ("workspace/configfiles/stack/image-gen/server.py",
     "commit in configfiles; rebuild image-gen"),
)
_MODEL = re.compile(r"(?:copilot/)?gemini-(?:\d|helium|nano)(?:[\w.-]*\w)?")
_NAME = re.compile(rf"(?<![\w./-])(?:openai/)?({_MODEL.pattern})")
_ROUTE = re.compile(r"^( *)- model_name:.*\n(?:(?:\1 .*)?\n)*", re.MULTILINE)
# OpenHands' active profile is a file name in profiles/, not a model.
_PROFILE = re.compile(r'"active_profile": *"$')
_COMMENT = re.compile(r"(?:^|\s)#")
_EFFORT = re.compile(r"-(?:xhigh|high|medium|low|tiered|default)$")

# One use of a name: text[start:end] is the name as the file spells it.
Use = collections.namedtuple("Use", "start end name line comment")
# What a request for a name got: the model that replied, or the error.
Reply = collections.namedtuple("Reply", "model error")


def is_model(name):
    """Returns whether name as a whole is a Gemini model's, not a label."""
    return bool(_MODEL.fullmatch(name)) and not name.endswith("-mcp")


def _copilot_routes(text):
    """Returns the (start, end) of each route to Copilot in litellm's text."""
    return [route.span() for route in _ROUTE.finditer(text + "\n")
            if any(_COPILOT in _COMMENT.split(line)[0]
                   for line in route.group().splitlines())]


def find_uses(text):
    """Returns a Use for each Gemini model name in text.

    In litellm's config, the upstream name of a Copilot route is given
    its copilot/ prefix, so it is not taken for cli-proxy-api's.
    """
    uses = []
    copilot_routes = _copilot_routes(text)
    for match in _NAME.finditer(text):
        name = match.group(1)
        if not is_model(name):
            continue
        line_start = text.rfind("\n", 0, match.start()) + 1
        if _PROFILE.search(text[line_start:match.start()]):
            continue
        if not name.startswith("copilot/") and any(
                start <= match.start() < end for start, end in copilot_routes):
            name = "copilot/" + name
        uses.append(Use(
            match.start(1), match.end(1), name,
            text.count("\n", 0, match.start()) + 1,
            bool(_COMMENT.search(text[line_start:match.start()]))))
    return uses


def replace_name(text, uses, old, new):
    """Returns text, whose uses are given, with old renamed to new.

    Comments keep old.
    """
    for use in reversed(uses):
        if use.name != old or use.comment:
            continue
        # The upstream name of a Copilot route is spelled without copilot/.
        bare = not text.startswith("copilot/", use.start)
        spelled = new[len("copilot/"):] if (
            bare and new.startswith("copilot/")) else new
        text = text[:use.start] + spelled + text[use.end:]
    return text


def _family(name):
    """Returns name without its reasoning effort."""
    return _EFFORT.sub("", name)


def litellm_aliases(text):
    """Returns {name: upstream} for litellm's routes under another name."""
    routes = re.findall(r"- model_name: (\S+)\n\s+litellm_params:\n"
                        r"\s+model: openai/(\S+)", text)
    return {name: model for name, model in routes
            if name not in (model, "copilot/" + model)}


def judge(name, offered, answered, aliases):
    """Returns (whether name is fine, what to say about it).

    offered holds the names the providers list, answered maps each name
    that was asked to its Reply, aliases maps litellm's to their upstream.
    """
    if name not in offered:
        if name in aliases:
            return True, f"litellm's alias of {aliases[name]}"
        return False, "GONE: no longer offered"
    reply = answered.get(name)
    if reply is None:
        return True, "offered"
    if reply.error:
        return False, f"FAILED: {reply.error}"
    if _family(reply.model) != _family(name):
        return False, f"SWAPPED: {reply.model} answers"
    return True, f"ok, {reply.model} answers"


def _run(*command, text=None):
    """Returns the output of command.

    Raises CalledProcessError when it fails, TimeoutExpired after a
    minute and OSError when it cannot start.
    """
    return subprocess.run(command, input=text, check=True, timeout=60,
                          stdout=subprocess.PIPE, encoding="utf-8").stdout


def _places():
    """Yields (place, what a change needs after) for each existing file."""
    for pattern, after in _PLACES:
        container, colon, path = pattern.partition(":")
        if colon:
            files = _run(
                "docker", "exec", container, "sh", "-c",
                f'for f in {path}; do [ ! -e "$f" ] || echo "$f"; done'
            ).splitlines()
        else:
            files = sorted(glob.glob(os.path.join(_HOME, pattern)))
        yield from ((container + colon + name if colon else name, after)
                    for name in files if ".bak" not in name)


def _read(place):
    """Returns the text of place, a path or container:path."""
    if not place.startswith("/"):
        container, _, path = place.partition(":")
        return _run("docker", "exec", container, "cat", path)
    with open(place, encoding="utf-8") as file:
        return file.read()


def _write(place, text):
    """Overwrites place in its own inode, so mounts and modes stay."""
    if not place.startswith("/"):
        container, _, path = place.partition(":")
        _run("docker", "exec", "-i", container, "sh", "-c",
             'cat > "$1"', "sh", path, text=text)
        return
    with open(place, "w", encoding="utf-8") as file:
        file.write(text)


def _mongo(script):
    """Returns what script prints in LibreChat's database."""
    return _run("docker", "exec", "librechat-mongodb", "mongosh", "--quiet",
                "LibreChat", "--eval",
                'const all = ["agents", "conversations", "presets"];' + script)


def _key(name):
    """Returns name's value in stack/.env; raises SystemExit without one."""
    for line in _read(os.path.join(_REPO, "stack/.env")).splitlines():
        if line.startswith(name + "="):
            return line.partition("=")[2].strip("\"' ")
    raise SystemExit(f"stack/.env has no {name}")


def _ask(url, key, body=None):
    """Returns the JSON reply of url; raises on failure.

    The errors are OSError, ValueError and http.client.HTTPException.
    """
    request = urllib.request.Request(
        url, data=body and json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=45) as reply:
        return json.load(reply)


def _offered(proxy_key):
    """Returns the Gemini names cli-proxy-api and Copilot list."""
    names = [model["id"] for model in _ask(
        _PROXY + "/models", proxy_key)["data"]]
    names += ["copilot/" + model["id"] for model in _ask(
        _COPILOT + "/models", _key("COPILOT_GITHUB_TOKEN"))["data"]]
    return {name for name in names if is_model(name)}


def answering(name, proxy_key):
    """Returns cli-proxy-api's Reply to a small request for name."""
    try:
        reply = _ask(_PROXY + "/chat/completions", proxy_key,
                     {"model": name, "messages": [
                         {"role": "user", "content": "Say OK"}]})
    except (OSError, ValueError, http.client.HTTPException) as error:
        return Reply(None, f"{type(error).__name__}: {error}")
    model = reply.get("model") if isinstance(reply, dict) else None
    if not isinstance(model, str) or not model:
        return Reply(None, "the reply names no model")
    return Reply(model, None)


def check():
    """Prints the state of each name in use.

    Returns 0 when every name is fine and 1 when one is not. Raises what
    _run and _ask raise when a container or a provider's list is out of
    reach, and SystemExit without a key.
    """
    proxy_key = _key("CLI_PROXY_API_KEY")
    used = collections.defaultdict(list)
    for place, _ in _places():
        for use in find_uses(_read(place)):
            if not use.comment:
                used[use.name].append(f"{place}:{use.line}")
    for name in _mongo("print([...new Set(all.flatMap("
                       "c => db[c].distinct('model')))].join('\\n'))").split():
        if is_model(name):
            used[name].append(_MONGO)
    offered = _offered(proxy_key)
    # An image model would draw, and Copilot answers with the name asked.
    probed = [name for name in used if name in offered
              and not name.startswith(("copilot/", "gemini-nano"))]
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        answered = dict(zip(probed, pool.map(
            answering, probed, [proxy_key] * len(probed))))
    aliases = litellm_aliases(_read(os.path.join(_HOME, _LITELLM)))
    status = 0
    for name in sorted(used):
        fine, verdict = judge(name, offered, answered, aliases)
        status = status if fine else 1
        print(f"{'  ' if fine else '! '}{name}: {verdict}")
        if not fine:
            print(*(f"      {where}" for where in used[name]), sep="\n")
    known = {_family(name) for name in used}
    print("\nOffered, in use nowhere:", ", ".join(sorted(
        {_family(name) for name in offered} - known)) or "none")
    return status


def rename(old, new, apply):
    """Shows, or with apply makes, the change of old to new everywhere.

    Returns None, for exit status 0. Raises SystemExit when the names do
    not allow it or a key is missing, and what _run and _ask raise.
    """
    if not is_model(old) or old == new:
        raise SystemExit(f"{old} is no Gemini name to change to {new}")
    if new not in _offered(_key("CLI_PROXY_API_KEY")):
        raise SystemExit(f"{new} is not offered")
    if old.startswith("copilot/") != new.startswith("copilot/"):
        raise SystemExit("cli-proxy-api and copilot/ names need other routes")
    backup = os.path.join(_BACKUPS, time.strftime("%Y%m%d-%H%M%S"))
    todo = []
    for place, after in _places():
        text = _read(place)
        uses = find_uses(text)
        for use in uses:
            if use.name == old:
                print(f"{'comment, left' if use.comment else 'rename'}: "
                      f"{place}:{use.line}")
        changed = replace_name(text, uses, old, new)
        if changed == text:
            continue
        if any(use.name == new and not use.comment for use in uses):
            print(f"  {place} already has {new}: remove any duplicate entry")
        if after and after not in todo:
            todo.append(after)
        if apply:
            os.makedirs(backup, mode=0o700, exist_ok=True)
            _write(os.path.join(backup, place.replace("/", "%")), text)
            _write(place, changed)
    names = f"{{model: {json.dumps(old)}}}"
    action = (f"updateMany({names}, {{$set: {{model: {json.dumps(new)}}}}})"
              ".modifiedCount" if apply else f"countDocuments({names})")
    print(f"{_MONGO}:", _mongo(
        f"let n = 0; for (const c of all) n += db[c].{action}; print(n)"
    ).strip())
    if not apply:
        print("Nothing changed; add --apply to do it")
    elif os.path.exists(backup):
        print("The old files are in", backup)
    if todo:
        print("Afterwards:", *todo, sep="\n  ")


def main():
    """Runs the command line; returns the exit status."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command")
    renaming = commands.add_parser("rename")
    renaming.add_argument("old")
    renaming.add_argument("new")
    renaming.add_argument("--apply", action="store_true")
    arguments = parser.parse_args()
    if arguments.command == "rename":
        return rename(arguments.old, arguments.new, arguments.apply)
    return check()


if __name__ == "__main__":
    sys.exit(main())
