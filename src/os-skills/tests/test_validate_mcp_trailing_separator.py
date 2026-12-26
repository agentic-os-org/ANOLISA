# SPDX-License-Identifier: Apache-2.0
"""Regression tests rejecting trailing directory separators in validate_mcp.py.

When ``config_path`` ends with a directory separator (such as ``settings.json/``),
``os.path.islink()`` returns False and ``os.path.realpath()`` strips the trailing
separator, while ``os.path.exists(config_path)`` fails with ``ENOTDIR`` for an
existing regular file. Previously ``merge()`` skipped reading the existing file
and silently replaced it via ``os.replace(staging, target)``, or created a
regular file when given a nonexistent directory-style path.
"""

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"
VALID_PAYLOAD = json.dumps({"mcpServers": {"added": {"command": "uvx", "args": []}}})
EXISTING_VALID = json.dumps(
    {"theme": "dark", "mcpServers": {"keep": {"command": "npx", "args": []}}}
)
ERROR_PREFIX = "ERROR: Config path must be a file path, not a directory: "


def _load_module():
    spec = importlib.util.spec_from_file_location("validate_mcp_trailing_sep", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _run_cli(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.defpath,
        "HOME": str(cwd),
        "XDG_CACHE_HOME": str(cwd / "cache"),
    }
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        check=False,
        encoding="utf-8",
        text=True,
        timeout=10,
    )


class TestValidateMcpTrailingSeparator(unittest.TestCase):
    def assert_rejected(self, result: subprocess.CompletedProcess, config_path: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn(f"{ERROR_PREFIX}{config_path}", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_merge_rejects_trailing_sep_on_existing_valid_and_malformed_configs(self) -> None:
        cases = {
            "valid": EXISTING_VALID.encode("utf-8"),
            "duplicate_keys": b'{"mcpServers":{"a":{"command":"x"},"a":{"command":"y"}}}',
            "non_object": b'["existing", "array"]',
            "invalid_utf8": b'\xff\xfe{"mcpServers":{}}',
            "lossy_number": b'{"precision": 9007199254740993.0}',
            "malformed_json": b'{"mcpServers": {"broken": {"command": "npx"}}, }',
        }
        for label, raw in cases.items():
            for suffix in (os.sep, os.sep * 2):
                with self.subTest(case=label, suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    config = root / "settings.json"
                    backup = root / "settings.json.bak"
                    config.write_bytes(raw)
                    backup.write_bytes(b"backup-sentinel")
                    bad_path = f"{config}{suffix}"

                    result = _run_cli(root, VALID_PAYLOAD, "--merge", bad_path)
                    self.assert_rejected(result, bad_path)
                    self.assertEqual(config.read_bytes(), raw)
                    self.assertEqual(backup.read_bytes(), b"backup-sentinel")
                    self.assertEqual(sorted(p.name for p in root.iterdir()), ["settings.json", "settings.json.bak"])

    def test_merge_rejects_trailing_sep_for_nonexistent_paths_without_creating_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidates = (
                f"{root / 'new-config'}{os.sep}",
                f"{root / 'missing-dir' / 'settings.json'}{os.sep}",
                os.sep,
            )
            for bad_path in candidates:
                with self.subTest(bad_path=bad_path):
                    result = _run_cli(root, VALID_PAYLOAD, "--merge", bad_path)
                    self.assert_rejected(result, bad_path)
                    self.assertEqual(list(root.iterdir()), [])

    def test_merge_rejects_trailing_sep_on_valid_and_dangling_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_target = root / "real-settings.json"
            real_target.write_text(EXISTING_VALID, encoding="utf-8")
            valid_link = root / "linked-settings.json"
            missing_target = root / "missing-target.json"
            dangling_link = root / "dangling-settings.json"
            try:
                valid_link.symlink_to(real_target)
                dangling_link.symlink_to(missing_target)
            except (NotImplementedError, OSError) as exc:
                self.skipTest(f"symlinks unavailable: {exc}")

            for link in (valid_link, dangling_link):
                bad_path = f"{link}{os.sep}"
                with self.subTest(link=link.name):
                    result = _run_cli(root, VALID_PAYLOAD, "--merge", bad_path)
                    self.assert_rejected(result, bad_path)
                    self.assertTrue(link.is_symlink())
            self.assertEqual(real_target.read_text(encoding="utf-8"), EXISTING_VALID)
            self.assertFalse(missing_target.exists())

    def test_check_rejects_trailing_sep_for_file_dir_missing_and_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "settings.json"
            config.write_text(EXISTING_VALID, encoding="utf-8")
            existing_dir = root / "subdir"
            existing_dir.mkdir()
            for target in (config, existing_dir, root / "absent"):
                bad_path = f"{target}{os.sep}"
                with self.subTest(bad_path=bad_path):
                    result = _run_cli(root, "--check", bad_path)
                    self.assert_rejected(result, bad_path)
            self.assert_rejected(_run_cli(root, "--check", os.sep), os.sep)

    def test_rejects_altsep_and_stops_before_realpath_or_lock(self) -> None:
        module = _load_module()
        with mock.patch.object(module.os, "altsep", os.altsep or "\\"), \
                mock.patch.object(module.os.path, "realpath") as realpath_mock, \
                mock.patch.object(module, "_try_merge_lock") as lock_mock, \
                mock.patch.object(module.os, "makedirs") as makedirs_mock:
            for bad_path in ("settings.json\\", "dir\\sub\\", "settings.json/"):
                for fn, call_args in (
                    (module.merge, (VALID_PAYLOAD, bad_path)),
                    (module.check, (bad_path,)),
                ):
                    with self.subTest(fn=fn.__name__, bad_path=bad_path):
                        stderr = io.StringIO()
                        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                            with self.assertRaises(SystemExit) as raised:
                                fn(*call_args)
                        self.assertEqual(raised.exception.code, 1)
                        self.assertIn(f"{ERROR_PREFIX}{bad_path}", stderr.getvalue())
            realpath_mock.assert_not_called()
            lock_mock.assert_not_called()
            makedirs_mock.assert_not_called()

    def test_regular_file_merge_and_check_still_succeed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "settings.json"
            config.write_text(EXISTING_VALID, encoding="utf-8")
            merged = _run_cli(root, VALID_PAYLOAD, "--merge", str(config))
            self.assertEqual(merged.returncode, 0, merged.stderr)
            saved = json.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(saved["theme"], "dark")
            self.assertEqual(sorted(saved["mcpServers"]), ["added", "keep"])
            checked = _run_cli(root, "--check", str(config))
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertIn("OK: 2 server(s)", checked.stdout)

    def test_blank_and_nul_paths_fail_before_separator_guard(self) -> None:
        module = _load_module()
        cases = (
            ("   ", "ERROR: Config path is required"),
            ("\t\n ", "ERROR: Config path is required"),
            (f"settings\x00.json{os.sep}", "ERROR: Config path must not contain NUL bytes"),
        )
        with mock.patch.object(module, "_reject_trailing_separator") as sep_mock:
            for bad_path, expected in cases:
                for fn, call_args in (
                    (module.merge, (VALID_PAYLOAD, bad_path)),
                    (module.check, (bad_path,)),
                ):
                    with self.subTest(fn=fn.__name__, bad_path=bad_path):
                        stderr = io.StringIO()
                        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                            with self.assertRaises(SystemExit) as raised:
                                fn(*call_args)
                        self.assertEqual(raised.exception.code, 1)
                        self.assertIn(expected, stderr.getvalue())
                        self.assertNotIn("Traceback", stderr.getvalue())
            sep_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
