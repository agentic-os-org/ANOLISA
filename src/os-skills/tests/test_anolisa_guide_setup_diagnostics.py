#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for setup_env failure diagnostics surfaced by check_docs.py.

`setup_env.py` previously wrote `[失败]` messages to stdout while `check_docs.py`
only printed `result.stderr`, leaving callers with a bare `[失败] ` line on failure
and no fallback reason when `setup_env.py` exited 0 yet `check_venv()` failed.
"""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional, Tuple
from unittest import mock

# Must precede local imports so importing check_docs writes no __pycache__ into the skill tree.
sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_docs


class TestEnsureVenvFailureDiagnostics(unittest.TestCase):
    """Verify check_docs.ensure_venv() always surfaces actionable failure details."""

    def _run_ensure_venv(
        self, completed: subprocess.CompletedProcess, check_results: Tuple[bool, ...] = (False, False)
    ) -> Tuple[Optional[Path], str]:
        out = io.StringIO()
        with mock.patch.object(check_docs, "check_venv", side_effect=list(check_results)), mock.patch.object(
            check_docs.subprocess, "run", return_value=completed
        ), contextlib.redirect_stdout(out):
            return check_docs.ensure_venv(), out.getvalue()

    def test_nonzero_exit_surfaces_stderr_without_duplicate_prefix(self) -> None:
        completed = subprocess.CompletedProcess(
            ["python3", "setup_env.py"], 1,
            "[创建] /tmp/cache/.venv\n[安装] requests, beautifulsoup4, markdownify\n", "[失败] 安装依赖失败\n",
        )
        venv_python, output = self._run_ensure_venv(completed, check_results=(False,))
        self.assertIsNone(venv_python)
        self.assertIn("[失败] 安装依赖失败", output)
        self.assertNotIn("[失败] [失败]", output)
        self.assertNotIn("[安装] requests", output)

    def test_nonzero_exit_falls_back_to_stdout_when_stderr_is_empty_or_blank(self) -> None:
        cases = (
            ("", "[失败] 创建虚拟环境失败\n", "[失败] 创建虚拟环境失败"),
            ("   \n\t ", "pip wheel build failed: missing compiler\n", "[失败] pip wheel build failed: missing compiler"),
            (b"  \r\n", b"custom setup script reported error\n", "[失败] custom setup script reported error"),
        )
        for stderr_text, stdout_text, expected in cases:
            with self.subTest(stderr=stderr_text, stdout=stdout_text):
                completed = subprocess.CompletedProcess(["python3", "setup_env.py"], 1, stdout_text, stderr_text)
                venv_python, output = self._run_ensure_venv(completed, check_results=(False,))
                self.assertIsNone(venv_python)
                self.assertIn(expected, output)
                self.assertNotIn("[失败] [失败]", output)

    def test_nonzero_exit_with_no_output_reports_exit_status(self) -> None:
        completed = subprocess.CompletedProcess(["python3", "setup_env.py"], returncode=2, stdout="   \n", stderr="")
        venv_python, output = self._run_ensure_venv(completed, check_results=(False,))
        self.assertIsNone(venv_python)
        self.assertIn("[失败] setup_env.py 执行失败（退出码 2，无错误输出）", output)
        self.assertNotIn("[失败] \n", output)

    def test_zero_exit_with_failed_check_venv_emits_clear_fallback_diagnostic(self) -> None:
        cases = (
            ("", "", "setup_env.py 返回 0，但虚拟环境验证未通过"),
            ("", "[完成] /tmp/cache/.venv/bin/python\n", "[完成] /tmp/cache/.venv/bin/python"),
            ("warning: optional wheel skipped\n", "", "warning: optional wheel skipped"),
        )
        for stderr_text, stdout_text, expected_fragment in cases:
            with self.subTest(stderr=stderr_text, stdout=stdout_text):
                completed = subprocess.CompletedProcess(["python3", "setup_env.py"], 0, stdout_text, stderr_text)
                venv_python, output = self._run_ensure_venv(completed, check_results=(False, False))
                self.assertIsNone(venv_python)
                self.assertIn("[失败] setup_env.py 返回 0，但虚拟环境验证未通过", output)
                self.assertIn(expected_fragment, output)
                self.assertNotIn("[失败] \n", output)

    def test_end_to_end_real_setup_env_failure_is_surfaced_by_ensure_venv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            blocker = fake_home / ".cache" / "anolisa"
            blocker.parent.mkdir(parents=True)
            blocker.write_text("file blocking cache directory creation", encoding="utf-8")
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "PYTHONDONTWRITEBYTECODE": "1"}), mock.patch.object(
                check_docs, "VENV_DIR", blocker / ".venv"
            ), contextlib.redirect_stdout(out):
                venv_python = check_docs.ensure_venv()
            self.assertIsNone(venv_python)
            self.assertIn(f"[失败] 虚拟环境父目录不安全: {blocker}", out.getvalue())
            self.assertNotIn("[失败] [失败]", out.getvalue())

    def test_cli_help_and_invalid_args_exit_before_invoking_ensure_venv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, missing_static, missing_cache = Path(tmp), Path(tmp) / "missing-static", Path(tmp) / "cache" / "reference"
            for argv, expected_code in ((["--help"], 0), (["-h"], 0), (["--unknown-flag"], 2), (["extra-arg"], 2)):
                with self.subTest(argv=argv):
                    out, err = io.StringIO(), io.StringIO()
                    with mock.patch.object(check_docs, "STATIC_DIR", missing_static), mock.patch.object(check_docs, "CACHE_DIR", missing_cache), mock.patch.object(check_docs, "USER_CACHE_DIR", root), mock.patch.object(check_docs, "ensure_venv") as ensure_mock, mock.patch.object(check_docs.subprocess, "run") as run_mock, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                        check_docs.main(argv)
                    self.assertEqual(ctx.exception.code, expected_code, f"unexpected exit code for {argv!r}: stderr={err.getvalue()!r}")
                    ensure_mock.assert_not_called()
                    run_mock.assert_not_called()
                    self.assertFalse(missing_cache.exists())

    def test_default_none_argv_still_surfaces_setup_env_diagnostic_under_foreign_sys_argv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, out = Path(tmp), io.StringIO()
            completed = subprocess.CompletedProcess(["python3", "setup_env.py"], 1, "", "[失败] 安装依赖失败\n")
            with mock.patch.object(sys, "argv", ["unittest", "discover", "--foreign-runner-flag"]), mock.patch.object(check_docs, "STATIC_DIR", root / "missing-static"), mock.patch.object(check_docs, "USER_CACHE_DIR", root / "cache"), mock.patch.object(check_docs, "CACHE_DIR", root / "cache" / "reference"), mock.patch.object(check_docs, "check_venv", return_value=False), mock.patch.object(check_docs.subprocess, "run", return_value=completed), contextlib.redirect_stdout(out):
                rc = check_docs.main()
            self.assertEqual(rc, 1, out.getvalue())
            self.assertIn("[失败] 安装依赖失败", out.getvalue())
            self.assertIn("[错误] 无法获取文档", out.getvalue())


if __name__ == "__main__":
    unittest.main()
