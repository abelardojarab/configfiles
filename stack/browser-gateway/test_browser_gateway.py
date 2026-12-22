"""Tests for browser-gateway: Squid's rules, and compose guards.

Runs squid.conf in the compose file's Squid image; needs Docker, PyYAML
and the internet. From stack/browser-gateway:
  python3 -m unittest test_browser_gateway
"""
import http.client
import subprocess
import time
import unittest
from pathlib import Path

import yaml

_HERE = Path(__file__).resolve().parent
_HOME = "jaraberrocal.readmyblog.org"
# A name of the home site at a public address that is not the host's, as
# after a change of address.
_MOVED = f"moved.{_HOME}"
# Answers every request as playwright-mcp would be asked to.
_STAND_IN = ("require('http').createServer((request, reply) =>"
             " reply.end('stand-in')).listen(8931,"
             " () => console.log('ready'))")


def _compose():
    text = (_HERE.parent / "docker-compose.yml").read_text(encoding="utf-8")
    return yaml.safe_load(text)


def _docker(*args):
    return subprocess.run(["docker", *args], check=True, timeout=60,
                          capture_output=True, text=True).stdout.strip()


class RulesTest(unittest.TestCase):
    """Asks a throwaway gateway for pages, as the browser would."""

    page = b""  # the start of the last page ask() got

    @classmethod
    def setUpClass(cls):
        cls.containers = []
        try:
            cls.start()
        except BaseException:
            cls.tearDownClass()  # unittest skips it when setUpClass fails
            raise

    @classmethod
    def tearDownClass(cls):
        for container in cls.containers:
            _docker("rm", "-f", "-v", container)

    @classmethod
    def start(cls):
        """Starts the stand-in and the gateway and sets name and ports.

        ports maps a container port to its host port. Raises TimeoutError
        when Squid does not start, CalledProcessError when Docker fails.
        """
        services = _compose()["services"]
        service = services["browser-gateway"]
        dns = [f"--dns={server}" for server in service["dns"]]
        stand_in = _docker(
            "run", "-d", "--entrypoint", "node",
            services["playwright-mcp"]["image"], "-e", _STAND_IN)
        cls.containers.append(stand_in)
        cls.wait_for_log("ready", 1, stand_in)
        address = _docker("inspect", "-f", "{{.NetworkSettings.IPAddress}}",
                          stand_in)
        cls.name = _docker(
            "run", "-d", "--user", service["user"], *dns,
            "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--tmpfs", "/tmp:exec",  # exec for the stubs of refresh
            f"--add-host={_MOVED}:1.1.1.1",
            f"--add-host=playwright-mcp:{address}",
            "-p", "127.0.0.1::3128", "-p", "127.0.0.1::8931",
            "-v", f"{_HERE}/squid.conf:/etc/squid/squid.conf:ro",
            "-v", f"{_HERE}/refresh-home.sh:/refresh-home.sh:ro",
            "--entrypoint", service["entrypoint"][0], service["image"],
            *service["entrypoint"][1:])
        cls.containers.append(cls.name)
        cls.ports = {
            port: int(_docker("port", cls.name, port).rsplit(":", 1)[1])
            for port in ("3128", "8931")}
        cls.wait_for_log("Accepting HTTP Socket", 1, cls.name)

    @classmethod
    def wait_for_log(cls, text, count, container):
        """Returns once the container's log holds text count times.

        Raises TimeoutError when it does not within 15 seconds, and
        CalledProcessError when Docker fails.
        """
        deadline = time.monotonic() + 15
        while cls.log(container).count(text) < count:
            if time.monotonic() > deadline:
                raise TimeoutError(f"{container} did not log {text!r}")
            time.sleep(0.2)

    @classmethod
    def log(cls, container):
        return subprocess.run(
            ["docker", "logs", container], check=True, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout

    def ask(self, target, method="GET", port="3128", headers=None):
        """Returns (status, Squid's error name or None) for a request.

        Sets self.page. Raises OSError or HTTPException when the gateway
        does not answer.
        """
        conn = http.client.HTTPConnection("127.0.0.1", self.ports[port],
                                          timeout=30)
        self.addCleanup(conn.close)
        conn.request(method, target, headers=headers or {})
        reply = conn.getresponse()
        error = reply.getheader("X-Squid-Error")
        self.page = b"" if method == "CONNECT" else reply.read(200)
        return reply.status, error and error.split()[0]

    def test_refuses_private_and_reserved_ranges(self):
        for host in ("0.0.0.1", "10.0.0.1", "100.64.0.1", "127.0.0.1",
                     "169.254.169.254", "172.31.0.1", "192.0.0.1",
                     "192.168.3.2", "198.19.0.1", "224.0.0.1",
                     "255.255.255.255", "[::]", "[::1]", "[64:ff9b::1]",
                     "[fd00::1]", "[fe80::1]", "[ff02::1]",
                     "[::ffff:192.168.3.2]"):
            with self.subTest(host=host):
                self.assertEqual(self.ask(f"http://{host}/"),
                                 (403, "ERR_ACCESS_DENIED"))

    def test_refuses_a_public_name_with_a_private_address(self):
        self.assertEqual(self.ask("http://10.0.0.1.nip.io/"),
                         (403, "ERR_ACCESS_DENIED"))

    def test_refuses_the_home_site_by_name_and_by_address(self):
        address = _docker("exec", self.name, "getent", "ahostsv4",
                          _HOME).split()[0]
        self.assertFalse(address.startswith("127."), address)
        for host in (_HOME, _MOVED, address):
            with self.subTest(host=host):
                self.assertEqual(self.ask(f"http://{host}/"),
                                 (403, "ERR_ACCESS_DENIED"))

    def test_lets_out_web_ports_only(self):
        self.assertEqual(self.ask("http://example.com/"), (200, None))
        self.assertEqual(self.ask("example.com:443", "CONNECT")[0], 200)
        for target, method in (("http://example.com:8080/", "GET"),
                               ("example.com:22", "CONNECT"),
                               ("example.com:80", "CONNECT")):
            with self.subTest(target=target):
                self.assertEqual(self.ask(target, method),
                                 (403, "ERR_ACCESS_DENIED"))

    def test_passes_mcp_clients_to_playwright_whatever_host_they_name(self):
        for host in ("browser-gateway:8931", "example.com"):
            with self.subTest(host=host):
                self.assertEqual(
                    self.ask("/mcp", port="8931", headers={"Host": host}),
                    (200, None))
                self.assertEqual(self.page, b"stand-in")

    def test_refuses_tunnels_through_the_clients_port(self):
        # Code in playwright-mcp can reach this port as well.
        for target in ("127.0.0.1:22", "192.168.3.2:22", "example.com:443"):
            with self.subTest(target=target):
                self.assertEqual(self.ask(target, "CONNECT", port="8931"),
                                 (405, "ERR_UNSUP_REQ"))

    def test_refuses_squids_status_pages(self):
        path = "/squid-internal-mgr/info"
        for port, target in (("8931", path), ("3128", f"http://1.1.1.1{path}"),
                             ("3128", "cache_object://1.1.1.1:80/info")):
            with self.subTest(port=port, target=target):
                self.assertEqual(self.ask(target, port=port),
                                 (403, "ERR_ACCESS_DENIED"))

    def test_never_passes_the_browser_to_playwright(self):
        self.assertEqual(self.ask("http://example.com/"), (200, None))
        self.assertNotEqual(self.page, b"stand-in")

    def test_never_falls_back_to_playwright_for_the_browser(self):
        # Squid tries a peer when it finds no address for the host.
        self.assertEqual(self.ask("http://nonexistent.invalid/"),
                         (503, "ERR_DNS_FAIL"))

    def refresh(self, seen, **stubs):
        """Runs refresh-home.sh after it saw the address seen.

        Each stub is a command's name and the shell line it runs instead.
        Returns the address the script keeps. Raises CalledProcessError
        when the script or Docker fails.
        """
        script = [f"echo {seen} > /tmp/home-address", "mkdir -p /tmp/stubs",
                  "rm -f /tmp/stubs/*"]
        for name, line in stubs.items():
            script.append(f"echo '#!/bin/sh\n{line}' > /tmp/stubs/{name}")
            script.append(f"chmod +x /tmp/stubs/{name}")
        script.append("PATH=/tmp/stubs:$PATH /refresh-home.sh")
        script.append("cat /tmp/home-address")
        return _docker("exec", self.name, "sh", "-ec", "\n".join(script))

    def test_squid_reads_a_changed_address_and_goes_on(self):
        ready = self.log(self.name).count("Accepting HTTP Socket")
        found = _docker("exec", self.name, "getent", "ahosts", _HOME)
        addresses = sorted({line.split()[0] for line in found.splitlines()})
        self.assertTrue(addresses)
        self.assertEqual(self.refresh("192.0.2.1"), "\n".join(addresses))
        self.wait_for_log("Reconfiguring Squid Cache", 1, self.name)
        self.wait_for_log("Accepting HTTP Socket", ready + 1, self.name)
        self.assertEqual(self.ask("http://example.com/"), (200, None))

    def test_leaves_squid_alone_without_a_new_address(self):
        # The squid stub fails, and so would the script if it called it.
        for case, answer in (("same", "echo 192.0.2.1 STREAM"),
                             ("none", "exit 2")):
            with self.subTest(case=case):
                self.assertEqual(
                    self.refresh("192.0.2.1", getent=answer, squid="exit 1"),
                    "192.0.2.1")

    def test_keeps_the_old_address_when_squid_cannot_read_the_new(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.refresh("192.0.2.1", getent="echo 192.0.2.2 STREAM",
                         squid="exit 1")
        self.assertEqual(
            _docker("exec", self.name, "cat", "/tmp/home-address"),
            "192.0.2.1")


class ComposeTest(unittest.TestCase):
    """Guards how the two services are wired together and pinned."""

    def test_playwright_reaches_only_the_gateway(self):
        compose = _compose()
        service = compose["services"]["playwright-mcp"]
        self.assertEqual(service["networks"], ["browser"])
        for key in ("ports", "volumes", "network_mode", "extra_hosts"):
            self.assertNotIn(key, service)
        members = [name for name, other in compose["services"].items()
                   if "browser" in (other.get("networks") or [])]
        self.assertEqual(sorted(members),
                         ["browser-gateway", "playwright-mcp"])
        network = compose["networks"]["browser"]
        self.assertIs(network["internal"], True)
        self.assertEqual(network["driver_opts"], {
            "com.docker.network.bridge.gateway_mode_ipv4": "isolated"})

    def test_the_gateway_follows_the_home_address(self):
        service = _compose()["services"]["browser-gateway"]
        self.assertEqual(service["healthcheck"]["test"],
                         ["CMD", "/refresh-home.sh"])
        self.assertEqual(sorted(service["volumes"]), [
            "./browser-gateway/refresh-home.sh:/refresh-home.sh:ro",
            "./browser-gateway/squid.conf:/etc/squid/squid.conf:ro"])

    def test_playwrights_image_is_pinned_by_digest(self):
        self.assertRegex(_compose()["services"]["playwright-mcp"]["image"],
                         r"@sha256:[0-9a-f]{64}$")

    def test_the_gateway_passes_clients_to_playwrights_port(self):
        command = _compose()["services"]["playwright-mcp"]["command"]
        port = command[command.index("--port") + 1]
        self.assertIn(f"\ncache_peer playwright-mcp parent {port} 0 ",
                      (_HERE / "squid.conf").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
