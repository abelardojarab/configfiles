"""Tests for mcp_sync: manifest validation, client parsing and drift."""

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
        },
        "wrapper": {
            "path": "b", "format": "claude", "network": "host",
            "groups": ["web"],
        },
    },
}


def manifest_with(**changes):
    manifest = copy.deepcopy(MANIFEST)
    manifest.update(changes)
    return manifest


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
                 "headers A needs a non-empty string")):
            servers = dict(MANIFEST["servers"], **{server: spec})
            with self.subTest(spec=spec):
                with self.assertRaisesRegex(ValueError, message):
                    mcp_sync.validate(manifest_with(servers=servers))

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

    def test_other_arguments_print_the_usage_and_return_2(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(mcp_sync.main(["mcp_sync.py", "chek"]), 2)
        self.assertEqual(stderr.getvalue(), mcp_sync._USAGE + "\n")


class ManifestTest(unittest.TestCase):

    def test_checked_in_manifest_is_valid(self):
        with open(mcp_sync._MANIFEST) as source:
            mcp_sync.validate(yaml.safe_load(source))


if __name__ == "__main__":
    unittest.main()
