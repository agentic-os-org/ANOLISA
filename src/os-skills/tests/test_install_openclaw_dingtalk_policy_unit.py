#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Unit coverage for validate_dingtalk_policy()."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("install_openclaw_dingtalk_unit", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ValidateDingTalkPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_module()

    def _rejects(self, value: object, flag: str) -> None:
        with self.assertRaises(SystemExit) as raised:
            self.module.validate_dingtalk_policy(value, flag)
        self.assertIn(flag, str(raised.exception.code))

    def test_plain_values_are_returned_stripped(self) -> None:
        for value, expected in (("open", "open"), ("  markdown  ", "markdown"), ("text", "text")):
            with self.subTest(value=value):
                self.assertEqual(
                    self.module.validate_dingtalk_policy(value, "--dingtalk-message-type"), expected
                )

    def test_empty_whitespace_and_control_values_are_rejected(self) -> None:
        for value in (
            "",
            "   ",
            "\t",
            "mark\x00down",
            "a\x1fb",
            "x\x7f",
            "open allowlist",
            "mark down",
            "open\tallowlist",
            "open\u00a0allowlist",
        ):
            with self.subTest(value=value):
                self._rejects(value, "--dingtalk-dm-policy")

    def test_non_string_values_are_rejected(self) -> None:
        for value in (None, 1, ["open"]):
            with self.subTest(value=value):
                self._rejects(value, "--dingtalk-group-policy")


if __name__ == "__main__":
    unittest.main()
