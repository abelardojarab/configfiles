"""Tests for mcp_sync: the manifest, client parsing, drift and sync."""

# The tests read the module's private names directly.
# pylint: disable=protected-access

import copy
import io
import json
import os
import tempfile
import unittest
from unittest import mock

import yaml

import mcp_sync

# The shape manifest.yaml loads into, cut down to two groups.
MANIFEST = {
    "groups": {"web": ["fetch"], "ops": ["grafana"]},
    "servers": {
        "fetch": {"command": "uvx", "args": ["mcp-server-fetch"]},
        "grafana": {"url": {"host": "http://h/mcp", "stack": "http://s/mcp"}},
    },
    "clients": {
        "everything": {
            "path": "a", "format": "claude", "network": "stack",
            "groups": "all",
            "secrets": "inline",
        },
        "wrapper": {
            "path": "b", "format": "claude", "network": "host",
            "groups": ["web"],
            "secrets": "helper",
        },
    },
}


def manifest_with(**changes):
    manifest = copy.deepcopy(MANIFEST)
    manifest.update(changes)
    return manifest


def add_entries(client_format, text, entries):
    """Calls _add_entries with each entry shaped as sync() shapes it."""
    shape = mcp_sync._shaper(client_format)
    return mcp_sync._add_entries(
        client_format, text, entries,
        {server: shape(server, entry) for server, entry in entries.items()})


class ValidateTest(unittest.TestCase):

    def test_accepts_the_fixture(self):
        mcp_sync.validate(MANIFEST)

    def test_rejects_a_server_in_two_groups(self):
        groups = {"web": ["fetch"], "ops": ["grafana", "fetch"]}
        with self.assertRaisesRegex(ValueError, "fetch is in both"):
            mcp_sync.validate(manifest_with(groups=groups))

    def test_rejects_servers_and_groups_that_differ(self):
        servers = dict(MANIFEST["servers"], mail={"url": "http://m/mcp"})
        del servers["fetch"]
        with self.assertRaisesRegex(ValueError, "only: fetch, mail"):
            mcp_sync.validate(manifest_with(servers=servers))

    def test_rejects_a_server_with_both_or_neither_url_and_command(self):
        for spec in ({}, {"url": "http://f/mcp", "command": "uvx"}):
            servers = dict(MANIFEST["servers"], fetch=spec)
            with self.subTest(spec=spec):
                with self.assertRaisesRegex(ValueError, "url or a command"):
                    mcp_sync.validate(manifest_with(servers=servers))

    def test_rejects_a_url_map_without_a_stack_url(self):
        servers = dict(MANIFEST["servers"],
                       grafana={"url": {"host": "http://h/mcp"}})
        with self.assertRaisesRegex(ValueError, "host and a stack form"):
            mcp_sync.validate(manifest_with(servers=servers))

    def test_resolve_picks_the_network_form_or_keeps_a_plain_value(self):
        both = {"host": "h", "stack": "s"}
        self.assertEqual(mcp_sync.resolve(both, "stack"), "s")
        self.assertEqual(mcp_sync.resolve("v", "stack"), "v")

    def test_rejects_bad_server_values(self):
        # Each bad value alone makes the manifest invalid.
        for server, spec, message in (
                ("grafana", {"url": None}, "needs a non-empty string"),
                ("fetch", {"command": ""}, "needs a non-empty string"),
                ("fetch", {"command": "uvx", "env": {"K": {"host": "h"}}},
                 "env K needs a host and a stack form"),
                ("grafana", {"url": "u", "headers": {"A": 1}},
                 "headers A needs a non-empty string"),
                ("fetch", {"command": {"host": "a", "stack": "b"}},
                 "command needs one form for both networks"),
                ("fetch", {"command": {"host": "a"}},
                 "command needs one form for both networks"),
                ("fetch", {"command": "npx", "args": "-y tool"},
                 "args needs a list of non-empty strings"),
                ("fetch", {"command": "npx", "args": [{"host": "a",
                                                       "stack": "b"}]},
                 "args needs a list of non-empty strings"),
                ("fetch", {"command": "npx", "args": [""]},
                 "args needs a list of non-empty strings"),
                ("fetch", {"command": "npx", "timeout": "60"},
                 "timeout needs a positive whole number"),
                ("fetch", {"command": "npx", "timeout": 0},
                 "timeout needs a positive whole number"),
                ("fetch", {"command": "npx", "timeout": True},
                 "timeout needs a positive whole number"),
                ("fetch", {"command": "npx", "offer_all_tools": "yes"},
                 "offer_all_tools needs true or false"),
                ("fetch", {"command": "npx", "offer_all_tools": 1},
                 "offer_all_tools needs true or false"),
                ("fetch", {"command": "npx", "timeout": None},
                 "timeout needs a positive whole number")):
            servers = dict(MANIFEST["servers"], **{server: spec})
            with self.subTest(spec=spec):
                with self.assertRaisesRegex(ValueError, message):
                    mcp_sync.validate(manifest_with(servers=servers))

    # offer_all_tools is read by ask-gemini only, so no client entry
    # carries it.
    def test_accepts_offer_all_tools_and_leaves_it_out_of_entries(self):
        spec = {"command": "npx", "offer_all_tools": True}
        mcp_sync.validate(manifest_with(servers=dict(MANIFEST["servers"],
                                                     fetch=spec)))
        entry = mcp_sync.build_entry("fetch", spec, INLINE, {})
        self.assertNotIn("offer_all_tools", entry)

    def test_rejects_a_manifest_without_its_maps(self):
        with self.assertRaisesRegex(ValueError, "needs a clients map"):
            mcp_sync.validate(manifest_with(clients=None))
        with self.assertRaisesRegex(ValueError, "needs to be a map"):
            mcp_sync.validate(None)

    def test_rejects_entries_of_the_wrong_shape(self):
        for key, name, value, message in (
                ("groups", "ops", None, "groups ops needs to be a list"),
                ("groups", "ops", {"grafana": 1}, "needs to be a list"),
                ("servers", "fetch", None, "servers fetch needs to be a map"),
                ("clients", "wrapper", None, "needs to be a map")):
            manifest = manifest_with()
            manifest[key][name] = value
            with self.subTest(key=key, value=value):
                with self.assertRaisesRegex(ValueError, message):
                    mcp_sync.validate(manifest)

    def test_rejects_an_empty_name(self):
        manifest = manifest_with()
        manifest["clients"][""] = manifest["clients"].pop("wrapper")
        with self.assertRaisesRegex(ValueError, "non-empty string"):
            mcp_sync.validate(manifest)

    def test_rejects_names_that_are_not_strings(self):
        manifest = manifest_with()
        manifest["groups"]["ops"] = ["grafana", True]
        manifest["servers"][True] = {"command": "uvx"}
        with self.assertRaisesRegex(ValueError, "non-empty string"):
            mcp_sync.validate(manifest)
        manifest = manifest_with()
        manifest["clients"]["wrapper"]["groups"] = [{"ops": None}]
        with self.assertRaisesRegex(ValueError, "known groups"):
            mcp_sync.validate(manifest)

    def test_env_and_headers_are_maps_or_absent(self):
        for value in (None, ["K=v"]):
            servers = dict(MANIFEST["servers"],
                           fetch={"command": "uvx", "env": value})
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "env needs to be"):
                    mcp_sync.validate(manifest_with(servers=servers))

    def test_rejects_bad_client_fields(self):
        # Each bad value alone makes the client invalid.
        for field, value, message in (("groups", ["nope"], "known groups"),
                                      ("groups", "", "known groups"),
                                      ("path", None, "needs a path"),
                                      ("path", "", "needs a path"),
                                      ("path", 1, "needs a path"),
                                      ("network", "lan", "unknown network"),
                                      ("format", "xml", "unknown format")):
            manifest = manifest_with()
            manifest["clients"]["wrapper"][field] = value
            with self.subTest(field=field, value=value):
                with self.assertRaisesRegex(ValueError, message):
                    mcp_sync.validate(manifest)


    def test_rejects_a_secrets_style_the_format_cannot_write(self):
        # vscode has no helper; hermes has no writer, so no style at all.
        for client_format, style, message in (
                ("vscode", "helper", "needs secrets: one of inline"),
                ("hermes", "inline", "format hermes has no writer")):
            manifest = manifest_with()
            manifest["clients"]["wrapper"].update(format=client_format,
                                                  secrets=style)
            with self.subTest(client_format=client_format):
                with self.assertRaisesRegex(ValueError, message):
                    mcp_sync.validate(manifest)

    def test_rejects_npm_cache_off_the_host_or_without_a_writer(self):
        for fields in ({"network": "stack", "secrets": "inline"},
                       {"format": "hermes", "secrets": None}):
            manifest = manifest_with()
            manifest["clients"]["wrapper"].update(fields, npm_cache="/c")
            with self.subTest(fields=fields):
                with self.assertRaisesRegex(ValueError, "npm_cache"):
                    mcp_sync.validate(manifest)

    def test_rejects_an_npm_cache_that_is_not_an_absolute_path(self):
        for cache in ("", None, "~/.cache/mcp-npm"):
            manifest = manifest_with()
            manifest["clients"]["wrapper"].update(
                network="host", secrets="inline", npm_cache=cache)
            with self.subTest(cache=cache):
                with self.assertRaisesRegex(ValueError, "absolute path"):
                    mcp_sync.validate(manifest)

    def test_rejects_an_env_file_that_is_not_an_absolute_path(self):
        for env_file in (None, 123, "", ".env"):
            manifest = manifest_with()
            manifest["clients"]["wrapper"].update(
                format="codex", secrets="helper", network="host",
                env_file=env_file)
            with self.subTest(env_file=env_file):
                with self.assertRaisesRegex(ValueError, "absolute path"):
                    mcp_sync.validate(manifest)

    def test_rejects_env_file_off_a_codex_helper_client(self):
        for fields in ({"format": "claude", "secrets": "helper"},
                       {"format": "codex", "secrets": "inline"},
                       {"format": "hermes", "secrets": None}):
            manifest = manifest_with()
            manifest["clients"]["wrapper"].update(
                fields, network="host", env_file="/e")
            with self.subTest(fields=fields):
                with self.assertRaisesRegex(ValueError, "env_file"):
                    mcp_sync.validate(manifest)

    def test_rejects_helpers_off_the_host(self):
        manifest = manifest_with()
        manifest["clients"]["wrapper"]["network"] = "stack"
        with self.assertRaisesRegex(ValueError, "host only"):
            mcp_sync.validate(manifest)


class ParseTest(unittest.TestCase):

    def test_codex_reads_bare_and_quoted_tables_and_skips_subtables(self):
        text = "\n".join([
            'model = "x"',
            "[mcp_servers.grafana]",
            'url = "http://h/mcp"',
            "[mcp_servers.grafana.env]",
            'url = "not a server url"',
            '[mcp_servers."fetch"]',
            'command = "uvx"',
            "[profiles.fast]",
            'url = "not a server either"',
            "[mcp_servers.'slurm']  # [on the host",
            "args = [",
            '  "a]#[b", ["nested"],',
            '  ["nested"]',
            "]",
            "url = 'http://l/mcp'",
            "[[hooks]]",
            'url = "not a server"',
        ])
        self.assertEqual(mcp_sync.parse_servers("codex", text),
                         {"grafana": "http://h/mcp", "fetch": None,
                          "slurm": "http://l/mcp"})

    def test_each_format_reads_its_own_server_key(self):
        entries = {"grafana": {"url": "http://h/mcp"},
                   "fetch": {"command": "uvx"}}
        for client_format, key in (
                ("claude", "mcpServers"), ("vscode", "servers"),
                ("copilot", "mcpServers"),
                ("opencode", "mcp"), ("hermes", "mcp_servers")):
            with self.subTest(client_format=client_format):
                self.assertEqual(
                    mcp_sync.parse_servers(client_format,
                                           json.dumps({key: entries})),
                    {"grafana": "http://h/mcp", "fetch": None})

    def test_codex_reads_an_empty_url(self):
        text = '[mcp_servers.a]\nurl = ""\n'
        self.assertEqual(mcp_sync.parse_servers("codex", text), {"a": ""})

    def test_codex_brackets_in_escaped_strings_do_not_open_an_array(self):
        text = '[mcp_servers.a]\nargs = ["\\"[", \'\\\']\nurl = "u"\n'
        self.assertEqual(mcp_sync.parse_servers("codex", text), {"a": "u"})

    def test_hermes_reads_yaml_block_entries_and_empty_ones(self):
        text = "mcp_servers:\n  grafana:\n    url: http://h/mcp\n  fetch:\n"
        self.assertEqual(mcp_sync.parse_servers("hermes", text),
                         {"grafana": "http://h/mcp", "fetch": None})

    def test_a_file_without_servers_has_none(self):
        self.assertEqual(mcp_sync.parse_servers("hermes", ""), {})
        self.assertEqual(mcp_sync.parse_servers("claude", "{}"), {})

    def test_refuses_a_server_name_that_is_not_a_string(self):
        with self.assertRaisesRegex(ValueError, "no map of server"):
            mcp_sync.parse_servers("hermes", "mcp_servers:\n  on: {}\n")

    def test_refuses_a_file_without_a_map_of_entries(self):
        for client_format, text in (("hermes", "- a list\n"), ("claude", "[]"),
                          ("claude", '{"mcpServers": []}'),
                          ("claude", '{"mcpServers": {"fetch": false}}'),
                          ("vscode", '{"servers": {"a": "b"}}')):
            with self.subTest(text=text):
                with self.assertRaisesRegex(ValueError, "no map of server"):
                    mcp_sync.parse_servers(client_format, text)
        with self.assertRaises(ValueError):
            mcp_sync.parse_servers("claude", "mcpServers: {}")


class DriftTest(unittest.TestCase):

    def test_matching_client_has_no_drift(self):
        servers = {"fetch": None, "grafana": "http://s/mcp"}
        everything = MANIFEST["clients"]["everything"]
        self.assertEqual(mcp_sync.drift(MANIFEST, everything, servers), [])

    def test_reports_missing_extra_and_wrong_url(self):
        # The wrapper loads only web, so grafana is extra there; the stack
        # client gets the host URL instead of the stack one.
        wrapper = MANIFEST["clients"]["wrapper"]
        self.assertEqual(
            mcp_sync.drift(MANIFEST, wrapper, {"grafana": "http://h/mcp"}),
            ["missing fetch", "not in its groups: grafana"])
        everything = MANIFEST["clients"]["everything"]
        self.assertEqual(
            mcp_sync.drift(MANIFEST, everything,
                           {"fetch": None, "grafana": "http://h/mcp"}),
            ["grafana: url http://h/mcp, manifest says http://s/mcp"])

    def test_stdio_server_given_a_url_drifts(self):
        everything = MANIFEST["clients"]["everything"]
        self.assertEqual(
            mcp_sync.drift(MANIFEST, everything, {"fetch": "http://f/mcp",
                                                  "grafana": "http://s/mcp"}),
            ["fetch: url http://f/mcp, manifest says None"])


class CheckTest(unittest.TestCase):

    def test_reports_drift_and_missing_files_and_returns_1(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            good = os.path.join(temp_dir, "good.json")
            with open(good, "w") as out:
                json.dump({"mcpServers": {"fetch": {"command": "uvx"}}}, out)
            manifest = manifest_with()
            manifest["clients"]["wrapper"]["path"] = good
            manifest["clients"]["everything"]["path"] = os.path.join(
                temp_dir, "absent.json")
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                status = mcp_sync.check(manifest)
        self.assertEqual(status, 1)
        self.assertIn("everything: drifts\n  no file ", out.getvalue())
        self.assertIn("wrapper: ok\n", out.getvalue())

    def test_a_directory_or_broken_yaml_drifts_with_the_error_type(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            broken = os.path.join(temp_dir, "hermes.yaml")
            with open(broken, "w") as out:
                out.write("mcp_servers: [unclosed\n")
            manifest = manifest_with()
            manifest["clients"] = {
                "folder": dict(MANIFEST["clients"]["wrapper"], path=temp_dir),
                "hermes": dict(MANIFEST["clients"]["wrapper"], path=broken,
                               format="hermes")}
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(mcp_sync.check(manifest), 1)
        self.assertIn("(IsADirectoryError)", out.getvalue())
        self.assertIn("(ParserError)", out.getvalue())

    def test_an_unreadable_file_drifts_and_the_next_is_still_checked(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            broken = os.path.join(temp_dir, "a")
            good = os.path.join(temp_dir, "b")
            with open(broken, "w") as out:
                out.write('{"mcpServers": {"fetch": "TOKEN-abc"')
            with open(good, "w") as out:
                json.dump({"mcpServers": {"fetch": {}}}, out)
            manifest = manifest_with()
            manifest["clients"]["everything"]["path"] = broken
            manifest["clients"]["wrapper"]["path"] = good
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                status = mcp_sync.check(manifest)
        self.assertEqual(status, 1)
        self.assertIn("  cannot read %s (JSONDecodeError)\n" % broken,
                      out.getvalue())
        self.assertNotIn("TOKEN", out.getvalue())
        self.assertIn("wrapper: ok\n", out.getvalue())

    def test_returns_0_when_every_client_matches(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            good = os.path.join(temp_dir, "good.json")
            with open(good, "w") as out:
                json.dump({"mcpServers": {"fetch": {"command": "uvx"}}}, out)
            manifest = manifest_with()
            del manifest["clients"]["everything"]
            manifest["clients"]["wrapper"]["path"] = good
            with mock.patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(mcp_sync.check(manifest), 0)


SECRETS = {"TOKEN": "t0k", "KEY": "k3y"}
INLINE = {"network": "stack", "secrets": "inline"}
HELPER = {"network": "host", "secrets": "helper", "npm_cache": "/cache"}
SITE = {"url": {"host": "http://h/mcp", "stack": "http://s/mcp"},
        "headers": {"Authorization": "Bearer ${TOKEN}", "X-Mode": "ro"},
        "timeout": 120}
TOOL = {"command": "npx", "args": ["-y", "tool"],
        "env": {"KEY": "${KEY}", "URL": {"host": "h", "stack": "s"}}}


class BuildEntryTest(unittest.TestCase):

    def test_inline_http_writes_the_value_and_the_network_url(self):
        entry = mcp_sync.build_entry("site", SITE, INLINE, SECRETS)
        self.assertEqual(entry["url"], "http://s/mcp")
        self.assertEqual(entry["headers"],
                         {"Authorization": "Bearer t0k", "X-Mode": "ro"})
        self.assertEqual(entry["timeout"], 120)

    def test_helper_http_leaves_secret_headers_to_the_helpers(self):
        entry = mcp_sync.build_entry("site", SITE, HELPER, SECRETS)
        self.assertEqual(entry["headers"], {"X-Mode": "ro"})
        self.assertEqual(entry["secret_headers"],
                         {"Authorization": "Bearer ${TOKEN}"})

    def test_an_unset_or_empty_secret_is_refused(self):
        for secrets in ({}, {"TOKEN": ""}):
            with self.subTest(secrets=secrets):
                with self.assertRaisesRegex(ValueError, "TOKEN is not set"):
                    mcp_sync.build_entry("site", SITE, INLINE, secrets)

    def test_inline_stdio_writes_the_value_and_no_npm_cache_unset(self):
        entry = mcp_sync.build_entry("tool", TOOL, INLINE, SECRETS)
        self.assertEqual((entry["command"], entry["args"]),
                         ("npx", ["-y", "tool"]))
        self.assertEqual(entry["env"], {"KEY": "k3y", "URL": "s"})

    def test_helper_stdio_runs_through_with_env_with_the_npm_cache(self):
        entry = mcp_sync.build_entry("tool", TOOL, HELPER, SECRETS)
        self.assertEqual(entry["command"], mcp_sync._HELPERS + "/with-env")
        self.assertEqual(entry["args"], ["KEY", "--", "npx", "-y", "tool"])
        self.assertEqual(entry["env"], {"NPM_CONFIG_CACHE": "/cache",
                                        "URL": "h"})

    def test_a_command_without_args_gets_an_empty_list(self):
        entry = mcp_sync.build_entry("tool", {"command": "uvx"}, INLINE, {})
        self.assertEqual(entry["args"], [])

    def test_npm_cache_is_for_npx_only(self):
        spec = {"command": "uvx", "args": ["tool"]}
        entry = mcp_sync.build_entry("tool", spec, HELPER, SECRETS)
        self.assertEqual(entry["env"], {})

    def test_helper_leaves_servers_without_secrets_as_they_are(self):
        tool = mcp_sync.build_entry("tool", {"command": "uvx", "args": ["t"]},
                                    HELPER, SECRETS)
        self.assertEqual((tool["command"], tool["args"]), ("uvx", ["t"]))
        site = mcp_sync.build_entry("site", {"url": "http://h/mcp"}, HELPER,
                                    SECRETS)
        self.assertNotIn("secret_headers", site)

    def test_helper_stdio_refuses_a_renamed_secret(self):
        spec = dict(TOOL, env={"API_KEY": "${KEY}"})
        with self.assertRaisesRegex(ValueError, "cannot set API_KEY"):
            mcp_sync.build_entry("tool", spec, HELPER, SECRETS)


class JsonEntryTest(unittest.TestCase):
    HELPED = {"url": "http://h/mcp", "headers": {"X-Mode": "ro"},
              "secret_headers": {"Authorization": "Bearer ${TOKEN}"}}

    def test_sends_a_bearer_token_through_bearer(self):
        self.assertEqual(mcp_sync._json_entry("site", self.HELPED), {
            "type": "http", "url": "http://h/mcp",
            "headers": {"X-Mode": "ro"},
            "headersHelper": mcp_sync._HELPERS + "/bearer TOKEN"})

    def test_prefers_the_servers_own_helper_for_every_header(self):
        with tempfile.TemporaryDirectory() as helpers:
            open(os.path.join(helpers, "site"), "w").close()
            with mock.patch.object(mcp_sync, "_HELPERS", helpers):
                out = mcp_sync._json_entry("site", self.HELPED)
        self.assertEqual(out["headersHelper"], helpers + "/site")
        self.assertNotIn("headers", out)

    def test_stdio_entry_keeps_its_env(self):
        entry = {"command": "uvx", "args": ["t"], "env": {"K": "v"}}
        self.assertEqual(mcp_sync._json_entry("tool", entry), {
            "type": "stdio", "command": "uvx", "args": ["t"],
            "env": {"K": "v"}})

    def test_refuses_headers_no_helper_sends(self):
        # bearer sends one header only, so a second secret needs a helper.
        for secret in ({"X-Password": "${TOKEN}"},
                       {"Authorization": "Bearer ${TOKEN}",
                        "X-Password": "${KEY}"}):
            entry = dict(self.HELPED, secret_headers=secret)
            with self.subTest(secret=sorted(secret)):
                with self.assertRaisesRegex(ValueError, "no helper sends"):
                    mcp_sync._json_entry("site", entry)


class CodexTest(unittest.TestCase):
    HELPED = {"url": "http://h/mcp", "headers": {"X-User": "me"},
              "secret_headers": {"Authorization": "Bearer ${TOKEN}",
                                 "X-Password": "${KEY}"},
              "timeout": 120}

    def test_helper_http_names_the_variables_codex_reads(self):
        self.assertEqual(mcp_sync._codex_table("site", self.HELPED), "\n".join([
            "[mcp_servers.site]",
            'url = "http://h/mcp"',
            'bearer_token_env_var = "TOKEN"',
            'http_headers = { "X-User" = "me" }',
            'env_http_headers = { "X-Password" = "KEY" }',
            "startup_timeout_sec = 60",
            "tool_timeout_sec = 120", ""]))

    def test_refuses_a_secret_header_codex_cannot_read(self):
        # bearer_token_env_var sets Authorization only, with Bearer.
        for header, value in (("X-Key", "k=${KEY}"), ("X-Key", "Bearer ${KEY}"),
                              ("Authorization", "Basic ${KEY}")):
            entry = dict(self.HELPED, secret_headers={header: value})
            with self.subTest(header=header, value=value):
                with self.assertRaisesRegex(ValueError,
                                            "cannot read " + header):
                    mcp_sync._codex_table("site", entry)

    def test_a_whole_secret_authorization_is_an_env_header(self):
        entry = dict(self.HELPED, secret_headers={"Authorization": "${KEY}"})
        self.assertIn('env_http_headers = { "Authorization" = "KEY" }',
                      mcp_sync._codex_table("site", entry))

    def test_stdio_table_without_a_timeout_and_with_a_quoted_name(self):
        entry = {"command": "npx", "args": ["-y", 'a"b'], "env": {"K": "v"},
                 "timeout": None}
        self.assertEqual(mcp_sync._codex_table("t\u00e9", entry), "\n".join([
            '[mcp_servers."t\u00e9"]',
            'command = "npx"',
            'args = ["-y", "a\\"b"]',
            'env = { "K" = "v" }',
            "startup_timeout_sec = 60", ""]))

    def test_toml_keeps_unicode_and_escapes_del(self):
        # TOML refuses JSON's surrogate pairs and a raw DEL.
        self.assertEqual(mcp_sync._toml(["\U0001f600", "\x7f"]),
                         '["\U0001f600", "\\u007f"]')
        self.assertEqual(mcp_sync._toml({"\U0001f600": "v"}),
                         '{ "\U0001f600" = "v" }')

    def test_a_written_non_ascii_name_reads_back(self):
        table = mcp_sync._codex_table("t\u00e9", self.ENTRY)
        self.assertEqual(mcp_sync.parse_servers("codex", table),
                         {"t\u00e9": "http://h/mcp"})

    def test_stdio_table_without_env_has_no_env_line(self):
        entry = {"command": "uvx", "args": [], "env": {}, "timeout": None}
        self.assertNotIn("env =", mcp_sync._codex_table("tool", entry))

    ENTRY = {"url": "http://h/mcp", "headers": {}, "timeout": None}

    @staticmethod
    def table(name):
        return ('[mcp_servers.%s]\nurl = "http://h/mcp"\n'
                "startup_timeout_sec = 60\n" % name)

    def test_each_table_follows_one_blank_line(self):
        self.assertEqual(
            add_entries("codex", 'model = "x"\n\n',
                                  {"a": self.ENTRY, "b": self.ENTRY}),
            'model = "x"\n\n' + self.table("a") + "\n" + self.table("b"))

    def test_a_blank_file_gets_no_leading_blank_line(self):
        self.assertEqual(
            add_entries("codex", "\n", {"a": self.ENTRY}),
            self.table("a"))

    def test_env_notes_name_the_variables_the_env_file_lacks(self):
        with tempfile.NamedTemporaryFile("w") as env:
            env.write("TOKEN=x\n")
            env.flush()
            notes = mcp_sync._env_notes({"env_file": env.name},
                                        {"site": self.HELPED})
        self.assertEqual(notes, ["  set KEY in %s" % env.name])

    def test_env_notes_name_a_variable_the_env_file_leaves_empty(self):
        with tempfile.NamedTemporaryFile("w") as env:
            env.write("TOKEN=x\nKEY=\n")
            env.flush()
            notes = mcp_sync._env_notes({"env_file": env.name},
                                        {"site": self.HELPED})
        self.assertEqual(notes, ["  set KEY in %s" % env.name])

    def test_env_notes_are_empty_for_a_client_without_env_file(self):
        self.assertEqual(mcp_sync._env_notes({}, {"site": self.HELPED}), [])

    def test_env_notes_count_a_missing_env_file_as_empty(self):
        self.assertEqual(
            mcp_sync._env_notes({"env_file": "/nonexistent/codex.env"},
                                {"site": self.HELPED}),
            ["  set KEY in /nonexistent/codex.env",
             "  set TOKEN in /nonexistent/codex.env"])

    def test_env_notes_skip_entries_without_secret_headers(self):
        self.assertEqual(
            mcp_sync._env_notes({"env_file": "/nonexistent/codex.env"},
                                {"site": self.ENTRY}), [])


class OpencodeTest(unittest.TestCase):
    TEXT = json.dumps({"tools": {"x_*": False}, "agent": {
        "ops": {"tools": {"x_*": True}}, "mail": {"tools": {}}, "plan": {}}})

    def test_entries_take_opencodes_shape(self):
        site = {"url": "http://h/mcp", "headers": {"A": "{env:T}"}}
        bare = {"url": "http://h/mcp", "headers": {}}
        tool = {"command": "npx", "args": ["-y", "t"], "env": {"K": "v"}}
        self.assertEqual(mcp_sync._opencode_entry("site", site), {
            "type": "remote", "url": "http://h/mcp", "enabled": True,
            "oauth": False, "headers": {"A": "{env:T}"}})
        self.assertEqual(mcp_sync._opencode_entry("bare", bare), {
            "type": "remote", "url": "http://h/mcp", "enabled": True})
        self.assertNotIn("environment",
                         mcp_sync._opencode_entry("tool", dict(tool, env={})))
        self.assertEqual(mcp_sync._opencode_entry("tool", tool), {
            "type": "local", "command": ["npx", "-y", "t"], "enabled": True,
            "environment": {"K": "v"}})

    def test_new_server_is_off_except_in_its_groups_agent(self):
        entry = {"url": "http://h/mcp", "headers": {}, "group": "ops"}
        data = json.loads(add_entries("opencode", self.TEXT,
                                             {"grafana": entry}))
        self.assertEqual(data["mcp"]["grafana"]["url"], "http://h/mcp")
        self.assertIs(data["tools"]["grafana_*"], False)
        self.assertIs(data["agent"]["ops"]["tools"]["grafana_*"], True)
        self.assertIs(data["agent"]["mail"]["tools"]["grafana_*"], False)
        self.assertNotIn("tools", data["agent"]["plan"])
        self.assertIs(data["tools"]["x_*"], False)
        self.assertIs(data["agent"]["ops"]["tools"]["x_*"], True)

    def test_env_style_writes_env_references_and_names_them(self):
        client = dict(INLINE, secrets="env")
        site = mcp_sync.build_entry("site", SITE, client, {})
        self.assertEqual(site["headers"]["Authorization"],
                         "Bearer {env:TOKEN}")
        self.assertEqual(site["env_vars"], ["TOKEN"])
        tool = mcp_sync.build_entry("tool", TOOL, client, {})
        self.assertEqual(tool["env"], {"KEY": "{env:KEY}", "URL": "s"})
        self.assertEqual(tool["env_vars"], ["KEY"])

    def test_a_config_without_tools_or_agents_gets_a_global_gate(self):
        entry = {"url": "http://h/mcp", "headers": {}, "group": "ops"}
        data = json.loads(add_entries(
            "opencode", "{}", {"grafana": entry}))
        self.assertEqual(data["tools"], {"grafana_*": False})

    def test_notes_name_exports_and_servers_no_agent_got(self):
        entries = {"site": {"env_vars": ["TOKEN"], "group": "ops",
                            "placed": True},
                   "tool": {"env_vars": ["KEY"], "group": "games",
                            "placed": False}}
        self.assertEqual(
            mcp_sync._opencode_notes({"format": "opencode"}, entries),
            ["  export KEY where opencode starts",
             "  export TOKEN where opencode starts",
             "  tool is off in every agent (no games subagent): turn tool_*"
             " on by hand where games is loaded"])

    def test_notes_are_empty_for_other_clients(self):
        entries = {"tool": {"env_vars": ["KEY"], "group": "games",
                            "placed": False}}
        self.assertEqual(
            mcp_sync._opencode_notes({"format": "codex"}, entries), [])

    def test_gate_places_a_server_only_in_its_groups_agent_with_tools(self):
        # "plan" has no tools map, so it cannot get a server.
        text = json.dumps({"agent": {
            "ops": {"tools": {}}, "orchestrator": {"tools": {}},
            "plan": {}}})
        for server, group, placed in (("grafana", "ops", True),
                                      ("search2", "web-info", False),
                                      ("web", "plan", False)):
            entry = {"url": "http://h/mcp", "headers": {}, "group": group}
            with self.subTest(server=server):
                data = json.loads(add_entries(
                    "opencode", text, {server: entry}))
                self.assertIs(entry["placed"], placed)
                self.assertIs(data["agent"]["orchestrator"]["tools"][
                    server + "_*"], False)
                self.assertNotIn("tools", data["agent"]["plan"])


class SyncTest(unittest.TestCase):
    # Claude Code writes 2-space JSON without a final newline, VS Code
    # 4-space JSON with one.

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.manifest = manifest_with()
        self.manifest["clients"] = {}

    def client(self, name, text, **fields):
        path = os.path.join(self.temp_dir.name, name)
        with open(path, "w") as out:
            out.write(text)
        self.manifest["clients"][name] = dict(
            {"path": path, "format": "claude", "network": "stack",
             "groups": "all", "secrets": "inline"}, **fields)
        return path

    def run_sync(self, apply):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            status = mcp_sync.sync(self.manifest, SECRETS, apply)
        return status, out.getvalue()

    def test_dry_run_names_what_it_would_add_and_writes_nothing(self):
        text = '{\n  "mcpServers": {}\n}'
        path = self.client("claude", text)
        self.assertEqual(self.run_sync(False),
                         (0, "claude: would add fetch, grafana\n"))
        with open(path) as config:
            self.assertEqual(config.read(), text)

    def test_apply_adds_entries_in_the_files_indent_and_keeps_a_backup(self):
        text = '{\n    "servers": {\n        "fetch": {"x": 1}\n    }\n}\n'
        path = self.client("vscode", text, format="vscode")
        status, out = self.run_sync(True)
        self.assertEqual(status, 0)
        self.assertIn("vscode: added grafana (backup ", out)
        with open(path) as config:
            written = config.read()
        self.assertTrue(written.startswith('{\n    "servers"'))
        self.assertTrue(written.endswith("}\n"))
        servers = json.loads(written)["servers"]
        self.assertEqual(servers["fetch"], {"x": 1})
        self.assertEqual(servers["grafana"],
                         {"type": "http", "url": "http://s/mcp"})
        backups = [name for name in os.listdir(self.temp_dir.name)
                   if name.startswith("vscode.bak-mcp-sync-")]
        self.assertEqual(len(backups), 1)

    def test_apply_writes_a_stdio_entry_and_creates_the_server_map(self):
        path = self.client("claude", "{}", groups=["web"])
        self.run_sync(True)
        with open(path) as config:
            written = config.read()
        self.assertFalse(written.endswith("\n"))
        self.assertTrue(written.startswith('{\n  "mcpServers"'))
        self.assertEqual(json.loads(written)["mcpServers"]["fetch"],
                         {"type": "stdio", "command": "uvx",
                          "args": ["mcp-server-fetch"]})

    def test_copilot_entries_turn_every_tool_on(self):
        path = self.client("copilot", "{}", format="copilot")
        self.run_sync(True)
        with open(path) as config:
            servers = json.load(config)["mcpServers"]
        self.assertEqual(servers["fetch"],
                         {"type": "stdio", "command": "uvx",
                          "args": ["mcp-server-fetch"], "tools": ["*"]})
        self.assertEqual(servers["grafana"],
                         {"type": "http", "url": "http://s/mcp",
                          "tools": ["*"]})

    def test_a_failed_write_leaves_the_file_and_no_temporary_file(self):
        path = self.client("claude", "{}")
        with mock.patch.object(mcp_sync.os, "replace",
                               side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_sync(True)
        with open(path) as config:
            self.assertEqual(config.read(), "{}")
        left = sorted(name for name in os.listdir(self.temp_dir.name)
                      if not name.startswith("claude.bak-mcp-sync-"))
        self.assertEqual(left, ["claude"])

    def test_codex_client_gets_tables_and_notes_for_its_env_file(self):
        env = os.path.join(self.temp_dir.name, "codex.env")
        with open(env, "w") as out:
            out.write("OTHER=1\n")
        self.manifest["servers"]["grafana"]["headers"] = {
            "Authorization": "Bearer ${TOKEN}"}
        path = self.client("codex", 'model = "x"\n', format="codex",
                           network="host", secrets="helper", env_file=env)
        status, out = self.run_sync(True)
        self.assertEqual(status, 0)
        self.assertIn("  set TOKEN in %s\n" % env, out)
        with open(path) as config:
            self.assertIn('[mcp_servers.grafana]\nurl = "http://h/mcp"\n'
                          'bearer_token_env_var = "TOKEN"\n', config.read())

    def test_inline_codex_client_gets_the_value_and_no_notes(self):
        self.manifest["servers"]["grafana"]["headers"] = {
            "Authorization": "Bearer ${TOKEN}"}
        path = self.client("codex", "", format="codex", groups=["ops"])
        status, out = self.run_sync(True)
        self.assertEqual(status, 0)
        self.assertNotIn("  set ", out)
        with open(path) as config:
            self.assertIn('http_headers = { "Authorization" = "Bearer t0k" }',
                          config.read())

    def test_opencode_client_is_gated_by_group_with_notes(self):
        self.manifest["servers"]["grafana"]["headers"] = {
            "Authorization": "Bearer ${TOKEN}"}
        text = json.dumps({"agent": {"ops": {"tools": {}}}})
        path = self.client("opencode", text, format="opencode",
                           network="host", secrets="env", groups=["ops"])
        self.assertEqual(self.run_sync(True)[1].splitlines()[1:],
                         ["  export TOKEN where opencode starts"])
        with open(path) as config:
            data = json.load(config)
        self.assertEqual(data["mcp"]["grafana"]["headers"],
                         {"Authorization": "Bearer {env:TOKEN}"})
        self.assertIs(data["agent"]["ops"]["tools"]["grafana_*"], True)

    def test_a_server_that_cannot_be_built_is_left_out(self):
        # grafana's secret is unset: "b" still gets fetch, "a" all it needs.
        self.manifest["servers"]["grafana"]["headers"] = {"X": "${UNSET}"}
        path_a = self.client("a", "{}", groups=["web"])
        path_b = self.client("b", "{}")
        status, out = self.run_sync(True)
        self.assertEqual(status, 1)
        self.assertIn("b: cannot build grafana: UNSET is not set", out)
        for path in (path_a, path_b):
            with open(path) as config:
                self.assertEqual(list(json.load(config)["mcpServers"]),
                                 ["fetch"])

    def test_a_dry_run_still_plans_the_servers_it_can_build(self):
        self.manifest["servers"]["grafana"]["headers"] = {"X": "${UNSET}"}
        self.client("b", "{}")
        self.assertEqual(self.run_sync(False), (
            1, "b: cannot build grafana: UNSET is not set in stack/.env\n"
               "b: would add fetch\n"))

    def test_a_client_with_nothing_buildable_is_not_written(self):
        self.manifest["servers"]["grafana"]["headers"] = {"X": "${UNSET}"}
        path = self.client("o", "{}", groups=["ops"])
        self.assertEqual(self.run_sync(True), (
            1, "o: cannot build grafana: UNSET is not set in stack/.env\n"))
        with open(path) as config:
            self.assertEqual(config.read(), "{}")

    def test_a_server_no_helper_can_send_is_left_out(self):
        # No helper sends X-Password: "h" still gets fetch, "s" both.
        self.manifest["servers"]["grafana"]["headers"] = {
            "X-Password": "${TOKEN}"}
        path_h = self.client("h", "{}", network="host", secrets="helper")
        path_s = self.client("s", "{}")
        with mock.patch.object(mcp_sync, "_HELPERS", self.temp_dir.name):
            status, out = self.run_sync(True)
        self.assertEqual(status, 1)
        self.assertIn("h: cannot build grafana: grafana: no helper sends",
                      out)
        with open(path_h) as config:
            self.assertEqual(list(json.load(config)["mcpServers"]),
                             ["fetch"])
        with open(path_s) as config:
            self.assertEqual(sorted(json.load(config)["mcpServers"]),
                             ["fetch", "grafana"])

    def test_a_format_without_a_writer_returns_1(self):
        self.client("hermes", "mcp_servers: {}\n", format="hermes",
                    secrets=None)
        self.assertEqual(self.run_sync(True),
                         (1, "hermes: add by hand: fetch, grafana\n"))

    def test_a_missing_file_returns_1(self):
        path = os.path.join(self.temp_dir.name, "gone")
        self.manifest["clients"]["gone"] = {
            "path": path, "format": "claude", "network": "stack",
            "groups": "all", "secrets": "inline"}
        self.assertEqual(self.run_sync(True), (1, "gone: no file %s\n" % path))

    def test_a_complete_client_prints_nothing(self):
        self.client("claude", json.dumps({"mcpServers": {
            "fetch": {}, "grafana": {"url": "http://s/mcp"}}}))
        self.assertEqual(self.run_sync(True), (0, ""))


class EnvSecretsTest(unittest.TestCase):

    def test_reads_assignments_and_skips_comments_and_blank_lines(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env") as env:
            env.write("# A=comment\n\nTOKEN=a=b\nEMPTY=\n")
            env.flush()
            self.assertEqual(mcp_sync.env_secrets(env.name),
                             {"TOKEN": "a=b", "EMPTY": ""})


class MainTest(unittest.TestCase):

    def test_check_runs_on_the_manifest_and_returns_its_status(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            manifest = copy.deepcopy(MANIFEST)
            del manifest["clients"]["everything"]
            manifest["clients"]["wrapper"]["path"] = os.path.join(temp_dir, "b")
            with open(manifest["clients"]["wrapper"]["path"], "w") as out:
                json.dump({"mcpServers": {}}, out)
            path = os.path.join(temp_dir, "manifest.yaml")
            with open(path, "w") as out:
                yaml.safe_dump(manifest, out)
            with mock.patch.object(mcp_sync, "_MANIFEST", path), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(mcp_sync.main(["mcp_sync.py", "check"]), 1)
        self.assertEqual(out.getvalue(), "wrapper: drifts\n  missing fetch\n")

    def test_an_invalid_manifest_is_refused(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "manifest.yaml")
            with open(path, "w") as out:
                out.write("groups: {}\n")
            with mock.patch.object(mcp_sync, "_MANIFEST", path):
                with self.assertRaisesRegex(ValueError, "servers map"):
                    mcp_sync.main(["mcp_sync.py", "check"])

    def test_sync_with_apply_writes_the_missing_servers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            manifest = copy.deepcopy(MANIFEST)
            del manifest["clients"]["everything"]
            client = os.path.join(temp_dir, "b")
            manifest["clients"]["wrapper"]["path"] = client
            with open(client, "w") as out:
                out.write("{}")
            path = os.path.join(temp_dir, "manifest.yaml")
            with open(path, "w") as out:
                yaml.safe_dump(manifest, out)
            with mock.patch.object(mcp_sync, "_MANIFEST", path), \
                    mock.patch.object(mcp_sync, "env_secrets",
                                      return_value={}), \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(
                    mcp_sync.main(["mcp_sync.py", "sync", "--apply"]), 0)
            with open(client) as config:
                self.assertIn("fetch", json.load(config)["mcpServers"])

    def test_sync_without_apply_writes_nothing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            manifest = copy.deepcopy(MANIFEST)
            del manifest["clients"]["everything"]
            client = os.path.join(temp_dir, "b")
            manifest["clients"]["wrapper"]["path"] = client
            with open(client, "w") as out:
                out.write("{}")
            path = os.path.join(temp_dir, "manifest.yaml")
            with open(path, "w") as out:
                yaml.safe_dump(manifest, out)
            with mock.patch.object(mcp_sync, "_MANIFEST", path), \
                    mock.patch.object(mcp_sync, "env_secrets",
                                      return_value={}), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(mcp_sync.main(["mcp_sync.py", "sync"]), 0)
            with open(client) as config:
                self.assertEqual(config.read(), "{}")
        self.assertEqual(out.getvalue(), "wrapper: would add fetch\n")

    def test_other_arguments_print_the_usage_and_return_2(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(mcp_sync.main(["mcp_sync.py", "chek"]), 2)
        self.assertEqual(stderr.getvalue(), mcp_sync._USAGE + "\n")


class ManifestTest(unittest.TestCase):

    def test_checked_in_manifest_is_valid(self):
        with open(mcp_sync._MANIFEST) as source:
            mcp_sync.validate(yaml.safe_load(source))

    def test_hermes_loads_every_group_but_terminal(self):
        with open(mcp_sync._MANIFEST) as source:
            manifest = yaml.safe_load(source)
        groups = set(manifest["groups"])
        clients = manifest["clients"]
        for client in ("hermes", "claude-hermes", "codex-hermes"):
            with self.subTest(client):
                self.assertEqual(groups - set(clients[client]["groups"]),
                                 {"terminal"})

    def test_code_servers_orchestrators_get_no_terminal_on_the_host(self):
        with open(mcp_sync._MANIFEST) as source:
            manifest = yaml.safe_load(source)
        servers = mcp_sync._expected_servers(
            manifest, manifest["clients"]["claude-code-server-orchestrators"])
        self.assertTrue(servers)
        self.assertFalse({"tmux", "emacs"} & set(servers),
                         "they stay in their own container")

    def test_only_the_orchestrators_leave_live_data_to_a_subagent(self):
        with open(mcp_sync._MANIFEST, encoding="utf-8") as source:
            manifest = yaml.safe_load(source)
        self.assertEqual(
            {name for name, client in manifest["clients"].items()
             if "weather" not in mcp_sync._expected_servers(manifest, client)},
            {"claude-orchestrators", "claude-code-server-orchestrators"})


if __name__ == "__main__":
    unittest.main()
