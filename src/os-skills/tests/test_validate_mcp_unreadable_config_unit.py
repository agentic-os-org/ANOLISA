#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""_merge_locked must not treat an unreadable config as an empty one."""
from __future__ import annotations

import errno
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"


def load_module():
    spec = importlib.util.spec_from_file_location("validate_mcp_unreadable", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class UnreadableConfigTests(unittest.TestCase):
    def setUp(self):
        self.module = load_module()
        self.payload = {"mcpServers": {"added": {"command": "uvx"}}}

    def test_permission_error_on_stat_refuses_to_merge(self):
        error = PermissionError(errno.EACCES, "Permission denied")
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "settings.json")
            with mock.patch.object(self.module.os, "stat", side_effect=error):
                with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as raised:
                        self.module._merge_locked(self.payload, target, target)
            self.assertFalse(os.path.exists(target))
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("ERROR: Cannot read", stderr.getvalue())
        self.assertIn("Permission denied", stderr.getvalue())

    def test_missing_config_still_starts_from_empty(self):
        error = FileNotFoundError(errno.ENOENT, "No such file")
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "settings.json")
            with mock.patch.object(self.module.os, "stat", side_effect=error):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    merged = self.module._merge_locked(self.payload, target, target)
            self.assertEqual(list(merged["mcpServers"]), ["added"])
            saved = json.loads(Path(target).read_text(encoding="utf-8"))
            self.assertEqual(list(saved["mcpServers"]), ["added"])

    def test_missing_parent_is_treated_as_missing_not_unreadable(self):
        error = NotADirectoryError(errno.ENOTDIR, "Not a directory")
        stderr = io.StringIO()
        with mock.patch.object(self.module.os, "stat", side_effect=error):
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                with tempfile.TemporaryDirectory() as tmp:
                    target = os.path.join(tmp, "settings.json")
                    merged = self.module._merge_locked(self.payload, target, target)
        self.assertEqual(list(merged["mcpServers"]), ["added"])
        self.assertNotIn("Cannot read", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
