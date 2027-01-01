# SPDX-License-Identifier: Apache-2.0
"""Offline coverage for styled OpenClaw embedded-fallback notices."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"


def _load_installer():
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("install_openclaw_styled_fallback", SCRIPT)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot load installer from {SCRIPT}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = previous


class StyledFallbackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_installer()

    def smoke(self, stdout: str = "hello\n", stderr: str = "", returncode: int = 0) -> bool:
        result = subprocess.CompletedProcess(
            ["openclaw", "agent", "--message", "hello"],
            returncode,
            stdout=stdout,
            stderr=stderr,
        )
        return self.mod.gateway_smoke_succeeded(result)

    def test_plain_notice_is_blocked(self) -> None:
        self.assertFalse(self.smoke(stderr="EMBEDDED FALLBACK: pairing required"))

    def test_styled_or_wrapped_notice_is_blocked(self) -> None:
        styled = "\x1b[1mEMBEDDED\x1b[0m \x1b[38;5;196mFALLBACK\x1b[0m"
        self.assertFalse(self.smoke(stderr=styled))
        self.assertFalse(self.smoke(stderr="EMBEDDED\nFALLBACK"))

    def test_normal_reply_is_allowed(self) -> None:
        self.assertTrue(self.smoke(stdout="hello\n", stderr="warning: slow response"))

    def test_streams_are_not_joined_into_notice(self) -> None:
        self.assertTrue(self.smoke(stdout="gateway EMBEDDED ", stderr="FALLBACK diagnostics"))

    def test_nonzero_return_code_remains_failure(self) -> None:
        self.assertFalse(self.smoke(stdout="hello", returncode=1))
