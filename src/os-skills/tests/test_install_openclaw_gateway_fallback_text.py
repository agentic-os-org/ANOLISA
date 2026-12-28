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

    def scope_blocked(self, stdout: str = "", stderr: str = "") -> bool:
        result = subprocess.CompletedProcess(
            ["openclaw", "agent", "--message", "hello"], 0, stdout=stdout, stderr=stderr
        )
        return self.mod.gateway_scope_blocked(result)

    def test_styled_or_wrapped_blocked_markers_fail_each_stream(self) -> None:
        markers = (
            "missing scope",
            "pairing required",
            "scope upgrade pending approval",
            "gateway disconnected",
        )
        for marker in markers:
            midpoint = len(marker) // 2
            styled = (
                "\x1b[1m"
                + marker[:midpoint]
                + "\x1b[0m"
                + marker[midpoint:]
            )
            wrapped = marker.replace(" ", "\n")
            for stream in ("stdout", "stderr"):
                with self.subTest(marker=marker, stream=stream, form="styled"):
                    self.assertFalse(self.smoke(**{stream: styled}))
                with self.subTest(marker=marker, stream=stream, form="wrapped"):
                    self.assertFalse(self.smoke(**{stream: wrapped}))

    def test_styled_or_wrapped_scope_markers_request_pairing_reset(self) -> None:
        markers = (
            "missing scope: operator.write",
            "pairing required",
            "scope upgrade pending approval",
        )
        for marker in markers:
            midpoint = len(marker) // 2
            styled = (
                "\x1b[1m"
                + marker[:midpoint]
                + "\x1b[0m"
                + marker[midpoint:]
            )
            wrapped = marker.replace(" ", "\n")
            for stream in ("stdout", "stderr"):
                with self.subTest(marker=marker, stream=stream, form="styled"):
                    self.assertTrue(self.scope_blocked(**{stream: styled}))
                with self.subTest(marker=marker, stream=stream, form="wrapped"):
                    self.assertTrue(self.scope_blocked(**{stream: wrapped}))

    def test_streams_are_not_joined_for_blocked_markers(self) -> None:
        self.assertTrue(self.smoke(stdout="missing ", stderr="scope: operator.write"))
        self.assertTrue(self.smoke(stdout="pairing", stderr="required"))
        self.assertTrue(self.smoke(stdout="gateway ", stderr="disconnected"))
        self.assertFalse(self.scope_blocked(stdout="missing ", stderr="scope: operator.write"))
        self.assertFalse(self.scope_blocked(stdout="pairing", stderr="required"))
