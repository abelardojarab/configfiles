r"""Tests for launch, run in the image (it has mcp_jenkins and fastmcp).

From the repository root, with the jenkins-mcp image of docker-compose.yml:
docker run --rm --network none -v "$PWD/stack/jenkins-mcp:/t:ro" -w /t \
  -e PYTHONDONTWRITEBYTECODE=1 --entrypoint python IMAGE -m unittest
"""
import asyncio
import unittest
from unittest import mock

import fastmcp
from mcp_jenkins import jenkins
from mcp_jenkins import server
from starlette import testclient

import launch


class LaunchTest(unittest.TestCase):

    def test_block_tools_refuses_a_name_the_server_does_not_offer(self):
        with self.assertRaisesRegex(ValueError, "renamed"):
            asyncio.run(launch.block_tools(fastmcp.FastMCP("test"),
                                           {"renamed"}))

    def test_main_applies_every_limit(self):
        with mock.patch.object(launch.mcp_jenkins, "main") as run, \
                mock.patch.object(jenkins.Jenkins, "crumb_header", {}), \
                mock.patch.object(server.JenkinsMCP, "http_app",
                                  server.JenkinsMCP.http_app), \
                mock.patch.object(jenkins.Jenkins, "_job_path",
                                  jenkins.Jenkins._job_path), \
                mock.patch.object(jenkins.Jenkins, "endpoint_url",
                                  jenkins.Jenkins.endpoint_url):
            launch.main()
            client = jenkins.Jenkins(url="http://jenkins.test")
            self.assertEqual(client.endpoint_url("job/a/job/b/config.xml"),
                             "http://jenkins.test/job/a/job/b/config.xml")
            with self.assertRaisesRegex(ValueError, "refused"):
                client.build_item(fullname="../scriptText?script=X",
                                  build_type="build")
            for name, path in (
                    ("a b/m/jdk=17,os=x", "job/a%20b/job/m/jdk=17,os=x"),
                    ("a%2f1%2fexecutor", "job/a%252f1%252fexecutor"),
                    ("a/doDelete?b=c#d", "job/a/doDelete%3Fb=c%23d")):
                self.assertEqual(client._job_path(name), path)
            app = server.mcp.http_app()
        for host, status in (("jenkins-mcp:9887", 200),
                             ("127.0.0.1:18108", 200), ("evil.test", 400)):
            web = testclient.TestClient(app, base_url="http://" + host)
            self.assertEqual(web.get("/healthz").status_code, status)
        run.assert_called_once_with()
        names = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
        self.assertIn("build_item", names)
        self.assertFalse(names & {"run_groovy_script", "set_node_config"})

    def test_check_endpoint_refuses_paths_that_leave_the_job(self):
        for path in ("job/../scriptText", "job/%2e%2e/scriptText",
                     "job/%252e%252e/x", "job/./x", "job/..?x", "job/..#x",
                     "job/..\\x", "computer;a=b/config.xml"):
            with self.subTest(path), self.assertRaises(ValueError):
                launch.check_endpoint(path)

    def test_check_endpoint_accepts_ordinary_names(self):
        launch.check_endpoint("job/a..b/job/v1.2 x/api/json?depth=0")


if __name__ == "__main__":
    unittest.main()
