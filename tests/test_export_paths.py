"""Tests for export and import path validation."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from stealth_browser_mcp import export_path_security as security
from stealth_browser_mcp import paths
from stealth_browser_mcp.debug_logger import DebugLogger

JSON = (".json",)


class ExportPathTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.root = self.base / "data" / "exports"
        environment = mock.patch.dict(os.environ, {paths.DATA_DIR_ENV: str(self.base / "data")})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(security.EXPORT_ALLOWED_DIRS_ENV, None)

    def test_relative_path_uses_the_exports_folder(self):
        path = security.resolve_export_path("run/log.json", JSON)
        self.assertEqual(path, self.root / "run" / "log.json")
        self.assertTrue(path.parent.is_dir())

    def test_paths_outside_the_roots_are_rejected_without_side_effects(self):
        outside = self.base / "outside" / "log.json"
        sibling = self.base / "data" / "exports-other" / "log.json"
        for value in (str(outside), str(sibling), "../log.json", "~/log.json", "", "  "):
            with self.subTest(value=value), self.assertRaises(ValueError):
                security.resolve_export_path(value, JSON)
        self.assertEqual(list(self.base.iterdir()), [])

    def test_network_path_is_rejected_before_it_is_resolved(self):
        resolved = []
        original = Path.resolve

        def record(path, strict=False):
            resolved.append(str(path))
            return original(path, strict=strict)

        with mock.patch.object(Path, "resolve", record), self.assertRaises(ValueError):
            security.resolve_export_path("//attacker.example/share/log.json", JSON)
        self.assertFalse([path for path in resolved if "attacker" in path])

    def test_symlink_out_of_the_root_is_rejected(self):
        self.root.mkdir(parents=True)
        try:
            (self.root / "link").symlink_to(self.base, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks are not available")
        with self.assertRaises(ValueError):
            security.resolve_export_path("link/log.json", JSON)

    def test_existing_files_and_other_extensions_are_rejected(self):
        self.root.mkdir(parents=True)
        (self.root / "log.json").write_text("keep")
        for value in ("log.json", "log.txt", "log"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                security.resolve_export_path(value, JSON)
        self.assertEqual((self.root / "log.json").read_text(), "keep")

    def test_configured_directories_replace_the_default(self):
        first, second = self.base / "first", self.base / "second"
        configured = os.pathsep.join([str(first), str(second)])
        with mock.patch.dict(os.environ, {security.EXPORT_ALLOWED_DIRS_ENV: configured}):
            self.assertEqual(security.resolve_export_path("a.json", JSON), first / "a.json")
            self.assertEqual(
                security.resolve_export_path(str(second / "b.json"), JSON), second / "b.json"
            )
            with self.assertRaises(ValueError):
                security.resolve_export_path(str(self.root / "c.json"), JSON)

    def test_import_reads_only_existing_files_in_the_roots(self):
        self.root.mkdir(parents=True)
        (self.root / "log.json").write_text("{}")
        outside = self.base / "outside.json"
        outside.write_text("{}")
        self.assertEqual(security.resolve_import_path("log.json", JSON), self.root / "log.json")
        for value in ("missing.json", str(outside)):
            with self.subTest(value=value), self.assertRaises(ValueError):
                security.resolve_import_path(value, JSON)

    def test_debug_log_format_change_keeps_directory_and_existing_file(self):
        folder = self.base / "logs.json.d"
        folder.mkdir()
        for export_format, suffix in (("pickle", ".pkl"), ("gzip-pickle", ".pkl.gz")):
            with self.subTest(format=export_format):
                target = folder / f"log{suffix}"
                arguments = {"filepath": str(folder / "log.json"), "format": export_format}
                self.assertEqual(DebugLogger().export_to_file_paginated(**arguments), str(target))
                saved = target.read_bytes()
                with self.assertRaises(FileExistsError):
                    DebugLogger().export_to_file_paginated(**arguments)
                self.assertEqual(target.read_bytes(), saved)


if __name__ == "__main__":
    unittest.main()
