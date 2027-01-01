"""Tests for navigation, hook condition, asset fetch, and path restrictions."""

import http.server
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests.strict_mode import setUpModule
from stealth_browser_mcp import external_fetch, file_upload_security, path_policy, paths, server
from stealth_browser_mcp.browser_args_policy import BrowserArgsPolicyError, validate_user_data_dir
from stealth_browser_mcp.dynamic_hook_system import DynamicHook, RequestInfo
from stealth_browser_mcp.mcp_sessions import set_current_mcp_session_id
from stealth_browser_mcp.path_policy import PathPolicyError, is_metadata_url, reject_blocked_url

ESCAPE = "[c for c in ().__class__.__base__.__subclasses__() if c.__name__ == 'Popen'][0]('whoami')"
HOOK_CODE = "def process_request(request):\n    return HookAction(action='block')\n"


class NavigationTests(unittest.TestCase):
    def setUp(self):
        environment = mock.patch.dict(os.environ, {})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(path_policy.ALLOW_FILE_URLS_ENV, None)

    def test_normal_and_local_pages_are_allowed(self):
        for url in (
            "https://example.com/a?b=c#d",
            "http://localhost:3000/",
            "http://127.0.0.1:8080/",
            "http://192.168.1.10/",
            "data:text/html,<p>hi</p>",
            "about:blank",
        ):
            with self.subTest(url=url):
                self.assertEqual(reject_blocked_url(url), url)

    def test_local_schemes_are_blocked_in_every_spelling(self):
        for url in (
            "file:///etc/passwd",
            "FILE:///etc/passwd",
            " \x01file:///etc/passwd",
            "fi\tle:///etc/passwd",
            "view-source:file:///etc/passwd",
            "chrome://settings",
            "about:settings",
            "javascript:alert(1)",
            "C:\\Windows\\win.ini",
        ):
            with self.subTest(url=url), self.assertRaises(PathPolicyError):
                reject_blocked_url(url)

    def test_metadata_addresses_are_blocked_in_every_notation(self):
        for host in (
            "169.254.169.254",
            "2852039166",
            "0xa9fea9fe",
            "0251.0376.0251.0376",
            "169.254.43518",
            "[::ffff:169.254.169.254]",
            "[fd00:ec2::254]",
            "metadata.google.internal",
            "metadata.google.internal.",
            "user@169.254.169.254",
        ):
            with self.subTest(host=host):
                self.assertTrue(is_metadata_url(f"http://{host}/latest/meta-data/"))
                with self.assertRaises(PathPolicyError):
                    reject_blocked_url(f"http://{host}/latest/meta-data/")


class HookConditionTests(unittest.TestCase):
    request = {
        "url": "https://x.test/AUTH",
        "method": "POST",
        "headers": {"Content-Type": "application/json"},
        "resource_type": None,
    }

    def evaluate(self, condition):
        hook = DynamicHook("1", "hook", {"custom_condition": condition}, HOOK_CODE)
        request = RequestInfo("1", "i", self.request["url"], self.request["method"], self.request["headers"])
        return hook.matches(request)

    def test_documented_conditions_work(self):
        for condition, expected in (
            ("len(request['headers']) > 10", False),
            ("'json' in request['headers'].get('Content-Type', '')", True),
            ("request['method'] in ['POST', 'PUT']", True),
            ("'auth' in request['url'].lower()", True),
            ("not request['resource_type'] and request['method'] != 'GET'", True),
            ("any(word in request['url'] for word in ['LOGIN', 'AUTH'])", True),
            ("request['url'][:5] == 'https'", True),
            ("request['method'] == 'GET' or request['url'].endswith('AUTH')", True),
        ):
            with self.subTest(condition=condition):
                self.assertEqual(self.evaluate(condition), expected)

    def test_code_is_rejected_when_the_hook_is_created(self):
        for condition in (
            ESCAPE,
            "request.__class__",
            "request['url'].format(request)",
            "__import__('os').system('whoami')",
            "'a' * 10 ** 10",
            "print.__globals__",
            "request['url'].lower.__self__",
            "",
            "x" * 30000,
        ):
            with self.subTest(condition=condition[:40]), self.assertRaises(ValueError):
                DynamicHook("1", "hook", {"custom_condition": condition}, HOOK_CODE)

    def test_failing_condition_does_not_match(self):
        hook = DynamicHook("1", "hook", {"custom_condition": "request['missing'] == 1"}, HOOK_CODE)
        request = RequestInfo("1", "i", "https://x.test/", "GET", {})
        self.assertFalse(hook.matches(request))


class AssetFetchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                redirect = self.path.startswith("/to?")
                self.send_response(302 if redirect else 200)
                if redirect:
                    self.send_header("Location", self.path[4:])
                self.send_header("Content-Type", "text/css")
                self.end_headers()
                self.wfile.write(b"" if redirect else b"a{--x: 1}")

            def log_message(self, *args):
                pass

        cls.servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
        for item in cls.servers:
            threading.Thread(target=item.serve_forever, daemon=True).start()
        cls.page, cls.other = (f"http://127.0.0.1:{item.server_port}" for item in cls.servers)

    @classmethod
    def tearDownClass(cls):
        for item in cls.servers:
            item.shutdown()
            item.server_close()

    def test_page_origin_is_allowed(self):
        asset = external_fetch.fetch_asset(f"{self.page}/a.css", f"{self.page}/index.html")
        self.assertEqual((asset.status, asset.content_type, asset.text), (200, "text/css", "a{--x: 1}"))

    def test_private_addresses_and_redirects_to_them_are_refused(self):
        for url, page in (
            (f"{self.other}/a.css", f"{self.page}/"),
            (f"{self.other}/a.css", "https://example.com/"),
            (f"{self.page}/to?{self.other}/a.css", f"{self.page}/"),
            ("http://169.254.169.254/latest/meta-data/", "https://example.com/"),
            ("file:///etc/passwd", "https://example.com/"),
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                external_fetch.fetch_asset(url, page, timeout=3)

    def test_host_that_changes_to_a_private_address_is_refused(self):
        with mock.patch.object(external_fetch, "_require_public_host"):
            with self.assertRaisesRegex(ValueError, "private or local"):
                external_fetch.fetch_asset(f"{self.other}/a.css", "https://example.com/")


class PathTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name).resolve() / "data"
        environment = mock.patch.dict(os.environ, {"STEALTH_BROWSER_MCP_DATA_DIR": str(self.data)})
        environment.start()
        self.addCleanup(environment.stop)
        for name in (
            "STEALTH_EXPORT_DIRS",
            "STEALTH_MANAGED_PROFILES_ROOT",
            "STEALTH_ALLOW_SEED_REFRESH",
            file_upload_security.FILE_UPLOAD_ALLOWED_DIRS_ENV,
        ):
            os.environ.pop(name, None)

    def test_exports_stay_in_their_folder(self):
        suffixes = path_policy.JSON_SUFFIXES
        self.assertEqual(
            path_policy.resolve_export_path("run/log.json", suffixes), self.data / "exports" / "run" / "log.json"
        )
        for value in (str(self.data / "src" / "x.json"), "../x.json", "x.txt", "~/x.json"):
            with self.subTest(value=value), self.assertRaises(PathPolicyError):
                path_policy.resolve_export_path(value, suffixes)

    def test_existing_export_is_not_replaced(self):
        target = self.data / "exports" / "x.json"
        target.parent.mkdir(parents=True)
        target.write_text("keep")
        with self.assertRaisesRegex(PathPolicyError, "already exists"):
            path_policy.resolve_export_path("x.json", path_policy.JSON_SUFFIXES)
        self.assertEqual(target.read_text(), "keep")

    def test_extra_export_folder_is_readable_only_by_local_callers(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"STEALTH_EXPORT_DIRS": directory}
        ):
            saved = path_policy.write_private_text(Path(directory).resolve() / "x.json", "{}")
            self.assertEqual(path_policy.read_managed_text(saved), "{}")
            with set_current_mcp_session_id("session-B"), self.assertRaises(PathPolicyError):
                path_policy.read_managed_text(saved)

    def test_folder_reached_through_another_name_is_accepted(self):
        self.data.mkdir()
        alias = self.data.parent / "alias"
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(self.data), str(alias))
        else:
            alias.symlink_to(self.data, target_is_directory=True)
        self.addCleanup(alias.rmdir if os.name == "nt" else alias.unlink)
        self.assertEqual(
            path_policy.resolve_export_path(str(alias / "exports" / "x.json"), path_policy.JSON_SUFFIXES),
            self.data / "exports" / "x.json",
        )

    def test_link_out_of_the_exports_folder_is_rejected(self):
        outside = self.data / "outside"
        outside.mkdir(parents=True)
        (self.data / "exports").mkdir()
        link = self.data / "exports" / "link"
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
        self.addCleanup(link.rmdir if os.name == "nt" else link.unlink)
        with self.assertRaises(PathPolicyError):
            path_policy.resolve_export_path(str(link / "x.json"), path_policy.JSON_SUFFIXES)

    def test_network_path_is_rejected_before_it_is_resolved(self):
        resolved = []
        original = Path.resolve

        def record(path, strict=False):
            resolved.append(str(path))
            return original(path, strict=strict)

        network_path = "//attacker.example/share/x.json"
        with mock.patch.object(Path, "resolve", record):
            with self.assertRaises(PathPolicyError):
                path_policy.resolve_export_path(network_path, path_policy.JSON_SUFFIXES)
            with self.assertRaises(BrowserArgsPolicyError):
                validate_user_data_dir(network_path)
            with self.assertRaises(ValueError):
                file_upload_security.validate_upload_paths([network_path])
        self.assertFalse([path for path in resolved if "attacker" in path])

    def test_profiles_and_uploads_use_their_own_folders(self):
        self.assertEqual(validate_user_data_dir("work"), str(self.data / "profiles" / "work"))
        for value in (str(self.data / "seeds" / "a"), "../src"):
            with self.subTest(value=value), self.assertRaises(BrowserArgsPolicyError):
                validate_user_data_dir(value)
        self.assertEqual(file_upload_security.get_allowed_upload_roots(), [paths.source_checkout_root()])

    async def test_copying_a_real_profile_needs_the_flag_in_stdio(self):
        with mock.patch.object(server.seed_tools, "refresh_seed") as refresh:
            result = await server.refresh_seed.fn(name="a", source_browser="chrome")
        self.assertIn("STEALTH_ALLOW_SEED_REFRESH", result["error"])
        refresh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
