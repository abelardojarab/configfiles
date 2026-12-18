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
"""
import json
import os
import re
import sys

import yaml

_HERE = os.path.dirname(os.path.abspath(__file__))
_MANIFEST = os.path.join(_HERE, "manifest.yaml")
_USAGE = "usage: mcp_sync.py check"
# Codex keeps one [mcp_servers.<name>] table per server, the name bare or
# quoted; deeper tables such as [mcp_servers.<name>.env] are not servers.
_TOML_HEADER = re.compile(r"^\[\[?[^\[\]]+\]\]?\s*(?:#.*)?$")
_CODEX_TABLE = re.compile(r"""^\[\s*mcp_servers\s*\.\s*
    (?:"([^"]+)"|'([^']+)'|([A-Za-z0-9_-]+))\s*\]\s*(?:\#.*)?$""", re.X)
_CODEX_URL = re.compile(r"""^url\s*=\s*(?:"([^"]*)"|'([^']*)')""")
# The key that holds the server map in each JSON or YAML format.
_SERVER_KEYS = {"claude": "mcpServers", "vscode": "servers",
                "opencode": "mcp", "hermes": "mcp_servers"}
_FORMATS = frozenset(_SERVER_KEYS) | {"codex"}
_BRACKETS = {"[": 1, "]": -1}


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
        _check_value("server %s %s" % (server, kinds[0]), spec[kinds[0]])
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


def resolve(value, network):
    """Returns value's form on network, for a {host, stack} map or a value."""
    if isinstance(value, dict):
        return value[network]
    return value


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


def main(argv):
    args = argv[1:]
    if args not in (["check"],):
        print(_USAGE, file=sys.stderr)
        return 2
    with open(_MANIFEST) as source:
        manifest = yaml.safe_load(source)
    validate(manifest)
    return check(manifest)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
