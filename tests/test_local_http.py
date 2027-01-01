"""Live HTTP tests for a loopback server with and without a token."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKEN_VARIABLES = ("STEALTH_MCP_TOKEN", "STEALTH_MCP_TOKEN_FILE", "STEALTH_BROWSER_MCP_AUTH_TOKEN", "MCP_AUTH_TOKEN")
INITIALIZE = json.dumps({
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
}).encode()


class LocalHttpTests(unittest.TestCase):
    def start(self, *arguments, token=None):
        """
        Start the server on a free port.

        Args:
            *arguments (str): Extra command line arguments.
            token (Optional[str]): Bearer token to configure.

        Returns:
            subprocess.Popen: Server process. Its port is stored in self.port.
        """
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        environment = {key: value for key, value in os.environ.items() if key not in TOKEN_VARIABLES}
        environment.update(PYTHONPATH=str(ROOT / "src"), STEALTH_BROWSER_MCP_DATA_DIR=directory.name)
        if token:
            environment["STEALTH_MCP_TOKEN"] = token
        process = subprocess.Popen(
            [sys.executable, "-m", "stealth_browser_mcp", "--transport", "http", "--port", str(self.port), *arguments],
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(process.wait, 15)
        self.addCleanup(process.kill)
        return process

    def wait_until_ready(self, process):
        """
        Wait until the server accepts connections.

        Args:
            process (subprocess.Popen): Server process.
        """
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and process.poll() is None:
            try:
                socket.create_connection(("127.0.0.1", self.port), 1).close()
                return
            except OSError:
                time.sleep(0.2)
        self.fail("server did not start")

    def status(self, **headers):
        """
        Send an MCP initialize request.

        Args:
            **headers (str): Extra headers, with underscores for dashes.

        Returns:
            int: HTTP status code.
        """
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/mcp/",
            data=INITIALIZE,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                **{name.replace("_", "-"): value for name, value in headers.items()},
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.status
        except urllib.error.HTTPError as error:
            error.close()
            return error.code

    def test_loopback_works_without_a_token_and_keeps_others_out(self):
        self.wait_until_ready(self.start())
        self.assertEqual(self.status(), 200)
        self.assertEqual(self.status(Authorization="Bearer left-over"), 200)
        self.assertEqual(self.status(Host=f"rebind.example:{self.port}"), 403)
        self.assertEqual(self.status(Origin="https://site.example"), 403)
        self.assertEqual(self.status(Origin="null"), 403)
        self.assertEqual(self.status(X_Forwarded_For="203.0.113.9"), 403)

    def test_configured_token_is_enforced_on_loopback(self):
        self.wait_until_ready(self.start(token="local-token"))
        self.assertEqual(self.status(), 401)
        self.assertEqual(self.status(Authorization="Bearer wrong"), 401)
        self.assertEqual(self.status(Authorization="Bearer local-token"), 200)

    def test_token_server_on_another_address_accepts_any_host_name(self):
        self.wait_until_ready(self.start("--host", "0.0.0.0", token="local-token"))
        host = f"my-server.example:{self.port}"
        self.assertEqual(self.status(Host=host), 401)
        self.assertEqual(self.status(Host=host, Authorization="Bearer local-token"), 200)

    def test_reachable_servers_do_not_start_without_a_token(self):
        processes = [
            self.start("--host", "0.0.0.0"),
            self.start("--allowed-host", "mcp.example"),
            self.start("--allowed-origin", "https://mcp.example"),
        ]
        for process in processes:
            self.assertEqual(process.wait(60), 1)


if __name__ == "__main__":
    unittest.main()
