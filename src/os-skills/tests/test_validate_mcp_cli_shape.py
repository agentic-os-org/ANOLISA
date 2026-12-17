"""Exercise the public argument dispatcher without opening a configuration."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "ai/setup-mcp/scripts/validate_mcp.py"
INPUT = '{"mcpServers":{"example":{"command":"placeholder","args":[]}}}'
TARGET = "example-settings.json"


class ValidateMcpCliShapeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("validate_mcp_cli_shape", SCRIPT)
        cls.mcp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mcp)

    def dispatch(self, *args):
        stdout = io.StringIO()
        with (
            mock.patch.object(sys, "argv", [SCRIPT.name, *args]),
            mock.patch.object(self.mcp, "check") as check,
            mock.patch.object(self.mcp, "merge") as merge,
            contextlib.redirect_stdout(stdout),
        ):
            code = 0
            try:
                self.mcp.main()
            except SystemExit as exc:
                code = exc.code
        return code, check, merge, stdout.getvalue()

    def test_check_extra_positional_token_does_not_dispatch(self):
        rc, check, merge, out = self.dispatch("--check", TARGET, "extra")
        self.assertEqual((rc, check.call_count, merge.call_count), (1, 0, 0))
        self.assertIn("Usage:", out)

    def test_merge_extra_positional_token_does_not_dispatch(self):
        rc, check, merge, out = self.dispatch(INPUT, "--merge", TARGET, "extra")
        self.assertEqual((rc, check.call_count, merge.call_count), (1, 0, 0))
        self.assertIn("Usage:", out)

    def test_documented_check_shape_still_dispatches(self):
        rc, check, merge, out = self.dispatch("--check", TARGET)
        self.assertEqual((rc, out), (0, ""))
        check.assert_called_once_with(TARGET)
        merge.assert_not_called()

    def test_documented_merge_shape_still_dispatches(self):
        rc, check, merge, out = self.dispatch(INPUT, "--merge", TARGET)
        self.assertEqual((rc, out), (0, ""))
        merge.assert_called_once_with(INPUT, TARGET)
        check.assert_not_called()

    def test_no_arguments_returns_usage_without_dispatching(self):
        rc, check, merge, out = self.dispatch()
        self.assertEqual((rc, check.call_count, merge.call_count), (1, 0, 0))
        self.assertIn("Usage:", out)


if __name__ == "__main__":
    unittest.main()
