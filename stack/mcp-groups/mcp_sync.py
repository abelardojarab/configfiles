#!/usr/bin/env python3
"""Check every MCP client's config against the groups in manifest.yaml.

`check` reads each client file the manifest lists and prints, per client,
the servers its groups call for that it lacks, the servers it has that its
groups do not include, and each HTTP server whose URL differs from the
manifest's URL for the client's network. It compares nothing else: a
server's command, args, env, headers and timeout are what a new entry
gets, not a rule every existing entry must follow. It prints server
names and URLs, never headers or environment values, which hold tokens.

Run from anywhere: `python3 stack/mcp-groups/mcp_sync.py check`. Exits 1
when any client drifts or a file is missing, 0 when all match.

`mcp_sync.py sync` adds the servers a client lacks, built from the
manifest and the client's secrets style. It prints what it would add;
`sync --apply` writes, keeping a timestamped backup of each file it
changes. It never changes an entry a file already has, prints no secret,
and exits 1 when a file is missing or a server is left to add by hand.
"""
import json
import os
import re
import shutil
import sys
import tempfile
import time

import yaml

_HERE = os.path.dirname(os.path.abspath(__file__))
_MANIFEST = os.path.join(_HERE, "manifest.yaml")
_USAGE = "usage: mcp_sync.py check | sync [--apply]"
_ENV_FILE = os.path.join(_HERE, os.pardir, ".env")
# Host scripts that read a secret from stack/.env when a server starts:
# bearer VAR (an Authorization header), with-env VAR... -- command (a stdio
# server's environment), and <server> for a server with its own headers.
_HELPERS = os.path.expanduser("~/.claude/mcp-helpers")
_SECRET = re.compile(r"\$\{(\w+)\}")
# The secrets styles `sync` can write in each format (see manifest.yaml).
_WRITERS = {
    "claude": ("inline", "helper"),
    "vscode": ("inline",),
    "copilot": ("inline",),
    "codex": ("inline", "helper"),
    "opencode": ("env",),
}
# Codex keeps one [mcp_servers.<name>] table per server, the name bare or
# quoted; deeper tables such as [mcp_servers.<name>.env] are not servers.
_TOML_HEADER = re.compile(r"^\[\[?[^\[\]]+\]\]?\s*(?:#.*)?$")
_CODEX_TABLE = re.compile(r"""^\[\s*mcp_servers\s*\.\s*
    (?:"([^"]+)"|'([^']+)'|([A-Za-z0-9_-]+))\s*\]\s*(?:\#.*)?$""", re.X)
_CODEX_URL = re.compile(r"""^url\s*=\s*(?:"([^"]*)"|'([^']*)')""")
# The key that holds the server map in each JSON or YAML format.
_SERVER_KEYS = {"claude": "mcpServers", "vscode": "servers",
                "copilot": "mcpServers", "opencode": "mcp",
                "hermes": "mcp_servers"}
_FORMATS = frozenset(_SERVER_KEYS) | {"codex"}
_BRACKETS = {"[": 1, "]": -1}
_UNSET = object()  # a client field the manifest leaves out


def _check_value(where, value):
    """Raises ValueError unless value is a non-empty string or a map of them.

    The map is {host, stack}: the value's form on each network.
    """
    values = [value]
    if isinstance(value, dict):
        if set(value) != {"host", "stack"}:
            raise ValueError("%s needs a host and a stack form" % where)
        values = list(value.values())
    if not all(isinstance(item, str) and item for item in values):
        raise ValueError("%s needs a non-empty string" % where)


def validate(manifest):
    """Raises ValueError for a manifest the other functions cannot use."""
    if not isinstance(manifest, dict):
        raise ValueError("the manifest needs to be a map")
    for key in ("groups", "servers", "clients"):
        if not isinstance(manifest.get(key), dict):
            raise ValueError("the manifest needs a %s map" % key)
        for name, value in manifest[key].items():
            if not isinstance(value, list if key == "groups" else dict):
                raise ValueError("%s %s needs to be a %s" % (
                    key, name, "list" if key == "groups" else "map"))
    names = [name for key in ("groups", "servers", "clients")
             for name in manifest[key]]
    names += [server for servers in manifest["groups"].values()
              for server in servers]
    if not all(isinstance(name, str) and name for name in names):
        raise ValueError("every group, server and client name needs to be"
                         " a non-empty string")
    seen = {}
    for group, servers in manifest["groups"].items():
        for server in servers:
            if server in seen:
                raise ValueError("%s is in both %s and %s"
                                 % (server, seen[server], group))
            seen[server] = group
    unlisted = set(seen) ^ set(manifest["servers"])
    if unlisted:
        raise ValueError("in groups or servers only: %s"
                         % ", ".join(sorted(unlisted)))
    for server, spec in manifest["servers"].items():
        kinds = [key for key in ("url", "command") if key in spec]
        if len(kinds) != 1:
            raise ValueError("server %s needs a url or a command, not both"
                             % server)
        if isinstance(spec.get("command"), dict):
            raise ValueError("server %s command needs one form for both"
                             " networks" % server)
        _check_value("server %s %s" % (server, kinds[0]), spec[kinds[0]])
        args = spec.get("args", [])
        if not (isinstance(args, list)
                and all(isinstance(arg, str) and arg for arg in args)):
            raise ValueError("server %s args needs a list of non-empty"
                             " strings" % server)
        if not isinstance(spec.get("offer_all_tools", False), bool):
            raise ValueError("server %s offer_all_tools needs true or false"
                             % server)
        timeout = spec.get("timeout", 1)
        if (isinstance(timeout, bool) or not isinstance(timeout, int)
                or timeout <= 0):
            raise ValueError("server %s timeout needs a positive whole"
                             " number of seconds" % server)
        for field in ("env", "headers"):
            mapping = spec.get(field, {})
            if not isinstance(mapping, dict):
                raise ValueError("server %s %s needs to be a map"
                                 % (server, field))
            for key, value in mapping.items():
                _check_value("server %s %s %s" % (server, field, key), value)
    known = set(manifest["groups"])
    for name, client in manifest["clients"].items():
        path = client.get("path")
        if not isinstance(path, str) or not path:
            raise ValueError("client %s needs a path" % name)
        groups = client.get("groups")
        if groups != "all" and not (
                isinstance(groups, list)
                and all(isinstance(group, str) for group in groups)
                and set(groups) <= known):
            raise ValueError("client %s needs groups: all or a list of"
                             " known groups" % name)
        if client.get("network") not in ("host", "stack"):
            raise ValueError("client %s has an unknown network" % name)
        if client.get("format") not in _FORMATS:
            raise ValueError("client %s has an unknown format" % name)
        styles = _WRITERS.get(client["format"])
        if styles is None and client.get("secrets") is not None:
            raise ValueError("client %s: format %s has no writer; omit"
                             " secrets" % (name, client["format"]))
        if styles is not None and client.get("secrets") not in styles:
            raise ValueError("client %s needs secrets: one of %s"
                             % (name, ", ".join(styles)))
        if client.get("secrets") == "helper" and client["network"] != "host":
            raise ValueError("client %s: helpers run on the host only" % name)
        cache = client.get("npm_cache", _UNSET)
        if cache is not _UNSET and (client["network"] != "host"
                                    or client["format"] not in _WRITERS):
            raise ValueError("client %s: npm_cache is for a host client"
                             " sync writes" % name)
        kind = (client["format"], client.get("secrets"))
        env_file = client.get("env_file", _UNSET)
        if env_file is not _UNSET and kind != ("codex", "helper"):
            raise ValueError("client %s: env_file is for a Codex helper"
                             " client" % name)
        if env_file is not _UNSET and (
                not isinstance(env_file, str)
                or not os.path.isabs(os.path.expanduser(env_file))):
            raise ValueError("client %s: env_file needs an absolute path"
                             % name)
        if cache is not _UNSET and (not isinstance(cache, str)
                                    or not os.path.isabs(cache)):
            raise ValueError("client %s: npm_cache needs an absolute path"
                             % name)


def resolve(value, network):
    """Returns value's form on network, for a {host, stack} map or a value."""
    if isinstance(value, dict):
        return value[network]
    return value


def _group_of(manifest, server):
    """Returns the group the server is in."""
    return next(group for group, servers in manifest["groups"].items()
                if server in servers)


def _expected_servers(manifest, client):
    """Returns the set of servers the client's groups contain."""
    group_map, groups = manifest["groups"], client["groups"]
    if groups == "all":
        groups = list(group_map)
    return {server for group in groups for server in group_map[group]}


def _bracket_change(line):
    """Returns a TOML line's [ count minus its ] count, outside strings."""
    change, quote, escaped = 0, None, False
    for char in line:
        if escaped:
            escaped = False
        elif quote:
            escaped = quote == '"' and char == "\\"
            quote = None if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char == "#":
            break
        else:
            change += _BRACKETS.get(char, 0)
    return change


def _parse_codex(text):
    """Returns {server: url or None} from a Codex config.toml text.

    Reads [mcp_servers.<name>] tables and their url keys, as Codex writes
    them. A server set with dotted keys (mcp_servers.x.url = ...) or an
    inline table is not read; no config here uses either. It does not
    check TOML syntax: Python 3.7 here has no TOML parser.
    """
    servers, current, depth = {}, None, 0
    for line in text.splitlines():
        line = line.strip()
        inside, depth = depth > 0, depth + _bracket_change(line)
        if inside:
            continue  # a line of a multi-line array, not a header
        if _TOML_HEADER.match(line):
            match = _CODEX_TABLE.match(line)
            current = next(filter(None, match.groups())) if match else None
            if current:
                servers[current] = None
            continue
        match = _CODEX_URL.match(line)
        if current and match:
            servers[current] = next(group for group in match.groups()
                                    if group is not None)
    return servers


def parse_servers(client_format, text):
    """Returns {server: url or None} from a client file's text.

    Raises ValueError (json.JSONDecodeError included) or yaml.YAMLError for
    a JSON or YAML file that does not parse or holds no map of server
    entries; a Codex file's syntax is not checked.
    """
    if client_format == "codex":
        return _parse_codex(text)
    if client_format == "hermes":
        data = yaml.safe_load(text)
    else:
        data = json.loads(text)
    data = {} if data is None else data
    key = _SERVER_KEYS[client_format]
    # A root that is not a map gives a list, which is refused below.
    entries = data.get(key) if isinstance(data, dict) else []
    entries = {} if entries is None else entries
    if not isinstance(entries, dict) or not all(
            isinstance(name, str) and (entry is None or isinstance(entry, dict))
            for name, entry in entries.items()):
        raise ValueError("no map of server entries under %s" % key)
    return {name: (entry or {}).get("url") for name, entry in entries.items()}


def drift(manifest, client, servers):
    """Returns one line per way the client's servers differ from the manifest.

    servers maps each server in the client file to its URL, or None for a
    stdio server. An empty list means the client matches.
    """
    expected, actual = _expected_servers(manifest, client), set(servers)
    lines = ["missing %s" % name for name in sorted(expected - actual)]
    lines += ["not in its groups: %s" % name
              for name in sorted(actual - expected)]
    specs, network = manifest["servers"], client["network"]
    for name in sorted(expected & actual):
        want = resolve(specs[name].get("url"), network)
        if servers[name] != want:
            lines.append("%s: url %s, manifest says %s"
                         % (name, servers[name], want))
    return lines


def check(manifest):
    """Prints every client's drift; returns 1 if any client drifts, else 0.

    A file that is missing or cannot be read counts as drift; the other
    clients are still checked.
    """
    status = 0
    for name, client in manifest["clients"].items():
        path = os.path.expanduser(client["path"])
        try:
            with open(path) as config:
                lines = drift(manifest, client,
                              parse_servers(client["format"], config.read()))
        except FileNotFoundError:
            lines = ["no file %s" % path]
        except (OSError, ValueError, yaml.YAMLError) as error:
            # The type only: a parser's message can quote a line, a token.
            lines = ["cannot read %s (%s)" % (path, type(error).__name__)]
        print("%s: %s" % (name, "ok" if not lines else "drifts"))
        for line in lines:
            print("  " + line)
        status = status or int(bool(lines))
    return status


def _secret(name, secrets):
    """Returns VAR's stack/.env value; raises ValueError if unset or empty."""
    value = secrets.get(name)
    if not value:
        raise ValueError("%s is not set in stack/.env" % name)
    return value


def _render(text, style, secrets):
    """Returns text with each ${VAR} as VAR's value, or {env:VAR} for env.

    Raises ValueError for a VAR unset or empty in stack/.env.
    The env style reads no VAR and never raises.
    """
    if style == "env":
        return _SECRET.sub(r"{env:\1}", text)
    return _SECRET.sub(lambda match: _secret(match.group(1), secrets), text)


def _split(mapping, network):
    """Returns the (plain, secret) halves of a headers or env map, resolved."""
    plain, secret = {}, {}
    for key, value in (mapping or {}).items():
        value = resolve(value, network)
        (secret if _SECRET.search(value) else plain)[key] = value
    return plain, secret


def _secret_names(secret):
    """Returns the sorted VAR names the ${VAR}s in a secret map refer to."""
    return sorted({name for value in secret.values()
                   for name in _SECRET.findall(value)})


def _helper_header(server, secret):
    """Returns (command, sends_all): the headersHelper for secret headers.

    A server with its own script in _HELPERS gets that script, which sends
    all its headers (sends_all True); one secret `Authorization: Bearer
    ${VAR}` gets `bearer VAR`, which sends that header only. Raises
    ValueError for any other secret headers, which need a new script.
    """
    own = os.path.join(_HELPERS, server)
    if os.path.exists(own):
        return own, True
    bearer = re.fullmatch(r"Bearer \$\{(\w+)\}",
                          secret.get("Authorization", ""))
    if len(secret) == 1 and bearer:
        return "%s/bearer %s" % (_HELPERS, bearer.group(1)), False
    raise ValueError("%s: no helper sends %s; add %s"
                     % (server, ", ".join(sorted(secret)), own))


def build_entry(server, spec, client, secrets):
    """Returns the entry a client gets for a server, in a neutral form.

    An HTTP entry has url and headers, plus secret_headers (each value
    still holding its ${VAR}) when the client's helpers send them; a stdio
    entry has command, args and env. Both have timeout, None when the
    manifest sets none. Raises ValueError when a secret written into the
    file is unset or empty, or a stdio server's secret cannot pass through
    with-env.

    For the env style both also have env_vars, the VARs their {env:VAR}s
    name.
    """
    style, network = client["secrets"], client["network"]
    entry = {"timeout": spec.get("timeout")}
    if "url" in spec:
        plain, secret = _split(spec.get("headers"), network)
        if style == "env":
            entry["env_vars"] = _secret_names(secret)
        entry.update(url=resolve(spec["url"], network), headers=plain)
        if style == "helper" and secret:
            entry["secret_headers"] = secret
        else:
            entry["headers"].update(
                (key, _render(value, style, secrets))
                for key, value in secret.items())
        return entry
    plain, secret = _split(spec.get("env"), network)
    if style == "env":
        entry["env_vars"] = _secret_names(secret)
    command, args = spec["command"], list(spec.get("args") or [])
    env = {}
    cache = client.get("npm_cache")
    if command == "npx" and cache:
        env["NPM_CONFIG_CACHE"] = cache
    env.update(plain)
    if style == "helper" and secret:
        # with-env exports each VAR under its own name.
        for key, value in secret.items():
            if value != "${%s}" % key:
                raise ValueError("%s: with-env cannot set %s to %s"
                                 % (server, key, value))
        args = sorted(secret) + ["--", command] + args
        command = os.path.join(_HELPERS, "with-env")
    else:
        env.update((key, _render(value, style, secrets))
                   for key, value in secret.items())
    entry.update(command=command, args=args, env=env)
    return entry


def _json_entry(server, entry):
    """Returns a Claude or VS Code mcp.json entry for a neutral entry.

    Raises ValueError for secret headers no helper in _HELPERS sends.
    """
    if "url" in entry:
        out = {"type": "http", "url": entry["url"]}
        headers = dict(entry["headers"])
        secret_headers = entry.get("secret_headers")
        if secret_headers:
            out["headersHelper"], sends_all = _helper_header(
                server, secret_headers)
            if sends_all:
                headers = {}
        if headers:
            out["headers"] = headers
        return out
    out = {"type": "stdio", "command": entry["command"], "args": entry["args"]}
    if entry["env"]:
        out["env"] = entry["env"]
    return out


def _copilot_entry(server, entry):
    """Returns a Copilot mcp-config.json entry for a neutral entry.

    It is a Claude entry that also turns every tool of the server on.
    """
    return dict(_json_entry(server, entry), tools=["*"])


def _opencode_entry(_server, entry):
    """Returns an opencode.json mcp entry for a neutral entry."""
    url = entry.get("url")
    if url is not None:
        out = {"type": "remote", "url": url, "enabled": True}
        headers = entry["headers"]
        if headers:
            out.update(oauth=False, headers=headers)
        return out
    out = {"type": "local", "command": [entry["command"]] + entry["args"],
           "enabled": True}
    env = entry["env"]
    if env:
        out["environment"] = env
    return out


def _gate_opencode(data, server, group):
    """Turns the server's tools off globally and in every agent but group's.

    opencode loads every MCP tool into every agent unless a tools map turns
    it off, so a new server stays off except in the subagent named after
    its group (repos-ci, ops, mail), if there is one. Only an agent with a
    tools map is changed: one without inherits the global off, even
    group's. A web-info or local server has no such subagent, so it stays
    off everywhere until it is turned on where its group is loaded.
    Returns whether an agent got the server.
    """
    key, placed = server + "_*", False
    data.setdefault("tools", {})[key] = False
    for name, agent in data.get("agent", {}).items():
        tools = agent.get("tools")
        if tools is not None:
            tools[key] = name == group
            placed = placed or name == group
    return placed


def _toml(value):
    """Returns a string, list or string map written in TOML."""
    if isinstance(value, dict):
        return "{ %s }" % ", ".join("%s = %s" % (_toml(key), _toml(item))
                                   for key, item in value.items())
    # What json.dumps writes for a string or list of strings is TOML too,
    # except surrogate pairs past U+FFFF (ensure_ascii=True) and a raw DEL
    # (ensure_ascii=False).
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _codex_table(server, entry):
    """Returns the [mcp_servers.<server>] table for a neutral entry.

    Codex reads a helper-style secret from its own environment: a Bearer
    token through bearer_token_env_var, another header whose whole value
    is ${VAR} through env_http_headers. Raises ValueError for any other
    secret header.
    """
    bare = re.fullmatch(r"[A-Za-z0-9_-]+", server)
    key = server if bare else _toml(server)
    lines = ["[mcp_servers.%s]" % key]
    if "url" in entry:
        lines.append("url = %s" % _toml(entry["url"]))
        env_headers = {}
        for header, value in (entry.get("secret_headers") or {}).items():
            bearer = re.fullmatch(r"Bearer \$\{(\w+)\}", value)
            whole = _SECRET.fullmatch(value)
            if header == "Authorization" and bearer:
                lines.append("bearer_token_env_var = %s"
                             % _toml(bearer.group(1)))
            elif whole:
                env_headers[header] = whole.group(1)
            else:
                raise ValueError("%s: Codex cannot read %s from its "
                                 "environment" % (server, header))
        if entry["headers"]:
            lines.append("http_headers = %s" % _toml(entry["headers"]))
        if env_headers:
            lines.append("env_http_headers = %s" % _toml(env_headers))
    else:
        lines.append("command = %s" % _toml(entry["command"]))
        lines.append("args = %s" % _toml(entry["args"]))
        if entry["env"]:
            lines.append("env = %s" % _toml(entry["env"]))
    lines.append("startup_timeout_sec = 60")
    if entry["timeout"]:
        lines.append("tool_timeout_sec = %d" % entry["timeout"])
    return "\n".join(lines) + "\n"


# How each JSON format writes a neutral entry.
_JSON_SHAPES = {
    "claude": _json_entry,
    "vscode": _json_entry,
    "copilot": _copilot_entry,
    "opencode": _opencode_entry,
}


def _shaper(client_format):
    """Returns the function that puts an entry in the client's format.

    It takes (server, entry) and returns a JSON value or, for Codex, a
    TOML table. It raises ValueError for secret headers that no helper,
    or for Codex no environment variable, sends.
    """
    if client_format == "codex":
        return _codex_table
    return _JSON_SHAPES[client_format]


def _add_entries(client_format, text, entries, shaped):
    """Returns the client file's text with the shaped entries added.

    shaped maps each server of entries to what _shaper gave for it.
    Raises ValueError for a JSON file that does not parse.

    A JSON file keeps its indent and final newline; a Codex file gets one
    table per entry after its last line.

    An opencode entry also gets placed: whether an agent got the server.
    """
    if client_format == "codex":
        tables = [shaped[server] for server in entries]
        head = [text.rstrip("\n") + "\n"] if text.strip() else []
        return "\n".join(head + tables)
    match = re.match(r'\{\n( +)"', text)
    data = json.loads(text)
    servers = data.setdefault(_SERVER_KEYS[client_format], {})
    for server, entry in entries.items():
        servers[server] = shaped[server]
        if client_format == "opencode":
            entry["placed"] = _gate_opencode(data, server, entry["group"])
    out = json.dumps(data, indent=len(match.group(1)) if match else 2)
    return out + "\n" if text.endswith("\n") else out


def _env_notes(client, entries):
    """Returns a line per helper secret VAR unset or empty in env_file.

    A Codex helper entry names a header's VAR, which Codex reads from
    env_file (~/.codex/.env); a missing env_file lacks every VAR. A stdio
    VAR goes through with-env, which reads stack/.env itself. Returns no
    lines for a client without env_file.
    """
    names = {name for entry in entries.values()
             for value in (entry.get("secret_headers") or {}).values()
             for name in _SECRET.findall(value)}
    if not client.get("env_file"):
        return []
    try:
        have = env_secrets(os.path.expanduser(client["env_file"]))
    except FileNotFoundError:
        have = {}
    return ["  set %s in %s" % (name, client["env_file"])
            for name in sorted(names) if not have.get(name)]


def _opencode_notes(client, entries):
    """Returns the lines that say what opencode needs for its new entries.

    An opencode entry reads {env:VAR} from the environment its wrappers
    export, so each VAR gets an export line; a server no agent got (see
    _gate_opencode) gets a line, as it is off everywhere. Returns no lines
    for other clients.
    """
    if client["format"] != "opencode":
        return []
    names = {name for entry in entries.values()
             for name in entry["env_vars"]}
    return (["  export %s where opencode starts" % name
             for name in sorted(names)]
            + ["  %s is off in every agent (no %s subagent): turn %s_* on"
               " by hand where %s is loaded"
               % (server, entry["group"], server, entry["group"])
               for server, entry in sorted(entries.items())
               if not entry["placed"]])


def _write(path, text):
    """Saves a timestamped copy of path, then replaces it with text.

    The text goes to a temporary file beside path first, removed if the
    write fails, as it may hold secrets. Returns the copy's path.
    """
    backup = "%s.bak-mcp-sync-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(path, backup)
    descriptor, temp_path = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(descriptor, "w") as out:
            out.write(text)
        shutil.copymode(path, temp_path)
        os.replace(temp_path, path)
    except BaseException:
        os.unlink(temp_path)
        raise
    return backup


def sync(manifest, secrets, apply):
    """Adds to each client the servers its groups lack; prints each step.

    Only adds: an entry already in a file is never changed. A format with
    no writer gets an "add by hand" line. A server that cannot be built
    (an unset secret, a secret no helper sends) is reported and left out;
    the rest is still planned and written. Without apply nothing is
    written. Returns 1 if a file is missing or anything is left out,
    else 0.
    """
    status, writes, notes = 0, [], {}
    servers = manifest["servers"]
    for name, client in manifest["clients"].items():
        path = os.path.expanduser(client["path"])
        try:
            with open(path) as config:
                text = config.read()
        except FileNotFoundError:
            print("%s: no file %s" % (name, path))
            status = 1
            continue
        client_format = client["format"]
        missing = sorted(_expected_servers(manifest, client)
                         - set(parse_servers(client_format, text)))
        if not missing:
            continue
        if client_format not in _WRITERS:
            print("%s: add by hand: %s" % (name, ", ".join(missing)))
            status = 1
            continue
        shape = _shaper(client_format)
        entries, shaped = {}, {}
        for server in missing:
            try:
                entry = build_entry(server, servers[server], client, secrets)
                shaped[server] = shape(server, entry)
            except ValueError as error:
                print("%s: cannot build %s: %s" % (name, server, error))
                status = 1
                continue
            entry["group"] = _group_of(manifest, server)
            entries[server] = entry
        if not entries:
            continue
        missing = sorted(entries)
        writes.append((name, path, missing,
                       _add_entries(client_format, text, entries, shaped)))
        notes[name] = _env_notes(client, entries)
        notes[name] += _opencode_notes(client, entries)
    for name, path, missing, text in writes:
        if not apply:
            print("%s: would add %s" % (name, ", ".join(missing)))
        else:
            backup = _write(path, text)
            print("%s: added %s (backup %s)"
                  % (name, ", ".join(missing), backup))
        for note in notes[name]:
            print(note)
    return status


def env_secrets(path=_ENV_FILE):
    """Returns {VAR: value} for each VAR=value line of path (stack/.env)."""
    secrets = {}
    with open(path) as env:
        for line in env:
            name, sep, value = line.strip().partition("=")
            if sep and not name.startswith("#"):
                secrets[name] = value
    return secrets


def load_manifest():
    """Returns manifest.yaml, validated; raises ValueError if invalid."""
    with open(_MANIFEST) as source:
        manifest = yaml.safe_load(source)
    validate(manifest)
    return manifest


def main(argv):
    args = argv[1:]
    if args not in (["check"], ["sync"], ["sync", "--apply"]):
        print(_USAGE, file=sys.stderr)
        return 2
    manifest = load_manifest()
    if args != ["check"]:
        return sync(manifest, env_secrets(), apply="--apply" in args)
    return check(manifest)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
