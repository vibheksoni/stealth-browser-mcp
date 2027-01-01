"""Tests that workflows from 0.3.x keep working for local callers."""

import asyncio
import json
import os
import re
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from stealth_browser_mcp import downloads, file_upload_security, hook_learning_system, local_access, paths, server
from stealth_browser_mcp.browser_args_policy import (
    BrowserArgsPolicyError,
    split_user_data_dir,
    validate_browser_args,
    validate_sandbox,
    validate_user_data_dir,
)
from stealth_browser_mcp.cdp_policy import CdpPolicyError, prepare_cdp_command
from stealth_browser_mcp.dynamic_hook_system import DynamicHook
from stealth_browser_mcp.hook_code import check_hook_code
from stealth_browser_mcp.mcp_sessions import MCPSessionManager, set_current_mcp_session_id
from stealth_browser_mcp.path_policy import (
    JSON_SUFFIXES,
    SCREENSHOT_SUFFIXES,
    PathPolicyError,
    read_managed_text,
    reject_blocked_url,
    write_export,
)
from stealth_browser_mcp.window_mode import resolve_window_mode

PNG = b"\x89PNG\r\n\x1a\n"
NETWORK = b'{"requests": [], "responses": []}'
HOOK_ESCAPES = (
    "().__class__",
    "request['url'].format(request)",
    "import os",
    "(y for y in ()).gi_frame.f_back",
    "f'{request.__class__}'",
    "f'{1!r:{().__class__}}'",
    "print.__globals__",
    "match 1:\n    case str(__class__=x): pass",
    "class A: pass",
    "@print\ndef f(): pass",
    "try:\n    1\nexcept Exception as e:\n    e.__traceback__",
    "def g():\n    yield 1",
    "HookAction.action = 'x'",
    "'{0.__class__}'.format_map(1)",
    "__builtins__['x']",
    "2 ** 9 ** 9",
)


class LocalWorkflowTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.work = self.root / "project"
        self.work.mkdir()
        environment = mock.patch.dict(os.environ, {"STEALTH_BROWSER_MCP_DATA_DIR": str(self.root / "data")})
        environment.start()
        self.addCleanup(environment.stop)
        for name in list(os.environ):
            if name.startswith("STEALTH_") and name != "STEALTH_BROWSER_MCP_DATA_DIR":
                del os.environ[name]
        self.backups = self.root / "data" / "replaced"

    def test_exports_go_to_any_folder_and_reuse_their_name(self):
        for name in ("shot.png", "new/folder/shot.jpg", "shot"):
            target = self.work / name
            for content in (PNG + b"1", PNG + b"2"):
                self.assertEqual(write_export(target, content, SCREENSHOT_SUFFIXES["png"]), target)
                self.assertEqual(target.read_bytes(), content)
        self.assertFalse(self.backups.exists())

    def test_relative_exports_start_at_the_working_directory(self):
        previous = os.getcwd()
        os.chdir(self.work)
        try:
            write_export("net.json", NETWORK, JSON_SUFFIXES)
            self.assertEqual(json.loads(read_managed_text("net.json")), json.loads(NETWORK))
        finally:
            os.chdir(previous)
        self.assertTrue((self.work / "net.json").is_file())

    def test_replaced_image_is_backed_up(self):
        photo = self.work / "latest.png"
        photo.write_bytes(PNG + b"photo")
        write_export(photo, PNG + b"new", SCREENSHOT_SUFFIXES["png"])
        self.assertEqual(photo.read_bytes(), PNG + b"new")
        self.assertEqual([item.read_bytes() for item in self.backups.iterdir()], [PNG + b"photo"])

    def test_edited_export_is_backed_up(self):
        target = write_export(self.work / "net.json", NETWORK, JSON_SUFFIXES)
        target.write_bytes(b'{"requests": [1], "responses": []}')
        write_export(target, NETWORK, JSON_SUFFIXES)
        self.assertEqual(len(list(self.backups.iterdir())), 1)

    def test_other_files_are_never_overwritten(self):
        for name, content in (
            ("package.json", b'{"name": "app"}'),
            ("notes.txt", b"notes"),
            ("fake.png", b"not an image"),
            ("main.py", b"code"),
        ):
            target = self.work / name
            target.write_bytes(content)
            for suffixes, data in ((JSON_SUFFIXES, NETWORK), (SCREENSHOT_SUFFIXES["png"], PNG)):
                with self.subTest(name=name, suffixes=suffixes), self.assertRaises(PathPolicyError):
                    write_export(target, data, suffixes)
            self.assertEqual(target.read_bytes(), content)

    def test_startup_and_program_files_cannot_be_created(self):
        for name in (".bashrc", "run.bat", "run.ps1", "a.py", "authorized_keys", "x.lnk", ".hidden.json"):
            with self.subTest(name=name), self.assertRaises(PathPolicyError):
                write_export(self.work / name, NETWORK, JSON_SUFFIXES)
        for path in ("//host.example/share/x.json", "\\\\host.example\\share\\x.json"):
            with self.subTest(path=path), self.assertRaises(PathPolicyError):
                write_export(path, NETWORK, JSON_SUFFIXES)
        with self.assertRaises(PathPolicyError):
            read_managed_text(self.work / "id_rsa")

    def test_local_pages_open_and_private_files_do_not(self):
        for url in (
            "file:///C:/site/index.html",
            "file:///home/me/site/a%20b.HTM?x=1#top",
            "file://localhost/site/report.pdf",
            "chrome://version",
            "chrome://gpu/",
        ):
            with self.subTest(url=url):
                self.assertEqual(reject_blocked_url(url), url)
        for url in (
            "file:///etc/passwd",
            "file:///C:/Users/me/.ssh/id_rsa",
            "file:///C:/",
            "file:///etc/passwd?a.html",
            "file:///etc/passwd#a.html",
            "file:///C:/secret.txt:a.html",
            "file:///secret.txt%00.html",
            "file://host.example/share/a.html",
            "file:////host.example/share/a.html",
            "file:///%5C%5Chost.example/a.html",
            "view-source:file:///a.html",
            "chrome://settings/passwords",
            "http://169.254.169.254/",
        ):
            with self.subTest(url=url), self.assertRaises(PathPolicyError):
                reject_blocked_url(url)

    def test_profiles_work_in_any_folder_except_the_everyday_one(self):
        profile = self.work / "profile"
        self.assertEqual(validate_user_data_dir(str(profile)), str(profile))
        (profile / "Default").mkdir(parents=True)
        self.assertEqual(validate_user_data_dir(str(profile)), str(profile))
        (self.work / "code.py").write_text("x")
        with self.assertRaisesRegex(BrowserArgsPolicyError, "other files"):
            validate_user_data_dir(str(self.work))
        with mock.patch("stealth_browser_mcp.seed_tools.allowed_seed_source_roots", return_value=[str(profile)]):
            with self.assertRaisesRegex(BrowserArgsPolicyError, "everyday"):
                validate_user_data_dir(str(profile / "Default"))
        arguments = ["--mute-audio", f"--user-data-dir={profile}"]
        self.assertEqual(split_user_data_dir(arguments, None), (["--mute-audio"], str(profile)))

    def test_chrome_flags_work_except_dangerous_ones(self):
        allowed = [
            "--no-sandbox", "--disable-web-security", "--ignore-certificate-errors", "--proxy-server=127.0.0.1:1",
            "--disable-blink-features=AutomationControlled", "--load-extension=C:/ext", "--app=https://example.com",
        ]
        self.assertEqual(validate_browser_args(allowed), allowed)
        self.assertFalse(validate_sandbox(False))
        for flag in (
            "--renderer-cmd-prefix=calc", "--UTILITY-CMD-PREFIX=calc", "--gpu-launcher=calc",
            "--ppapi-plugin-launcher=calc", "--browser-subprocess-path=calc", "--remote-debugging-port=1",
            "--log-net-log=x", "--print-to-pdf=x", "--load-extension=//host.example/x", "--type=renderer",
        ):
            with self.subTest(flag=flag), self.assertRaises(BrowserArgsPolicyError):
                validate_browser_args([flag])
        with self.assertRaises(ValueError):
            validate_browser_args(["--app=file:///etc/passwd"])

    def test_page_and_runtime_commands_work(self):
        for command in ("page.printToPDF", "setBypassCSP", "Page.setDocumentContent", "evaluate"):
            prepare_cdp_command(command, {})
        for command, params in (
            ("Page.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(self.work)}),
            ("Browser.setDownloadBehavior", {"behavior": "allow"}),
            ("DOM.setFileInputFiles", {"files": ["/etc/passwd"]}),
            ("Page.navigate", {"url": "file:///etc/passwd"}),
        ):
            with self.subTest(command=command), self.assertRaises(CdpPolicyError):
                prepare_cdp_command(command, params)

    def test_documented_hooks_work_and_escapes_do_not(self):
        source = Path(hook_learning_system.__file__).read_text(encoding="utf-8")
        examples = re.findall(r"(?:'''|\"\"\")(\s*def process_request.*?)(?:'''|\"\"\")", source, re.S)
        self.assertGreaterEqual(len(examples), 13)
        for code in examples:
            DynamicHook("1", "example", {}, textwrap.dedent(code))
        for code in HOOK_ESCAPES:
            with self.subTest(code=code), self.assertRaises(ValueError):
                check_hook_code(code)

    def test_windows_are_visible_by_default(self):
        self.assertEqual(resolve_window_mode(None, False, env={}), "normal")

    def test_downloads_use_the_normal_folder_and_ignore_older_files(self):
        folder = self.root / "Downloads"
        folder.mkdir()
        (folder / "old.txt").write_text("old")
        os.utime(folder / "old.txt", (1, 1))
        profile = self.root / "profile"
        (profile / "Default").mkdir(parents=True)
        (profile / "Default" / "Preferences").write_text(json.dumps({"download": {"default_directory": str(folder)}}))
        self.assertEqual(downloads.get_session_download_dir("i", profile), folder)
        manager = downloads.DownloadManager()
        manager.set_download_dir("i", folder)
        manager._started["i"] = 100.0
        with mock.patch.object(downloads, "download_manager", manager):
            with self.assertRaises(TimeoutError):
                asyncio.run(downloads.wait_for_download("i", timeout=0.1))
            (folder / "new.txt").write_text("new")
            result = asyncio.run(downloads.wait_for_download("i", timeout=1))
        self.assertEqual(result["filename"], "new.txt")

    def test_uploads_from_a_checkout_use_the_repository(self):
        os.environ.pop(file_upload_security.FILE_UPLOAD_ALLOWED_DIRS_ENV, None)
        self.assertEqual(file_upload_security.get_allowed_upload_roots(), [paths.source_checkout_root()])

    def test_browsers_survive_a_client_reconnect(self):
        manager = MCPSessionManager(browser_manager=mock.Mock(close_instance=mock.AsyncMock()))
        manager.register_session("first", "browser")
        self.assertTrue(manager.is_instance_accessible("second", "browser"))
        manager._last_seen["first"] = 0.0
        asyncio.run(manager.expire_stale_sessions(now=10000.0))
        manager._browser_manager.close_instance.assert_not_called()
        self.assertTrue(manager.is_instance_accessible("second", "browser"))

    def test_exposed_servers_and_strict_mode_keep_the_tight_rules(self):
        target = self.work / "x.json"
        for switch in (
            mock.patch.dict(local_access._state, {"exposed": True}),
            mock.patch.dict(os.environ, {"STEALTH_STRICT": "1"}),
            mock.patch.object(local_access, "request_appears_proxied", return_value=True),
        ):
            with switch, set_current_mcp_session_id("session"):
                self.assertFalse(local_access.is_local_caller())
                with self.assertRaises(PathPolicyError):
                    write_export(target, NETWORK, JSON_SUFFIXES)
                with self.assertRaises(BrowserArgsPolicyError):
                    validate_browser_args(["--no-sandbox"])
                with self.assertRaises(BrowserArgsPolicyError):
                    validate_user_data_dir(str(self.work / "profile"))
                with self.assertRaises(PathPolicyError):
                    reject_blocked_url("file:///C:/site/index.html")
                self.assertFalse(server.hook_functions_allowed())


if __name__ == "__main__":
    unittest.main()
