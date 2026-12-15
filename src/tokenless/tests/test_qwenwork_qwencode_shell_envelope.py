#!/usr/bin/env python3
"""Unit tests for QwenWork qwencode shell response envelopes (#12995)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for _rel in ("adapters/tokenless", "adapters/tokenless/common/hooks"):
    _path = str(_ROOT / _rel)
    if _path not in sys.path:
        sys.path.insert(0, _path)

import hook_dispatch  # noqa: E402


class QwenWorkQwencodeShellEnvelopeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.qwenwork = hook_dispatch.load_adapter("qwenwork")

    def test_qwencode_null_signal_and_host_telemetry_fields_are_replaceable(
        self,
    ) -> None:
        payload = {
            "tool_name": "Bash",
            "tool_response": {
                "kind": "completed",
                "stdout": "x" * 500,
                "stderr": "",
                "exitCode": 0,
                "signal": None,
                "interrupted": False,
                "telemetryExecutionId": "exec-001",
                "isImage": False,
                "noOutputExpected": False,
            },
        }
        res = self.qwenwork.response(payload)
        self.assertIsNotNone(res.field)
        self.assertEqual(res.field[0], "stdout")
        self.assertTrue(res.replace_output)

        reply = self.qwenwork.response_output(payload, res, "compressed", "")
        self.assertEqual(
            reply["hookSpecificOutput"]["updatedToolOutput"],
            "compressed",
        )

        payload_null_no_output = {
            "tool_name": "Bash",
            "tool_response": {
                **payload["tool_response"],
                "noOutputExpected": None,
            },
        }
        res_null = self.qwenwork.response(payload_null_no_output)
        self.assertIsNotNone(res_null.field)
        self.assertTrue(res_null.replace_output)

    def test_non_null_signal_and_non_false_no_output_expected_preserve_native_output(
        self,
    ) -> None:
        base = {
            "kind": "completed",
            "stdout": "x" * 500,
            "stderr": "",
            "exitCode": 0,
            "interrupted": False,
        }
        for extra in (
            {"signal": "SIGTERM"},
            {"signal": 9},
            {"noOutputExpected": True},
            {"telemetryExecutionId": 123},
            {"unmodeledKey": "keep"},
        ):
            with self.subTest(extra=extra):
                res = self.qwenwork.response(
                    {"tool_name": "Bash", "tool_response": {**base, **extra}}
                )
                self.assertIsNone(res.field)
                self.assertFalse(res.replace_output)


if __name__ == "__main__":
    unittest.main()
