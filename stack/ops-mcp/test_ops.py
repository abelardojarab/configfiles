"""Tests what the ops MCP servers may write, and that all stay off the LAN.

Run in the ops-mcp image, with MLflow's Python (the only one that can
build the MLflow server) and stack/ mounted for the compose file (from
stack/):
  docker run --rm -v "$PWD:/stack:ro" -w /stack/ops-mcp \
      -e PYTHONDONTWRITEBYTECODE=1 --entrypoint /opt/tools/mlflow/bin/python \
      stack-ops-mcp -m unittest test_ops
"""

import asyncio
import importlib.util
import io
import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

import healthcheck

_HERE = Path(__file__).resolve().parent
_WRITE_VERB = re.compile(r"^(create|delete|update|set|log|link|rename|"
                         r"restore|register|serve|build|run|predict|"
                         r"evaluate|prepare|generate)_")


def _service(name):
    """The lines of one service's block in docker-compose.yml."""
    text = (_HERE.parent / "docker-compose.yml").read_text()
    # Join YAML's backslash continuations (the split digest pins).
    text = re.sub(r"\\\n\s*", "", text)
    block = re.search(rf"\n  {name}:\n(.*?)(?=\n  \S)", text, re.S).group(1)
    return [line.strip() for line in block.splitlines()
            if line.strip() and not line.strip().startswith("#")]


class LaunchTest(unittest.TestCase):
    """ops-mcp/launch: servers are alone, and read-only but Zabbix."""

    def setUp(self):
        self.launch = (_HERE / "launch").read_text()

    def case(self, name):
        return re.search(rf"\n  {name}\)\n(.*?);;", self.launch, re.S).group(1)

    def test_every_served_name_has_a_case(self):
        names = json.loads((_HERE / "servers.json").read_text())["mcpServers"]
        for name, server in names.items():
            self.assertEqual(server["args"], [name])
            self.assertIn("exec env -i $base", self.case(name))

    def test_zabbix_is_read_write_but_for_scripts_and_accounts(self):
        self.assertIn("READ_ONLY=false", self.case("zabbix"))
        fixed, blocked, allowed = (
            re.search(rf"""{name}=(['"])(.+?)\1""",
                      self.case("zabbix")).group(2)
            for name in ("fixed", "BLACKLIST", "WHITELIST"))
        blocked = blocked.replace("$fixed", fixed)
        for method, passes in (("host.get", True), ("hostgroup.create", True),
                               ("usergroup.get", True),
                               ("user.login", False), ("User.create", False),
                               ("token.generate", False),
                               ("role.update", False),
                               ("usergroup.update", False),
                               ("userdirectory.create", False),
                               ("authentication.update", False),
                               ("script.execute", False),
                               ("Script.create", False),
                               ("script_.execute", False),
                               ("send_api_request.__call__", False)):
            with self.subTest(method):
                self.assertEqual(bool(re.match(allowed, method)
                                      and not re.match(blocked, method)),
                                 passes)

    def test_read_only_switches(self):
        switches = {
            "elasticsearch": ["DISABLE_HIGH_RISK_OPERATIONS=true"],
            "mlflow": ["/app/mlflow_readonly.py"],
            "portainer": ["PORTAINER_READ_ONLY=1", "PORTAINER_NO_PROXY=1"],
        }
        for name, needed in switches.items():
            for switch in needed:
                with self.subTest(name=name, switch=switch):
                    self.assertIn(switch, self.case(name))

    def test_servers_see_only_their_own_tokens(self):
        tokens = {"zabbix": "ZABBIX_TOKEN",
                  "portainer": "PORTAINER_API_KEY"}
        for name in ("zabbix", "elasticsearch", "mlflow", "portainer"):
            for owner, token in tokens.items():
                if owner != name:
                    with self.subTest(name=name, token=token):
                        self.assertNotIn(token, self.case(name))


class HealthcheckTest(unittest.TestCase):
    """healthcheck.py: unhealthy when any expected server is missing."""

    def test_skipped_or_failed_servers_are_reported(self):
        expected = ["zabbix", "mlflow", "portainer"]
        status = {"server_instances": {"zabbix": "configured",
                                       "mlflow": "failed"}}
        self.assertEqual(healthcheck.failures(status, expected),
                         ["mlflow", "portainer"])
        status["server_instances"].update(mlflow="configured",
                                          portainer="configured")
        self.assertEqual(healthcheck.failures(status, expected), [])

    def check(self, response):
        """Return main()'s exit code when /status gives response.

        An exception in response is raised by urlopen instead.
        """
        if isinstance(response, Exception):
            urlopen = mock.Mock(side_effect=response)
        else:
            body = io.BytesIO(json.dumps(response).encode())
            urlopen = mock.MagicMock()
            urlopen.return_value.__enter__.return_value = body
        with mock.patch.dict(os.environ, BIND="127.0.0.1", PORT="1"), \
                mock.patch.object(healthcheck.urllib.request, "urlopen",
                                  urlopen), \
                mock.patch("sys.stdout", io.StringIO()):
            return healthcheck.main()

    def test_exit_code(self):
        names = json.loads((_HERE / "servers.json").read_text())["mcpServers"]
        up = {"server_instances": {name: "configured" for name in names}}
        self.assertEqual(self.check(up), 0)
        up["server_instances"]["zabbix"] = "failed"
        self.assertEqual(self.check(up), 1)
        self.assertEqual(self.check(OSError("refused")), 1)


@unittest.skipUnless(importlib.util.find_spec("mlflow"),
                     "needs MLflow; see the top of this file")
class MlflowTest(unittest.TestCase):
    def test_only_read_tools_remain(self):
        import mlflow_readonly
        names = {tool.name for tool in
                 asyncio.run(mlflow_readonly.build().list_tools())}
        self.assertEqual(names, mlflow_readonly.READ_TOOLS)

    def test_allowlist_has_no_write_tools(self):
        import mlflow_readonly
        for name in mlflow_readonly.READ_TOOLS:
            self.assertIsNone(_WRITE_VERB.match(name), name)


# Services that run an upstream image and publish a port.
_UPSTREAM = (
    "grafana-mcp",
    "k8s-mcp",
    "minio-mcp",
    "drawio-mcp",
    "gitlab-mcp",
    "jenkins-mcp",
    "nextcloud-mcp",
    "browser-gateway",
)


class ComposeTest(unittest.TestCase):
    """The MCP services as docker-compose.yml sets them."""

    def test_host_network_ones_bind_the_docker_bridge(self):
        for name in ("ops-mcp", "slurm-mcp"):
            with self.subTest(name=name):
                lines = _service(name)
                self.assertIn("network_mode: host", lines)
                self.assertIn("- BIND=172.17.0.1", lines)
                self.assertIn("read_only: true", lines)
                self.assertNotIn("ports:", lines)

    def test_gateway_runs_its_healthcheck(self):
        self.assertIn('test: ["CMD", "python3", "/app/healthcheck.py"]',
                      _service("ops-mcp"))

    def test_published_ports_are_loopback_only(self):
        for name in _UPSTREAM:
            lines = _service(name)
            ports = [line for line in lines
                     if re.match(r'- "[\d.:]+:\d+"$', line)]
            with self.subTest(name=name):
                self.assertTrue(ports)
                for port in ports:
                    self.assertTrue(port.startswith('- "127.0.0.1:'), port)

    def test_images_are_pinned_by_digest(self):
        for name in _UPSTREAM:
            image = next(line for line in _service(name)
                         if line.startswith("image:"))
            with self.subTest(name=name):
                self.assertRegex(image, r'@sha256:[0-9a-f]{64}"?$')

    def test_gitlab_takes_the_clients_token_and_fixes_its_tools(self):
        lines = _service("gitlab-mcp")
        self.assertIn("- REMOTE_AUTHORIZATION=true", lines)
        toolsets = next(line for line in lines
                        if "GITLAB_TOOLSETS=" in line)
        self.assertNotRegex(toolsets, r"[=,](api|all)\b")
        self.assertIn("- GITLAB_DENIED_TOOLS_REGEX=^discover_tools$$", lines)

    def test_nextcloud_cannot_delete_or_share(self):
        lines = _service("nextcloud-mcp")
        self.assertIn("- MCP_DEPLOYMENT_MODE=multi_user_basic", lines)
        self.assertEqual(
            re.findall(r'"--enable-app", "(\w+)"', " ".join(lines)),
            ["calendar", "contacts", "notes", "webdav"])
        disabled = next(line for line in lines
                        if "MCP_DISABLED_TOOLS=" in line)
        self.assertEqual(set(re.findall(r"nc_\w+", disabled)), {
            "nc_calendar_delete_event",
            "nc_calendar_delete_todo",
            "nc_calendar_bulk_operations",
            "nc_calendar_manage_calendar",
            "nc_contacts_delete_contact",
            "nc_contacts_delete_addressbook",
            "nc_notes_delete_note",
            "nc_webdav_delete_resource",
            "nc_webdav_move_resource",
            "nc_webdav_copy_resource",
        })

    def test_jenkins_starts_through_its_launcher(self):
        lines = _service("jenkins-mcp")
        self.assertIn('entrypoint: ["python", "/launch.py"]', lines)
        self.assertIn("- ./jenkins-mcp/launch.py:/launch.py:ro", lines)

    def test_grafana_is_read_write(self):
        grafana = " ".join(_service("grafana-mcp"))
        self.assertNotIn("--disable-write", grafana)

    def test_write_switches_stay_off(self):
        minio = " ".join(_service("minio-mcp"))
        self.assertNotRegex(minio, r"--allow-(write|delete|admin)")
        policy = json.loads((_HERE / "minio-readonly.json").read_text())
        for statement in policy["Statement"]:
            self.assertEqual(statement["Effect"], "Allow")
            for action in statement["Action"]:
                self.assertRegex(action, r"^s3:(Get|List)", action)
        toml = (_HERE / "kubernetes.toml").read_text()
        self.assertRegex(toml, r"(?m)^read_only = true$")
        # Tools the ServiceAccount cannot serve stay off (no Secrets, no
        # nodes/proxy), rather than the account gaining those rights.
        self.assertRegex(toml, r'(?m)^toolsets = \["core"\]$')
        self.assertRegex(toml, r'(?m)^disabled_tools = \["nodes_log", '
                               r'"nodes_stats_summary"\]$')


if __name__ == "__main__":
    unittest.main()
