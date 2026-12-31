#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the ECS CreateSnapshot response helper."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "system-admin/backup-restore/scripts/ecs_snapshot_id.py"
)


def _load_script():
    spec = importlib.util.spec_from_file_location("ecs_snapshot_id_tested", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class EcsSnapshotIdTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_script()

    def test_valid_response_returns_snapshot_id(self) -> None:
        text = self.module.read_response(io.StringIO('{"SnapshotId":"s-valid"}'))
        response = self.module.parse_response(text)
        self.assertEqual(self.module.extract_snapshot_id(response), "s-valid")

    def test_read_response_accepts_a_utf8_bom(self) -> None:
        text = self.module.read_response(
            io.TextIOWrapper(io.BytesIO(b'\xef\xbb\xbf{"SnapshotId":"s-valid"}'))
        )
        self.assertEqual(text, '{"SnapshotId":"s-valid"}')
        self.assertEqual(
            self.module.extract_snapshot_id(self.module.parse_response(text)),
            "s-valid",
        )

    def test_parse_response_rejects_invalid_or_ambiguous_json(self) -> None:
        for payload in (
            "invalid",
            '{"SnapshotId":"s-one","other":NaN}',
            r'{"SnapshotId":"s-one","\u0053napshotId":"s-two"}',
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.module.parse_response(payload)

    def test_invalid_json_exits_with_diagnostic(self) -> None:
        for payload in (
            "invalid",
            '{"SnapshotId":"s-one","other":NaN}',
            r'{"SnapshotId":"s-one","\u0053napshotId":"s-two"}',
        ):
            with (
                self.subTest(payload=payload),
                mock.patch.object(self.module.sys, "stdin", io.StringIO(payload)),
                self.assertRaises(SystemExit) as raised,
            ):
                self.module.main()
            self.assertEqual(
                raised.exception.code,
                "Cannot read an unambiguous CreateSnapshot response",
            )

    def test_invalid_snapshot_ids_are_rejected(self) -> None:
        for response in (
            None,
            [],
            {},
            {"SnapshotId": None},
            {"SnapshotId": 123},
            {"SnapshotId": " "},
            {"SnapshotId": "d-wrong"},
            {"SnapshotId": "s-"},
            {"SnapshotId": "s-valid\n"},
        ):
            with (
                self.subTest(response=response),
                self.assertRaisesRegex(ValueError, "Missing or invalid SnapshotId"),
            ):
                self.module.extract_snapshot_id(response)

    def test_missing_stdin_exits_with_diagnostic(self) -> None:
        with (
            mock.patch.object(self.module.sys, "stdin", None),
            self.assertRaises(SystemExit) as raised,
        ):
            self.module.main()
        self.assertEqual(
            raised.exception.code, "Cannot read an unambiguous CreateSnapshot response"
        )

    def test_unreadable_stdin_exits_with_diagnostic(self) -> None:
        class Unreadable(io.StringIO):
            def read(self, *args, **kwargs):
                raise OSError("stdin is unreadable")

        with (
            mock.patch.object(self.module.sys, "stdin", Unreadable()),
            self.assertRaises(SystemExit) as raised,
        ):
            self.module.main()
        self.assertEqual(
            raised.exception.code, "Cannot read an unambiguous CreateSnapshot response"
        )

    def test_unreadable_binary_stdin_exits_with_diagnostic(self) -> None:
        class UnreadableBytes:
            def __init__(self) -> None:
                self.buffer = self

            def read(self, *args, **kwargs):
                raise OSError("stdin is unreadable")

        with (
            mock.patch.object(self.module.sys, "stdin", UnreadableBytes()),
            self.assertRaises(SystemExit) as raised,
        ):
            self.module.main()
        self.assertEqual(
            raised.exception.code, "Cannot read an unambiguous CreateSnapshot response"
        )

    def test_valid_response_prints_snapshot_id(self) -> None:
        output = io.StringIO()
        with (
            mock.patch.object(
                self.module.sys, "stdin", io.StringIO('{"SnapshotId": "s-valid"}')
            ),
            contextlib.redirect_stdout(output),
        ):
            self.module.main()
        self.assertEqual(output.getvalue(), "s-valid\n")


if __name__ == "__main__":
    unittest.main()
