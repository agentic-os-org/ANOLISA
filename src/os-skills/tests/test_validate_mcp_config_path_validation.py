# SPDX-License-Identifier: Apache-2.0
"""Regression tests rejecting empty, whitespace-only, and NUL config paths.

Verifies ``merge()``, ``check()``, and ``main()`` reject embedded NUL bytes and
empty/whitespace-only paths with ``ERROR:`` and exit code 1 before touching the
filesystem, while preserving valid paths containing internal spaces.
"""

from __future__ import annotations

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
EXISTING_CONFIG = json.dumps({"theme": "dark", "mcpServers": {"keep": {"command": "npx", "args": []}}})
ERR_REQUIRED = "ERROR: Config path is required"
ERR_NUL = "ERROR: Config path must not contain NUL bytes"
ERR_HOME = "ERROR: cannot expand home directory in config path"


def _load_module():
    spec = importlib.util.spec_from_file_location("validate_mcp_path_validation", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_cli(cwd: Path, *args: str, home: str | None = None) -> subprocess.CompletedProcess:
    env = {"PATH": os.defpath, "HOME": str(cwd) if home is None else home, "XDG_CACHE_HOME": str(cwd / "cache")}
    if os.name == "nt":
        # Windows expanduser reads USERPROFILE even in an isolated child.
        env["USERPROFILE"] = env["HOME"]
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *args],
        cwd=str(cwd), env=env, capture_output=True, check=False, encoding="utf-8", text=True, timeout=10,
    )


class TestValidateMcpConfigPathValidation(unittest.TestCase):
    def _assert_direct_exit_1(self, fn, call_args: tuple, expected_error: str) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                fn(*call_args)
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn(expected_error, stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertNotIn("ValueError", stderr.getvalue())

    def test_merge_rejects_nul_bytes_without_value_error_or_filesystem_touch(self) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nul_paths = ("a\x00b", "\x00", " \x00 ", f"{root / 'mcp'}\x00.json", f"{root / 'd'}\x00{os.sep}mcp.json")
            with mock.patch.object(module.os.path, "islink") as islink_mock, \
                    mock.patch.object(module.os.path, "realpath") as realpath_mock, \
                    mock.patch.object(module.os, "makedirs") as makedirs_mock, \
                    mock.patch.object(module, "_try_merge_lock") as lock_mock, \
                    mock.patch.object(module.tempfile, "mkstemp") as mkstemp_mock:
                for bad_path in nul_paths:
                    with self.subTest(bad_path=bad_path):
                        self._assert_direct_exit_1(module.merge, (VALID_PAYLOAD, bad_path), ERR_NUL)
                for guarded in (islink_mock, realpath_mock, makedirs_mock, lock_mock, mkstemp_mock):
                    guarded.assert_not_called()
            self.assertEqual(list(root.iterdir()), [])

    def test_check_rejects_nul_bytes_without_value_error(self) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nul_paths = ("a\x00b", "\x00", " \x00 ", f"{root / 'mcp'}\x00.json")
            with mock.patch.object(module.os.path, "exists") as exists_mock:
                for bad_path in nul_paths:
                    with self.subTest(bad_path=bad_path):
                        self._assert_direct_exit_1(module.check, (bad_path,), ERR_NUL)
                exists_mock.assert_not_called()

    def test_merge_rejects_empty_and_whitespace_paths_without_creating_cwd_files(self) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            previous_cwd = os.getcwd()
            os.chdir(root)
            try:
                for bad_path in ("", " ", "   ", "\t\n ", "\r\v\f"):
                    with self.subTest(mode="direct", bad_path=bad_path):
                        self._assert_direct_exit_1(module.merge, (VALID_PAYLOAD, bad_path), ERR_REQUIRED)
                    with self.subTest(mode="cli", bad_path=bad_path):
                        result = _run_cli(root, VALID_PAYLOAD, "--merge", bad_path)
                        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                        self.assertEqual(result.stdout, "")
                        self.assertIn(ERR_REQUIRED, result.stderr)
                        self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(list(root.iterdir()), [])
            finally:
                os.chdir(previous_cwd)

    def test_check_rejects_empty_and_whitespace_paths_in_api_and_cli(self) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for bad_path in ("", " ", "   ", "\t\n "):
                with self.subTest(mode="direct", bad_path=bad_path):
                    self._assert_direct_exit_1(module.check, (bad_path,), ERR_REQUIRED)
                with self.subTest(mode="cli", bad_path=bad_path):
                    result = _run_cli(root, "--check", bad_path)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(ERR_REQUIRED, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_main_rejects_tilde_nul_and_blank_home_expansion_cleanly(self) -> None:
        module = _load_module()
        for argv in (
            [SCRIPT.name, "--check", "~user\x00/mcp.json"],
            [SCRIPT.name, VALID_PAYLOAD, "--merge", "~user\x00/mcp.json"],
        ):
            with self.subTest(argv=argv), mock.patch.object(sys, "argv", argv):
                self._assert_direct_exit_1(module.main, (), ERR_NUL)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for cli_args in (("--check", "~"), (VALID_PAYLOAD, "--merge", "~")):
                with self.subTest(cli_args=cli_args):
                    result = _run_cli(root, *cli_args, home="   ")
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(ERR_HOME, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(list(root.iterdir()), [])

    def test_main_rejects_tilde_paths_without_a_usable_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for home in ("", "   ", "relative-home", "./home", "home/child", "bad\nhome"):
                for cli_args in (
                    ("--check", "~/missing.json"),
                    (VALID_PAYLOAD, "--merge", "~/mcp.json"),
                ):
                    with self.subTest(home=home, cli_args=cli_args):
                        result = _run_cli(root, *cli_args, home=home)
                        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                        self.assertEqual(result.stdout, "")
                        self.assertIn(ERR_HOME, result.stderr)
                        self.assertIn("home directory is unavailable or blank", result.stderr)
                        self.assertNotIn("Traceback", result.stderr)
                        reported = result.stderr.replace("~/missing.json", "").replace("~/mcp.json", "")
                        self.assertNotIn("/missing.json", reported)
                        self.assertNotIn("/mcp.json", reported)
                        self.assertNotIn("relative-home", reported)
            self.assertEqual(list(root.iterdir()), [])

    def test_main_rejects_unknown_tilde_user(self) -> None:
        if os.name == "nt":
            self.skipTest("~user expansion is POSIX-only")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for cli_args in (
                ("--check", "~no_such_user_zz/mcp.json"),
                (VALID_PAYLOAD, "--merge", "~no_such_user_zz/mcp.json"),
            ):
                with self.subTest(cli_args=cli_args):
                    result = _run_cli(root, *cli_args)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(ERR_HOME, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(list(root.iterdir()), [])

    def test_main_expands_tilde_with_absolute_home_for_merge_and_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing = root / "settings.json"
            existing.write_text(EXISTING_CONFIG, encoding="utf-8")
            checked = _run_cli(root, "--check", "~/settings.json", home=str(root))
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertIn(f"OK: 1 server(s) in {existing}", checked.stdout)
            merged = _run_cli(root, VALID_PAYLOAD, "--merge", "~/new dir/mcp.json", home=str(root))
            self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
            target = root / "new dir" / "mcp.json"
            self.assertTrue(target.is_file(), merged.stdout)
            self.assertEqual(
                json.loads(target.read_text(encoding="utf-8")),
                {"mcpServers": {"added": {"command": "uvx", "args": []}}},
            )
            rechecked = _run_cli(root, "--check", "~/new dir/mcp.json", home=str(root))
            self.assertEqual(rechecked.returncode, 0, rechecked.stdout + rechecked.stderr)
            self.assertIn(f"OK: 1 server(s) in {target}", rechecked.stdout)

    def test_invalid_utf8_reports_config_path_in_both_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "settings.json"
            raw = b'{"theme":"\xff"}\n'
            path.write_bytes(raw)

            for mode, args in (("--check", ()), ("--merge", (VALID_PAYLOAD,))):
                with self.subTest(mode=mode):
                    result = _run_cli(root, *args, mode, str(path))
                    self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                    self.assertIn(f"ERROR: Cannot decode {path} as UTF-8:", result.stderr)
                    self.assertEqual(path.read_bytes(), raw)
                    self.assertFalse(path.with_suffix(".json.bak").exists())

    def test_utf8_bom_config_checks_and_merges_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "settings.json"
            existing = {"theme": "café", "mcpServers": {"keep": {"command": "npx"}}}
            raw = json.dumps(existing, ensure_ascii=False).encode("utf-8-sig")
            path.write_bytes(raw)

            checked = _run_cli(root, "--check", str(path))
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertIn("OK: 1 server(s)", checked.stdout)
            self.assertEqual(path.read_bytes(), raw)

            merged = _run_cli(root, VALID_PAYLOAD, "--merge", str(path))
            self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["theme"], existing["theme"])
            self.assertEqual(saved["mcpServers"]["keep"], existing["mcpServers"]["keep"])
            self.assertEqual(saved["mcpServers"]["added"], {"command": "uvx", "args": []})
            self.assertFalse(path.with_suffix(".json.bak").exists())

    def test_valid_path_with_internal_spaces_merges_and_checks_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fresh = root / "fresh dir" / "new mcp config.json"
            created = _run_cli(root, VALID_PAYLOAD, "--merge", str(fresh))
            self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
            self.assertEqual(_run_cli(root, "--check", str(fresh)).returncode, 0)

            target = root / "my dir" / "mcp config.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(EXISTING_CONFIG, encoding="utf-8")
            merged = _run_cli(root, VALID_PAYLOAD, "--merge", str(target))
            self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
            saved = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(saved["theme"], "dark")
            self.assertEqual(sorted(saved["mcpServers"]), ["added", "keep"])
            checked = _run_cli(root, "--check", str(target))
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertIn("OK: 2 server(s)", checked.stdout)


if __name__ == "__main__":
    unittest.main()
