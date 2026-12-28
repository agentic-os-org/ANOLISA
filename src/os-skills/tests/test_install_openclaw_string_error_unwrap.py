# SPDX-License-Identifier: Apache-2.0
"""Regression tests for string error fields in install_openclaw.extract_error_message."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"


class TestStringErrorUnwrap(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location("install_openclaw_err_str", SCRIPT)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_extract_error_message_unwraps_string_error(self) -> None:
        self.assertEqual(
            self.mod.extract_error_message('{"error": "  model not found  "}'),
            "model not found",
        )
        self.assertEqual(
            self.mod._explicit_model_error('{"error": "model not found"}'),
            "model not found",
        )


if __name__ == "__main__":
    unittest.main()
