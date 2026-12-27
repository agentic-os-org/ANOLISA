# SPDX-License-Identifier: Apache-2.0
"""Regression tests for remaining control-character input gaps."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
QWENPAW = ROOT / "ai/install-qwenpaw/scripts/setup.sh"
MCP = ROOT / "ai/setup-mcp/scripts/validate_mcp.py"
CRAWL = ROOT / "others/anolisa-guide/scripts/crawl_docs.py"
BASH = shutil.which("bash")
POSIX = os.name == "posix"


def _write_exec(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)


def _load_crawl_docs():
    stubs = {}
    for name in ("markdownify", "requests", "bs4"):
        mod = types.ModuleType(name)
        if name == "markdownify":
            mod.MarkdownConverter = object
        if name == "bs4":
            mod.BeautifulSoup = object
        stubs[name] = mod
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location("crawl_docs_control_test", CRAWL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


@unittest.skipUnless(POSIX and BASH, "POSIX bash required")
class QwenPawCredentialControlTests(unittest.TestCase):
    def test_raw_c1_and_invalid_utf8_rejected_before_install(self) -> None:
        cases = (
            (0, b"sk-\x85key", "dashscope.json", "api_key"),
            (1, b"ding\x80id", "config.json.example", "channels.dingtalk.client_id"),
            (2, b"sec\xfeval", "config.json.example", "channels.dingtalk.client_secret"),
            (3, b"qwen\xc3", "active_model.json", "model"),
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for index, raw, template, field in cases:
                with self.subTest(field=field):
                    home, stubs, marker = root / f"home-{index}", root / f"stubs-{index}", root / f"marker-{index}"
                    home.mkdir(); stubs.mkdir()
                    for name, body in (
                        ("uv", f'echo "uv $*" >> "{marker}"; echo "uv 0.6.0-stub"'),
                        ("qwenpaw", f'echo "qwenpaw $*" >> "{marker}"; [ "$1" = "--version" ] && echo "qwenpaw 0.1.0"; exit 0'),
                        ("sleep", "exit 0"),
                        ("curl", "printf 200"),
                    ):
                        _write_exec(stubs / name, body)
                    args = ["sk-test", "ding-id", "secret-val", "qwen3-max"]
                    args[index] = os.fsdecode(raw)
                    res = subprocess.run(
                        [BASH, str(QWENPAW), *args],
                        env={"HOME": str(home), "PATH": f"{stubs}:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"},
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=30,
                    )
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    self.assertIn(template, res.stderr)
                    self.assertIn(field, res.stderr)
                    self.assertIn("UTF-8 surrogate", res.stderr)
                    self.assertNotIn("Traceback", res.stderr)
                    self.assertFalse(marker.exists(), "uv/qwenpaw ran before rejecting invalid UTF-8")
                    self.assertFalse((home / ".qwenpaw").exists())


@unittest.skipUnless(POSIX, "POSIX required")
class ValidateMcpServerNameControlTests(unittest.TestCase):
    def test_c1_server_names_rejected_without_merge_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for label, name in (("nel", "bad\u0085name"), ("bounds", "bad\u0080\u009fname")):
                with self.subTest(case=label):
                    cfg = root / f"{label}.json"
                    cfg.write_text(json.dumps({"mcpServers": {name: {"command": "echo"}}}), encoding="utf-8")
                    check = subprocess.run([sys.executable, "-I", "-B", str(MCP), "--check", str(cfg)], capture_output=True, text=True, timeout=15)
                    self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
                    self.assertIn("control characters", check.stderr)
                    target = root / f"{label}-target.json"
                    merge = subprocess.run([sys.executable, "-I", "-B", str(MCP), json.dumps({"mcpServers": {name: {"command": "echo"}}}), "--merge", str(target)], capture_output=True, text=True, timeout=15)
                    self.assertEqual(merge.returncode, 1, merge.stdout + merge.stderr)
                    self.assertFalse(target.exists())
            valid = root / "valid.json"
            valid.write_text(json.dumps({"mcpServers": {"good-name": {"command": "echo"}}}), encoding="utf-8")
            ok = subprocess.run([sys.executable, "-I", "-B", str(MCP), "--check", str(valid)], capture_output=True, text=True, timeout=15)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)


@unittest.skipUnless(POSIX, "POSIX required")
class CrawlDocsControlTests(unittest.TestCase):
    def test_output_dir_rejects_control_and_invalid_utf8_before_mkdir(self) -> None:
        crawler = _load_crawl_docs()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cases = (
                ("newline", "bad\ndir"),
                ("esc", "bad\x1bdir"),
                ("c1", "bad\u0085dir"),
                ("raw-c1", os.fsdecode(b"bad\x85dir")),
                ("invalid", os.fsdecode(b"bad\xffdir")),
            )
            for label, value in cases:
                with self.subTest(case=label):
                    target = root / value
                    stderr = io.StringIO()
                    with mock.patch.object(crawler, "crawl_all_docs") as crawl_mock, contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                        rc = crawler.main(["--output-dir", str(target)])
                    self.assertEqual(rc, 1)
                    self.assertIn("--output-dir", stderr.getvalue())
                    crawl_mock.assert_not_called()
                    self.assertFalse(target.exists())
            good = root / "good-dir"
            with mock.patch.object(crawler, "crawl_all_docs", return_value={"failed_count": 0, "total_docs": 0, "results": []}), contextlib.redirect_stdout(io.StringIO()):
                rc = crawler.main(["--output-dir", str(good)])
            self.assertEqual(rc, 0)
            self.assertTrue(good.is_dir())

    def test_low_lock_fd_is_moved_above_stdio(self) -> None:
        import fcntl
        crawler = _load_crawl_docs()
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "reference"
            acquire, release = mock.Mock(return_value=(1, False)), mock.Mock()
            with mock.patch.object(crawler, "_load_dir_lock_helpers", return_value=(acquire, release, lambda path: False)), \
                 mock.patch.object(crawler, "crawl_all_docs", return_value={"failed_count": 0, "total_docs": 0, "results": []}), \
                 mock.patch("fcntl.fcntl", return_value=9) as fcntl_mock, \
                 mock.patch.object(crawler.os, "close") as close_mock, \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = crawler.main(["--output-dir", str(target)])
            self.assertEqual(rc, 0)
            fcntl_mock.assert_called_once_with(1, fcntl.F_DUPFD, 3)
            close_mock.assert_called_once_with(1)
            release.assert_called_once_with(9)


if __name__ == "__main__":
    unittest.main()
