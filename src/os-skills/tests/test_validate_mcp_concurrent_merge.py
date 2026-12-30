# SPDX-License-Identifier: Apache-2.0
"""Exercise overlapping MCP merges without depending on process scheduling."""

import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "ai/setup-mcp/scripts/validate_mcp.py"


class ConcurrentMergeTests(unittest.TestCase):
    def test_competing_merge_before_replace_can_retry(self) -> None:
        merge = runpy.run_path(str(SCRIPT))["merge"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text('{"theme":"day"}', encoding="utf-8")
            first = '{"mcpServers":{"one":{"command":"echo"}}}'
            second = '{"mcpServers":{"two":{"command":"echo"}}}'
            args = [sys.executable, str(SCRIPT), second, "--merge", str(path)]
            replace = os.replace
            attempts = []

            def compete(src: str, dst: str) -> None:
                # The first writer has already read the file. A second successful
                # write here would be discarded by the pending replacement.
                attempts.append(subprocess.run(args, capture_output=True, timeout=15))
                replace(src, dst)

            with mock.patch.object(os, "replace", side_effect=compete):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    merge(first, str(path))

            self.assertEqual(len(attempts), 1)
            self.assertEqual(attempts[0].returncode, 1, attempts[0].stderr)
            self.assertIn(b"busy", attempts[0].stderr)
            self.assertEqual(attempts[0].stdout, b"")
            retry = subprocess.run(args, capture_output=True, timeout=15)
            self.assertEqual(retry.returncode, 0, retry.stderr)
            saved = json.loads(path.read_bytes())
            self.assertEqual(set(saved["mcpServers"]), {"one", "two"})
            self.assertEqual(saved["theme"], "day")
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_profile_switch_does_not_mix_settings(self) -> None:
        merge = runpy.run_path(str(SCRIPT))["merge"]
        update = '{"mcpServers":{"new":{"command":"echo"}}}'
        # The lock opens before reading. The staging file syncs after reading.
        valid = b'{"theme":"day"}'
        cases = (("open", valid), ("fsync", valid), ("fsync", b'{"mcpServers":null}'))
        for operation, settings in cases:
            with self.subTest(operation, settings=settings), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                first, second = root / "first", root / "second"
                active, pending = root / "active", root / "pending"
                first.write_bytes(settings)
                second.write_bytes(b'{"theme":"night"}')
                try:
                    active.symlink_to(first)
                    pending.symlink_to(second)
                except (OSError, NotImplementedError) as exc:
                    self.skipTest(f"symlinks unavailable: {exc}")
                original = getattr(os, operation)

                def switch(*args, **kwargs):
                    if pending.is_symlink():
                        pending.replace(active)
                    return original(*args, **kwargs)

                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(os, operation, side_effect=switch):
                    with redirect_stdout(out), redirect_stderr(err):
                        with self.assertRaises(SystemExit) as exit_info:
                            merge(update, str(active))

                self.assertEqual(exit_info.exception.code, 1)
                self.assertEqual(out.getvalue(), "")
                self.assertIn("changed", err.getvalue())
                self.assertEqual(active.resolve(), second)
                self.assertEqual(first.read_bytes(), settings)
                self.assertEqual(second.read_bytes(), b'{"theme":"night"}')
                self.assertEqual(set(root.iterdir()), {first, second, active})

    def test_invalid_existing_data_releases_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_bytes(b"[]")
            update = '{"mcpServers":{"docs":{"command":"echo"}}}'
            args = [sys.executable, str(SCRIPT), update, "--merge", str(path)]
            failed = subprocess.run(args, capture_output=True, timeout=15)
            self.assertEqual(failed.returncode, 1)
            self.assertIn(b"not a JSON object", failed.stderr)
            self.assertEqual(path.read_bytes(), b"[]")
            path.write_bytes(b"{}")
            retry = subprocess.run(args, capture_output=True, timeout=15)
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertIn("docs", json.loads(path.read_bytes())["mcpServers"])
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_retry_recovers_after_malformed_replace_failure(self) -> None:
        merge = runpy.run_path(str(SCRIPT))["merge"]
        raw = b'{"mcpServers": {"broken": {"command": "npx"}}, }'
        update = '{"mcpServers":{"fresh":{"command":"echo"}}}'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            backup = Path(directory) / "settings.json.bak"
            path.write_bytes(raw)
            real_replace = os.replace
            def fail_target(src: str, dst: str) -> None:
                if Path(dst).resolve() == path.resolve():
                    raise OSError("device busy")
                real_replace(src, dst)
            with mock.patch.object(os, "replace", side_effect=fail_target), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    merge(update, str(path))
            self.assertEqual(raised.exception.code, 1)
            self.assertFalse(backup.exists())
            retry = subprocess.run([sys.executable, "-B", str(SCRIPT), update, "--merge", str(path)], capture_output=True, timeout=15)
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(backup.read_bytes(), raw)
            self.assertIn("fresh", json.loads(path.read_bytes())["mcpServers"])


if __name__ == "__main__":
    unittest.main()
