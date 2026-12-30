#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Read ECS and Redis Sentinel JSON replies from text or binary stdin streams."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SKILLS = Path(__file__).resolve().parents[1]
BACKUP_SCRIPTS = SKILLS / "system-admin" / "backup-restore" / "scripts"
REDIS_SCRIPTS = SKILLS / "devops" / "redis-admin" / "scripts"
SENTINEL_ERROR = "Expected a Sentinel list from redis-cli -2 --json\n"


def _load_script(name: str, path: Path, script_dir: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "path", [str(script_dir), *sys.path]):
        spec.loader.exec_module(module)
    return module


class UnreadableText(io.StringIO):
    def read(self, *args, **kwargs):
        raise OSError("stdin is unreadable")


class UnreadableBytes:
    def __init__(self) -> None:
        self.buffer = self

    def read(self, *args, **kwargs):
        raise OSError("stdin is unreadable")


def sentinel_row(name: str = "m1", flags: str = "master") -> list[str]:
    row = {"name": name, "ip": "192.0.2.1", "port": "6379", "flags": flags}
    return [value for pair in row.items() for value in pair]


class EcsBackupIdStdinTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_script(
            "ecs_backup_id_tested", BACKUP_SCRIPTS / "ecs_backup_id.py", BACKUP_SCRIPTS
        )

    def run_main(self, action: str, stdin: object) -> str:
        output = io.StringIO()
        with (
            mock.patch.object(self.module.sys, "argv", ["ecs_backup_id.py", action]),
            mock.patch.object(self.module.sys, "stdin", stdin),
            contextlib.redirect_stdout(output),
        ):
            self.module.main()
        return output.getvalue()

    def exit_message(self, action: str, stdin: object) -> object:
        with (
            mock.patch.object(self.module.sys, "argv", ["ecs_backup_id.py", action]),
            mock.patch.object(self.module.sys, "stdin", stdin),
            self.assertRaises(SystemExit) as raised,
        ):
            self.module.main()
        return raised.exception.code

    def test_text_stdin_response_prints_image_id(self) -> None:
        self.assertEqual(
            self.run_main("CreateImage", io.StringIO('{"ImageId":"m-valid"}')),
            "m-valid\n",
        )

    def test_text_stdin_response_prints_snapshot_id(self) -> None:
        self.assertEqual(
            self.run_main("CopySnapshot", io.StringIO('{"SnapshotId":"s-valid"}')),
            "s-valid\n",
        )

    def test_text_stdin_strips_a_utf8_bom(self) -> None:
        self.assertEqual(
            self.run_main("CreateImage", io.StringIO('\ufeff{"ImageId":"m-valid"}')),
            "m-valid\n",
        )

    def test_binary_stdin_still_accepts_a_utf8_bom(self) -> None:
        binary = io.TextIOWrapper(io.BytesIO(b'\xef\xbb\xbf{"ImageId":"m-valid"}'))
        self.assertEqual(self.run_main("CreateImage", binary), "m-valid\n")

    def test_missing_stdin_exits_with_diagnostic(self) -> None:
        self.assertEqual(
            self.exit_message("CreateImage", None),
            "Cannot read the CreateImage response",
        )

    def test_unreadable_text_stdin_exits_with_diagnostic(self) -> None:
        self.assertEqual(
            self.exit_message("CopySnapshot", UnreadableText()),
            "Cannot read the CopySnapshot response",
        )

    def test_unreadable_binary_stdin_exits_with_diagnostic(self) -> None:
        self.assertEqual(
            self.exit_message("CreateImage", UnreadableBytes()),
            "Cannot read the CreateImage response",
        )

    def test_invalid_text_json_exits_with_diagnostic(self) -> None:
        for payload in (
            "not json",
            '{"ImageId":"m-valid","other":NaN}',
            r'{"ImageId":"m-one","\u0049mageId":"m-two"}',
        ):
            with self.subTest(payload=payload):
                self.assertEqual(
                    self.exit_message("CreateImage", io.StringIO(payload)),
                    "Cannot parse the CreateImage response",
                )

    def test_invalid_ids_in_text_stdin_exit_with_diagnostic(self) -> None:
        for action, payload, field in (
            ("CreateImage", '{"ImageId":"d-wrong"}', "ImageId"),
            ("CopySnapshot", '{"SnapshotId":"m-wrong"}', "SnapshotId"),
            ("CopySnapshot", "{}", "SnapshotId"),
        ):
            with self.subTest(action=action, payload=payload):
                self.assertEqual(
                    self.exit_message(action, io.StringIO(payload)),
                    f"Missing or invalid {field} in the {action} response",
                )


class RedisSentinelStdinTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_script(
            "redis_sentinel_tested",
            REDIS_SCRIPTS / "redis_sentinel.py",
            REDIS_SCRIPTS,
        )

    def run_main(self, stdin: object) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(self.module.sys, "stdin", stdin),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            status = self.module.main()
        return status, output.getvalue(), errors.getvalue()

    def test_text_stdin_reply_is_summarized(self) -> None:
        reply = json.dumps([sentinel_row(), sentinel_row("m2", "s_down")])
        status, output, errors = self.run_main(io.StringIO(reply))
        self.assertEqual(status, 0)
        self.assertEqual(errors, "")
        self.assertEqual(
            output.splitlines()[0], "total=2 flagged=1 omitted=0"
        )
        self.assertIn('"name": "m2"', output)

    def test_binary_stdin_reply_is_summarized(self) -> None:
        reply = json.dumps([sentinel_row()]).encode("utf-8")
        binary = io.TextIOWrapper(io.BytesIO(reply))
        status, output, errors = self.run_main(binary)
        self.assertEqual(status, 0, errors)
        self.assertEqual(output.splitlines()[0], "total=1 flagged=0 omitted=0")

    def test_text_stdin_strips_a_utf8_bom(self) -> None:
        reply = "\ufeff" + json.dumps([sentinel_row()])
        status, output, errors = self.run_main(io.StringIO(reply))
        self.assertEqual(status, 0, errors)
        self.assertEqual(output.splitlines()[0], "total=1 flagged=0 omitted=0")

    def test_empty_text_reply_is_accepted(self) -> None:
        status, output, errors = self.run_main(io.StringIO("[]"))
        self.assertEqual(status, 0, errors)
        self.assertEqual(output, "total=0 flagged=0 omitted=0\n")

    def test_missing_stdin_reports_diagnostic(self) -> None:
        status, output, errors = self.run_main(None)
        self.assertEqual(status, 1)
        self.assertEqual(output, "")
        self.assertEqual(errors, SENTINEL_ERROR)

    def test_unreadable_stdin_reports_diagnostic(self) -> None:
        for stdin in (UnreadableText(), UnreadableBytes()):
            with self.subTest(stdin=type(stdin).__name__):
                status, output, errors = self.run_main(stdin)
                self.assertEqual(status, 1)
                self.assertEqual(output, "")
                self.assertEqual(errors, SENTINEL_ERROR)

    def test_invalid_text_reply_reports_diagnostic(self) -> None:
        for payload in ("not json", '{"name": "m1"}', "["):
            with self.subTest(payload=payload):
                status, output, errors = self.run_main(io.StringIO(payload))
                self.assertEqual(status, 1)
                self.assertEqual(output, "")
                self.assertEqual(errors, SENTINEL_ERROR)


if __name__ == "__main__":
    unittest.main()
