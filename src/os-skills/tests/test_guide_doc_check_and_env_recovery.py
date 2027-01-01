#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for anolisa-guide setup_env.py and check_docs.py bugs."""

import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

# Must precede local imports so no __pycache__ is written into tracked skill dirs.
sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_docs
import setup_env

PAGE_COUNT = 13


def _symlink_or_skip(
    test_case: unittest.TestCase,
    link_path: Path,
    target_path: Path,
    *,
    target_is_directory: bool = False,
) -> None:
    """Create a symlink or skip on platforms lacking unprivileged symlink rights."""
    try:
        link_path.symlink_to(target_path, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:
        test_case.skipTest(f"symlinks unavailable in this environment: {exc}")


def _write_pages(
    directory: Path, stamp_line: str, *, count: int = PAGE_COUNT, prefix: str = "page"
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for idx in range(count):
        (directory / f"{prefix}{idx}.md").write_text(
            f"# Page {idx}\n\n{stamp_line}\n", encoding="utf-8"
        )


def _make_fake_venv(venv_dir: Path, sentinel_text: str = "working-venv") -> Path:
    bin_dir = venv_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    py = bin_dir / "python"
    py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    try:
        py.chmod(py.stat().st_mode | stat.S_IXUSR)
    except OSError:
        pass
    (venv_dir / "sentinel.txt").write_text(sentinel_text, encoding="utf-8")
    return py


class TestCLocaleEncodingSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)

    def test_setup_env_and_check_docs_reconfigure_ascii_wrappers(self) -> None:
        raw_out, raw_err = io.BytesIO(), io.BytesIO()
        ascii_out = io.TextIOWrapper(raw_out, encoding="ascii", errors="strict", newline="\n")
        ascii_err = io.TextIOWrapper(raw_err, encoding="ascii", errors="strict", newline="\n")
        with (
            mock.patch.object(setup_env.sys, "stdout", ascii_out),
            mock.patch.object(setup_env.sys, "stderr", ascii_err),
        ):
            setup_env._configure_stdio_utf8()
            ascii_out.write("[创建] 虚拟环境\n")
            ascii_err.write("[失败] 安装依赖失败\n")
            ascii_out.flush()
            ascii_err.flush()
        self.assertEqual(raw_out.getvalue().decode("utf-8"), "[创建] 虚拟环境\n")
        self.assertEqual(raw_err.getvalue().decode("utf-8"), "[失败] 安装依赖失败\n")

        buf, raw_chk = io.StringIO(), io.BytesIO()
        ascii_chk = io.TextIOWrapper(raw_chk, encoding="ascii", errors="strict", newline="\n")
        with (
            mock.patch.object(check_docs.sys, "stdout", buf),
            mock.patch.object(check_docs.sys, "stderr", ascii_chk),
        ):
            check_docs._configure_stdio_utf8()
            buf.write("[使用静态] 正常\n")
            ascii_chk.write("[警告] 路径异常\n")
            ascii_chk.flush()
        self.assertIn("[使用静态]", buf.getvalue())
        self.assertEqual(raw_chk.getvalue().decode("utf-8"), "[警告] 路径异常\n")

    def test_setup_env_subprocess_handles_ascii_locale_output(self) -> None:
        home_dir = self.root / os.fsdecode("测试用户".encode("utf-8"))
        venv_python = _make_fake_venv(home_dir / ".cache" / "anolisa" / ".venv")
        driver = (
            "import sys, subprocess\n"
            "sys.dont_write_bytecode = True\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import setup_env\n"
            "setup_env.subprocess.run = lambda *a, **kw: "
            "subprocess.CompletedProcess(a[0], 0, b'', b'')\n"
            "sys.argv = ['setup_env.py']\n"
            "setup_env.main()\n"
        )
        env = dict(os.environ)
        env.update(
            {
                "HOME": str(home_dir),
                "USERPROFILE": str(home_dir),
                "LC_ALL": "C",
                "LANG": "C",
                "PYTHONUTF8": "0",
                "PYTHONCOERCECLOCALE": "0",
                "PYTHONIOENCODING": "ascii",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        proc = subprocess.run(
            [sys.executable, "-c", driver, str(SCRIPTS_DIR)],
            capture_output=True, env=env, timeout=15,
        )
        stdout = proc.stdout.decode("utf-8", errors="strict")
        stderr = proc.stderr.decode("utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, f"stderr={stderr!r} stdout={stdout!r}")
        self.assertIn("[跳过]", stdout)
        self.assertIn(os.fsencode(venv_python), proc.stdout)

    def test_check_docs_subprocess_handles_ascii_locale_and_utf8_child_pipes(self) -> None:
        fake_scripts = self.root / "scripts"
        fake_scripts.mkdir()
        (fake_scripts / "setup_env.py").write_text(
            "import sys\n"
            "VENV_LOCK_TIMEOUT = 120.0\n"
            "VENV_CREATE_TIMEOUT = 60\n"
            "PIP_INSTALL_TIMEOUT = 120\n"
            "if __name__ == '__main__':\n"
            "    sys.stdout.buffer.write('[失败] 无法连接镜像源\\n'.encode('utf-8'))\n"
            "    sys.stdout.buffer.flush()\n"
            "    sys.exit(1)\n",
            encoding="utf-8",
        )
        static_dir = self.root / os.fsdecode("静态文档".encode("utf-8"))
        _write_pages(static_dir, "**爬取时间**: 2020-01-01 00:00:00", count=PAGE_COUNT)
        cache_dir = self.root / "cache" / "reference"
        driver = (
            "import sys\n"
            "from pathlib import Path\n"
            "sys.dont_write_bytecode = True\n"
            "sys.path.insert(0, sys.argv.pop(1))\n"
            "import check_docs\n"
            "check_docs.SCRIPT_DIR = Path(sys.argv[1])\n"
            "check_docs.STATIC_DIR = Path(sys.argv[2])\n"
            "check_docs.CACHE_DIR = Path(sys.argv[3])\n"
            "check_docs.USER_CACHE_DIR = check_docs.CACHE_DIR.parent\n"
            "check_docs.VENV_DIR = Path(sys.argv[4])\n"
            "sys.exit(check_docs.main())\n"
        )
        env = dict(os.environ)
        env.update(
            {
                "LC_ALL": "C",
                "LANG": "C",
                "PYTHONUTF8": "0",
                "PYTHONCOERCECLOCALE": "0",
                "PYTHONIOENCODING": "ascii",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        proc = subprocess.run(
            [
                sys.executable, "-c", driver, str(SCRIPTS_DIR), str(fake_scripts),
                str(static_dir), str(cache_dir), str(self.root / "missing_venv"),
            ],
            capture_output=True, env=env, timeout=20,
        )
        stdout = proc.stdout.decode("utf-8", errors="strict")
        stderr = proc.stderr.decode("utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, f"stderr={stderr!r} stdout={stdout!r}")
        self.assertIn("无法连接镜像源", stdout)
        self.assertIn("[兜底]", stdout)
        self.assertEqual(stdout.strip().splitlines()[-1].encode("utf-8"), os.fsencode(static_dir))

    def test_check_docs_subprocess_calls_pass_explicit_utf8_encoding(self) -> None:
        fake_scripts = self.root / "scripts"
        fake_scripts.mkdir()
        shutil.copy2(SCRIPTS_DIR / "setup_env.py", fake_scripts / "setup_env.py")
        (fake_scripts / "crawl_docs.py").write_text("# stub\n", encoding="utf-8")
        cache_dir = self.root / "cache" / os.fsdecode("参考资料".encode("utf-8"))
        cache_dir.mkdir(parents=True)
        fail_proc = subprocess.CompletedProcess(args=[], returncode=1, stdout="[失败] 模拟错误\n", stderr="")

        with (
            mock.patch.object(check_docs, "SCRIPT_DIR", fake_scripts),
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"),
            mock.patch.object(check_docs, "check_venv", return_value=False),
            mock.patch.object(check_docs.subprocess, "run", return_value=fail_proc) as run_mock,
            redirect_stdout(io.StringIO()),
        ):
            self.assertIsNone(check_docs.ensure_venv())
            self.assertEqual(run_mock.call_args[1].get("encoding"), "utf-8")
            self.assertEqual(run_mock.call_args[1].get("errors"), "replace")

        with (
            mock.patch.object(check_docs, "SCRIPT_DIR", fake_scripts),
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"),
            mock.patch.object(check_docs, "ensure_venv", return_value=Path(sys.executable)),
            mock.patch.object(check_docs.subprocess, "run", return_value=fail_proc) as run_mock,
            redirect_stdout(io.TextIOWrapper(io.BytesIO(), encoding="utf-8")) as output,
        ):
            self.assertFalse(check_docs.run_crawl(cache_dir))
            output.flush()
            self.assertIn(os.fsencode(cache_dir), output.buffer.getvalue())
            self.assertEqual(run_mock.call_args[1].get("encoding"), "utf-8")
            self.assertEqual(run_mock.call_args[1].get("errors"), "replace")


class TestSetupEnvForceRollbackAndCleanup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.user_cache = self.root / "anolisa"
        self.user_cache.mkdir()
        self.venv_dir = self.user_cache / ".venv"
        self.cache_dir = self.user_cache / "skills" / "anolisa-guide" / "reference"

    def _run_main(self, argv: list[str], *, patches: dict) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        stack = [
            mock.patch.object(setup_env, "USER_CACHE_DIR", self.user_cache),
            mock.patch.object(setup_env, "VENV_DIR", self.venv_dir),
            mock.patch.object(setup_env, "CACHE_DIR", self.cache_dir),
            mock.patch.object(setup_env.sys, "argv", argv),
            *(mock.patch.object(setup_env, k, v) for k, v in patches.items()),
        ]
        with redirect_stdout(out), redirect_stderr(err):
            for p in stack:
                p.start()
            try:
                with self.assertRaises(SystemExit) as ctx:
                    setup_env.main()
            finally:
                for p in reversed(stack):
                    p.stop()
        return int(ctx.exception.code), out.getvalue(), err.getvalue()

    def test_force_restores_working_venv_when_create_venv_fails(self) -> None:
        _make_fake_venv(self.venv_dir, "original-working-venv")

        def failing_create() -> bool:
            (self.venv_dir / "bin").mkdir(parents=True, exist_ok=True)
            (self.venv_dir / "partial.tmp").write_text("broken", encoding="utf-8")
            return False

        rc, out, err = self._run_main(["setup_env.py", "--force"], patches={"create_venv": failing_create})
        self.assertEqual(rc, 1, f"out={out!r} err={err!r}")
        self.assertIn("[失败] 创建虚拟环境失败", err)
        self.assertEqual((self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"), "original-working-venv")
        self.assertFalse((self.venv_dir / "partial.tmp").exists())
        self.assertEqual(list(self.user_cache.glob("*.backup.*")), [])

    def test_force_restores_working_venv_when_install_dependencies_fails(self) -> None:
        _make_fake_venv(self.venv_dir, "working-before-pip-failure")

        def create_replacement() -> bool:
            _make_fake_venv(self.venv_dir, "half-built-venv")
            return True

        rc, out, err = self._run_main(
            ["setup_env.py", "--force"],
            patches={
                "create_venv": create_replacement,
                "install_dependencies": mock.Mock(return_value=False),
            },
        )
        self.assertEqual(rc, 1, f"out={out!r} err={err!r}")
        self.assertIn("[失败] 安装依赖失败", err)
        self.assertEqual((self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"), "working-before-pip-failure")
        self.assertEqual(list(self.user_cache.glob("*.backup.*")), [])

    def test_force_restores_working_venv_when_post_install_check_fails(self) -> None:
        _make_fake_venv(self.venv_dir, "working-before-import-failure")

        def create_replacement() -> bool:
            _make_fake_venv(self.venv_dir, "unimportable-venv")
            return True

        rc, out, err = self._run_main(
            ["setup_env.py", "--force"],
            patches={
                "check_venv": mock.Mock(side_effect=[False, False]),
                "create_venv": create_replacement,
                "install_dependencies": mock.Mock(return_value=True),
            },
        )
        self.assertEqual(rc, 1, f"out={out!r} err={err!r}")
        self.assertIn("无法导入虚拟环境依赖", err)
        self.assertNotIn("[失败]", out)
        self.assertEqual((self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"), "working-before-import-failure")
        self.assertEqual(list(self.user_cache.glob("*.backup.*")), [])

    def test_force_removes_backup_once_rebuild_succeeds(self) -> None:
        _make_fake_venv(self.venv_dir, "old-venv")

        def create_replacement() -> bool:
            _make_fake_venv(self.venv_dir, "new-venv")
            return True

        rc, out, err = self._run_main(
            ["setup_env.py", "--force"],
            patches={
                "check_venv": mock.Mock(side_effect=[False, True]),
                "create_venv": create_replacement,
                "install_dependencies": mock.Mock(return_value=True),
            },
        )
        self.assertEqual(rc, 0, f"out={out!r} err={err!r}")
        self.assertIn("[完成]", out)
        self.assertEqual((self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"), "new-venv")
        self.assertEqual(list(self.user_cache.glob("*.backup.*")), [])

    def test_force_refuses_to_touch_venv_when_cache_ancestor_is_symlink(self) -> None:
        _make_fake_venv(self.venv_dir, "keep-me")
        external = self.root / "external-skills"
        external.mkdir()
        _symlink_or_skip(self, self.user_cache / "skills", external, target_is_directory=True)
        create_mock = mock.Mock(return_value=True)
        rc, out, err = self._run_main(["setup_env.py", "--force"], patches={"create_venv": create_mock})
        self.assertEqual(rc, 1, f"out={out!r} err={err!r}")
        self.assertIn("[失败] 缓存路径不安全", err)
        self.assertEqual((self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"), "keep-me")
        create_mock.assert_not_called()

    def test_force_refuses_symlinked_backup_path_without_deleting_venv(self) -> None:
        _make_fake_venv(self.venv_dir, "preserve-existing")
        external_backup = self.root / "external-backup"
        external_backup.mkdir()
        backup_link = self.user_cache / f".{self.venv_dir.name}.backup.{os.getpid()}"
        _symlink_or_skip(self, backup_link, external_backup, target_is_directory=True)
        create_mock = mock.Mock(return_value=True)
        rc, out, err = self._run_main(["setup_env.py", "--force"], patches={"create_venv": create_mock})
        self.assertEqual(rc, 1, f"out={out!r} err={err!r}")
        self.assertIn("[失败] 无法清理旧虚拟环境", err)
        self.assertTrue((self.venv_dir / "sentinel.txt").is_file())
        create_mock.assert_not_called()

    def test_fresh_install_cleans_up_partial_venv_on_failure(self) -> None:
        for stage in ("create", "install", "verify"):
            with self.subTest(stage=stage):
                if self.venv_dir.exists():
                    shutil.rmtree(self.venv_dir)

                def create_partial() -> bool:
                    _make_fake_venv(self.venv_dir, "partial")
                    return stage != "create"

                rc, out, err = self._run_main(
                    ["setup_env.py"],
                    patches={
                        "create_venv": create_partial,
                        "install_dependencies": mock.Mock(return_value=(stage != "install")),
                        "check_venv": mock.Mock(return_value=False),
                    },
                )
                self.assertEqual(rc, 1, f"out={out!r} err={err!r}")
                self.assertFalse(self.venv_dir.exists(), f"partial venv left on {stage} failure")

    def test_non_force_failure_preserves_preexisting_directory(self) -> None:
        _make_fake_venv(self.venv_dir, "preexisting-broken")
        rc, out, err = self._run_main(
            ["setup_env.py"],
            patches={
                "check_venv": mock.Mock(return_value=False),
                "create_venv": mock.Mock(return_value=True),
                "install_dependencies": mock.Mock(return_value=False),
            },
        )
        self.assertEqual(rc, 1, f"out={out!r} err={err!r}")
        self.assertEqual((self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"), "preexisting-broken")

    def test_check_and_install_reject_directory_or_dangling_venv_python(self) -> None:
        (self.venv_dir / "bin" / "python").mkdir(parents=True)
        with (
            mock.patch.object(setup_env, "VENV_DIR", self.venv_dir),
            mock.patch.object(setup_env.subprocess, "run") as run_mock,
        ):
            self.assertFalse(setup_env.check_venv())
            self.assertFalse(setup_env.install_dependencies())
            run_mock.assert_not_called()

        (self.venv_dir / "bin" / "python").rmdir()
        _symlink_or_skip(self, self.venv_dir / "bin" / "python", self.root / "nonexistent-python")
        with (
            mock.patch.object(setup_env, "VENV_DIR", self.venv_dir),
            mock.patch.object(setup_env.subprocess, "run") as run_mock,
        ):
            self.assertFalse(setup_env.check_venv())
            self.assertFalse(setup_env.install_dependencies())
            run_mock.assert_not_called()


class TestCheckDocsFreshnessAndSymlinkPages(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)

    def test_check_freshness_rejects_partial_corrupted_or_unparseable_pages(self) -> None:
        docs_dir = self.root / "partial-corrupt"
        docs_dir.mkdir()
        now_stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        (docs_dir / "page0.md").write_text(f"# Valid\n\n> **爬取时间**: {now_stamp}\n", encoding="utf-8")
        for idx in range(1, 5):
            (docs_dir / f"page{idx}.md").write_text("", encoding="utf-8")
        for idx in range(5, 9):
            (docs_dir / f"page{idx}.md").write_text("# Missing header\n", encoding="utf-8")
        for idx in range(9, PAGE_COUNT):
            (docs_dir / f"page{idx}.md").write_bytes(b"\xff\xfe\x00invalid-utf8")

        fresh, msg = check_docs.check_freshness(docs_dir)
        self.assertIsNone(fresh, msg)
        self.assertIn("1/13", msg)

        twelve_dir = self.root / "twelve-valid"
        _write_pages(twelve_dir, f"> **爬取时间**: {now_stamp}", count=PAGE_COUNT - 1)
        (twelve_dir / "page12.md").write_text("> **爬取时间**: not-a-date\n", encoding="utf-8")
        fresh2, msg2 = check_docs.check_freshness(twelve_dir)
        self.assertIsNone(fresh2, msg2)
        self.assertIn("12/13", msg2)

    def test_check_freshness_ignores_md_subdirectories(self) -> None:
        docs_dir = self.root / "subdir-md"
        now_stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_pages(docs_dir, f"> **爬取时间**: {now_stamp}", count=PAGE_COUNT - 1)
        (docs_dir / "fake_page.md").mkdir()
        fresh, msg = check_docs.check_freshness(docs_dir)
        self.assertIsNone(fresh, msg)
        self.assertIn("12/13", msg)

    def test_check_freshness_rejects_symlinked_md_page_or_directory(self) -> None:
        docs_dir = self.root / "symlink-page"
        now_stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_pages(docs_dir, f"> **爬取时间**: {now_stamp}", count=PAGE_COUNT)

        regular_file = self.root / "not-a-dir"
        regular_file.write_text("plain file", encoding="utf-8")
        fresh_file, msg_file = check_docs.check_freshness(regular_file)
        self.assertIsNone(fresh_file, msg_file)
        self.assertIn("不是目录", msg_file)

        dir_link = self.root / "docs-link"
        _symlink_or_skip(self, dir_link, docs_dir, target_is_directory=True)
        fresh_link, msg_link = check_docs.check_freshness(dir_link)
        self.assertIsNone(fresh_link, msg_link)
        self.assertIn("符号链接", msg_link)

        external = self.root / "external.md"
        external.write_text(f"> **爬取时间**: {now_stamp}\n", encoding="utf-8")
        _symlink_or_skip(self, docs_dir / "injected.md", external)
        fresh_md, msg_md = check_docs.check_freshness(docs_dir)
        self.assertIsNone(fresh_md, msg_md)
        self.assertIn("符号链接", msg_md)

    def test_get_crawl_time_parses_bom_and_utc_z_suffix_and_rejects_symlink(self) -> None:
        for stamp, expected in (
            ("2026-10-02T12:00:00Z", datetime(2026, 10, 2, 12, 0, 0, tzinfo=timezone.utc)),
            ("2026-10-02T12:34:56z", datetime(2026, 10, 2, 12, 34, 56, tzinfo=timezone.utc)),
        ):
            with self.subTest(stamp=stamp):
                page = self.root / f"bom-{stamp.replace(':', '_')}.md"
                page.write_bytes(
                    f"\ufeff> **爬取时间**: {stamp} | **原文链接**: https://example.com\n".encode("utf-8")
                )
                self.assertEqual(check_docs.get_crawl_time(page), expected)

        legacy_page = self.root / "legacy-prefix.md"
        legacy_page.write_text("爬取: 2026-10-02T08:00:00Z | source\n", encoding="utf-8")
        self.assertEqual(
            check_docs.get_crawl_time(legacy_page),
            datetime(2026, 10, 2, 8, 0, 0, tzinfo=timezone.utc),
        )

        late_header = self.root / "late-header.md"
        late_header.write_text("\n" * 12 + "> **爬取时间**: 2026-10-02T12:00:00Z\n", encoding="utf-8")
        self.assertIsNone(check_docs.get_crawl_time(late_header))

        dir_md = self.root / "dir.md"
        dir_md.mkdir()
        self.assertIsNone(check_docs.get_crawl_time(dir_md))

        sym_md = self.root / "sym.md"
        _symlink_or_skip(self, sym_md, legacy_page)
        self.assertIsNone(check_docs.get_crawl_time(sym_md))

    def test_main_rejects_symlinked_static_dir_in_fresh_and_fallback_paths(self) -> None:
        real_static = self.root / "real-static"
        now_stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_pages(real_static, f"> **爬取时间**: {now_stamp}", count=PAGE_COUNT)
        static_link = self.root / "static-link"
        _symlink_or_skip(self, static_link, real_static, target_is_directory=True)

        cache_dir = self.root / "cache" / "reference"
        out = io.StringIO()
        with (
            mock.patch.object(check_docs, "STATIC_DIR", static_link),
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"),
            mock.patch.object(check_docs, "CACHE_DIR", cache_dir),
            mock.patch.object(check_docs, "run_crawl", return_value=False) as crawl_mock,
            redirect_stdout(out),
        ):
            rc = check_docs.main()
        self.assertEqual(rc, 1, out.getvalue())
        self.assertIn("静态文档路径不能是符号链接", out.getvalue())
        crawl_mock.assert_called_once_with(cache_dir)

    def test_main_rejects_unusable_offline_page_after_failed_refresh(self) -> None:
        static_dir = self.root / "static"
        static_dir.mkdir()
        cache_root = self.root / "cache"
        cases = {
            "empty": b"",
            "whitespace": b" \t\n",
            "bom only": b"\xef\xbb\xbf",
            "invalid tail": b"# Guide\n" + b"a" * 70000 + b"\xff",
        }
        for name, content in cases.items():
            with self.subTest(name=name):
                (static_dir / "guide.md").write_bytes(content)
                out = io.StringIO()
                with (
                    mock.patch.object(check_docs, "STATIC_DIR", static_dir),
                    mock.patch.object(check_docs, "USER_CACHE_DIR", cache_root),
                    mock.patch.object(check_docs, "CACHE_DIR", cache_root / "reference"),
                    mock.patch.object(check_docs, "run_crawl", return_value=False) as crawl,
                    redirect_stdout(out),
                ):
                    rc = check_docs.main([])
                crawl.assert_called_once()
                self.assertEqual(rc, 1, out.getvalue())
                self.assertNotIn("[兜底]", out.getvalue())

    def test_offline_fallback_accepts_one_readable_page_without_timestamp(self) -> None:
        (self.root / "broken.md").write_bytes(b"\xff")
        (self.root / "empty.md").touch()
        (self.root / "guide.md").write_text("# 离线帮助\n", encoding="utf-8-sig")
        self.assertTrue(check_docs._has_usable_static_fallback(self.root))

    def test_offline_fallback_skips_unreadable_page(self) -> None:
        (self.root / "guide.md").write_text("# Guide\n", encoding="utf-8")
        with mock.patch.object(Path, "open", side_effect=PermissionError):
            self.assertFalse(check_docs._has_usable_static_fallback(self.root))

    def test_main_rejects_static_fallback_with_only_symlinked_or_dir_md_entries(self) -> None:
        static_dir = self.root / "static-unsafe"
        static_dir.mkdir()
        (static_dir / "folder.md").mkdir()
        external = self.root / "outside.md"
        external.write_text("# Outside\n", encoding="utf-8")
        _symlink_or_skip(self, static_dir / "linked.md", external)

        cache_dir = self.root / "cache" / "reference"
        out = io.StringIO()
        with (
            mock.patch.object(check_docs, "STATIC_DIR", static_dir),
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"),
            mock.patch.object(check_docs, "CACHE_DIR", cache_dir),
            mock.patch.object(check_docs, "run_crawl", return_value=False),
            redirect_stdout(out),
        ):
            rc = check_docs.main()
        self.assertEqual(rc, 1, out.getvalue())
        self.assertNotIn("[兜底]", out.getvalue())

    def test_main_rejects_static_fallback_when_any_md_entry_is_symlink(self) -> None:
        static_dir = self.root / "static-mixed-symlink"
        now_stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_pages(static_dir, f"> **爬取时间**: {now_stamp}", count=PAGE_COUNT - 1)
        external = self.root / "outside.md"
        external.write_text(f"# Outside\n\n> **爬取时间**: {now_stamp}\n", encoding="utf-8")
        _symlink_or_skip(self, static_dir / f"page{PAGE_COUNT - 1}.md", external)

        cache_dir = self.root / "cache" / "reference"
        out = io.StringIO()
        with (
            mock.patch.object(check_docs, "STATIC_DIR", static_dir),
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"),
            mock.patch.object(check_docs, "CACHE_DIR", cache_dir),
            mock.patch.object(check_docs, "run_crawl", return_value=False),
            redirect_stdout(out),
        ):
            rc = check_docs.main()
        self.assertEqual(rc, 1, out.getvalue())
        self.assertIn("存在符号链接文档", out.getvalue())
        self.assertNotIn("[兜底]", out.getvalue())
        self.assertNotIn(str(static_dir), out.getvalue())

    def test_main_handles_non_directory_static_or_cache_paths(self) -> None:
        static_file = self.root / "static-file"
        static_file.write_text("not a directory", encoding="utf-8")
        cache_dir = self.root / "cache" / "reference"
        now_stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_pages(cache_dir, f"> **爬取时间**: {now_stamp}", count=PAGE_COUNT)

        out = io.StringIO()
        with (
            mock.patch.object(check_docs, "STATIC_DIR", static_file),
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"),
            mock.patch.object(check_docs, "CACHE_DIR", cache_dir),
            mock.patch.object(check_docs, "run_crawl") as crawl_mock,
            redirect_stdout(out),
        ):
            rc = check_docs.main()
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("静态文档路径不是目录", out.getvalue())
        self.assertEqual(out.getvalue().strip().splitlines()[-1], str(cache_dir))
        crawl_mock.assert_not_called()

        static_dir = self.root / "static"
        old_stamp = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_pages(static_dir, f"> **爬取时间**: {old_stamp}", count=PAGE_COUNT)
        cache_file = self.root / "cache2" / "reference"
        cache_file.parent.mkdir(parents=True)
        cache_file.write_text("blocking file", encoding="utf-8")

        out2 = io.StringIO()
        with (
            mock.patch.object(check_docs, "STATIC_DIR", static_dir),
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache2"),
            mock.patch.object(check_docs, "CACHE_DIR", cache_file),
            mock.patch.object(check_docs, "run_crawl") as crawl_mock2,
            redirect_stdout(out2),
        ):
            rc2 = check_docs.main()
        self.assertEqual(rc2, 0, out2.getvalue())
        self.assertIn("缓存路径不是目录", out2.getvalue())
        self.assertEqual(out2.getvalue().strip().splitlines()[-1], str(static_dir))
        crawl_mock2.assert_not_called()


class TestCheckDocsSubprocessDiagnosticsAndGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.scripts_dir = self.root / "scripts"
        self.scripts_dir.mkdir()

    def test_ensure_venv_surfaces_stdout_or_fallback_and_handles_timeout(self) -> None:
        shutil.copy2(SCRIPTS_DIR / "setup_env.py", self.scripts_dir / "setup_env.py")
        cases = [
            (subprocess.CompletedProcess(args=[], returncode=1, stdout="[失败] 安装依赖失败\n", stderr=""), "安装依赖失败"),
            (subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""), "虚拟环境验证未通过"),
        ]
        for proc, expected in cases:
            with self.subTest(expected=expected):
                out = io.StringIO()
                with (
                    mock.patch.object(check_docs, "SCRIPT_DIR", self.scripts_dir),
                    mock.patch.object(check_docs, "check_venv", return_value=False),
                    mock.patch.object(check_docs.subprocess, "run", return_value=proc),
                    redirect_stdout(out),
                ):
                    self.assertIsNone(check_docs.ensure_venv())
                self.assertIn(expected, out.getvalue())

        out_to = io.StringIO()
        with (
            mock.patch.object(check_docs, "SCRIPT_DIR", self.scripts_dir),
            mock.patch.object(check_docs, "check_venv", return_value=False),
            mock.patch.object(
                check_docs.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["python", "setup_env.py"], timeout=120),
            ),
            redirect_stdout(out_to),
        ):
            self.assertIsNone(check_docs.ensure_venv())
        self.assertIn("[超时]", out_to.getvalue())

    def test_ensure_venv_and_check_venv_reject_unsafe_paths(self) -> None:
        (self.scripts_dir / "setup_env.py").mkdir()
        with (
            mock.patch.object(check_docs, "SCRIPT_DIR", self.scripts_dir),
            mock.patch.object(check_docs, "check_venv", return_value=False),
            mock.patch.object(check_docs.subprocess, "run") as run_mock,
            redirect_stdout(io.StringIO()),
        ):
            self.assertIsNone(check_docs.ensure_venv())
            run_mock.assert_not_called()

        venv_dir = self.root / "venv"
        (venv_dir / "bin" / "python").mkdir(parents=True)
        with (
            mock.patch.object(check_docs, "VENV_DIR", venv_dir),
            mock.patch.object(check_docs.subprocess, "run") as run_mock,
        ):
            self.assertFalse(check_docs.check_venv())
            run_mock.assert_not_called()

        (self.scripts_dir / "setup_env.py").rmdir()
        outside = self.root / "outside_setup.py"
        outside.write_text("print('hi')\n", encoding="utf-8")
        _symlink_or_skip(self, self.scripts_dir / "setup_env.py", outside)
        with (
            mock.patch.object(check_docs, "SCRIPT_DIR", self.scripts_dir),
            mock.patch.object(check_docs, "check_venv", return_value=False),
            mock.patch.object(check_docs.subprocess, "run") as run_mock,
            redirect_stdout(io.StringIO()),
        ):
            self.assertIsNone(check_docs.ensure_venv())
            run_mock.assert_not_called()

        (venv_dir / "bin" / "python").rmdir()
        _symlink_or_skip(self, venv_dir / "bin" / "python", self.root / "missing-py")
        with (
            mock.patch.object(check_docs, "VENV_DIR", venv_dir),
            mock.patch.object(check_docs.subprocess, "run") as run_mock,
        ):
            self.assertFalse(check_docs.check_venv())
            run_mock.assert_not_called()

    def test_run_crawl_surfaces_stdout_or_exit_code_when_stderr_is_empty(self) -> None:
        shutil.copy2(SCRIPTS_DIR / "setup_env.py", self.scripts_dir / "setup_env.py")
        (self.scripts_dir / "crawl_docs.py").write_text("# stub\n", encoding="utf-8")
        output_dir = self.root / "cache" / "reference"
        output_dir.mkdir(parents=True)
        for proc, expected in (
            (subprocess.CompletedProcess(args=[], returncode=2, stdout="[错误] 远端返回 503\n", stderr=""), "远端返回 503"),
            (subprocess.CompletedProcess(args=[], returncode=7, stdout="", stderr=""), "退出码 7"),
        ):
            with self.subTest(expected=expected):
                out = io.StringIO()
                with (
                    mock.patch.object(check_docs, "SCRIPT_DIR", self.scripts_dir),
                    mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"),
                    mock.patch.object(check_docs, "ensure_venv", return_value=Path(sys.executable)),
                    mock.patch.object(check_docs.subprocess, "run", return_value=proc),
                    redirect_stdout(out),
                ):
                    self.assertFalse(check_docs.run_crawl(output_dir))
                self.assertIn(expected, out.getvalue())

    def test_run_crawl_rejects_symlinked_script_and_symlinked_output_dir(self) -> None:
        outside_script = self.root / "outside_crawl.py"
        outside_script.write_text("print('hi')\n", encoding="utf-8")
        _symlink_or_skip(self, self.scripts_dir / "crawl_docs.py", outside_script)
        real_out = self.root / "cache" / "reference"
        real_out.mkdir(parents=True)
        with (
            mock.patch.object(check_docs, "SCRIPT_DIR", self.scripts_dir),
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"),
            mock.patch.object(check_docs, "ensure_venv", return_value=Path(sys.executable)),
            mock.patch.object(check_docs.subprocess, "run") as run_mock,
            redirect_stdout(io.StringIO()),
        ):
            self.assertFalse(check_docs.run_crawl(real_out))
            run_mock.assert_not_called()

        (self.scripts_dir / "crawl_docs.py").unlink()
        (self.scripts_dir / "crawl_docs.py").write_text("# stub\n", encoding="utf-8")
        link_out = self.root / "cache" / "reference-link"
        _symlink_or_skip(self, link_out, real_out, target_is_directory=True)
        with (
            mock.patch.object(check_docs, "SCRIPT_DIR", self.scripts_dir),
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"),
            mock.patch.object(check_docs, "ensure_venv") as ensure_mock,
            mock.patch.object(check_docs.subprocess, "run") as run_mock,
            redirect_stdout(io.StringIO()),
        ):
            self.assertFalse(check_docs.run_crawl(link_out))
            ensure_mock.assert_not_called()
            run_mock.assert_not_called()

    def test_run_crawl_rejects_non_file_or_symlink_setup_env_when_venv_ready(self) -> None:
        (self.scripts_dir / "crawl_docs.py").write_text("# stub\n", encoding="utf-8")
        venv_dir = self.root / "cache" / ".venv"
        _make_fake_venv(venv_dir)
        output_dir = self.root / "cache" / "reference"
        output_dir.mkdir(parents=True)

        (self.scripts_dir / "setup_env.py").mkdir()
        with (
            mock.patch.object(check_docs, "SCRIPT_DIR", self.scripts_dir),
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"),
            mock.patch.object(check_docs, "VENV_DIR", venv_dir),
            mock.patch.object(check_docs, "check_venv", return_value=True),
            mock.patch.object(check_docs.subprocess, "run") as run_mock,
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(RuntimeError):
                check_docs._load_setup_env_module()
            self.assertFalse(check_docs.run_crawl(output_dir))
            run_mock.assert_not_called()

        (self.scripts_dir / "setup_env.py").rmdir()
        marker = self.root / "external_setup_ran.txt"
        outside_setup = self.root / "outside_setup.py"
        outside_setup.write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran', encoding='utf-8')\n",
            encoding="utf-8",
        )
        _symlink_or_skip(self, self.scripts_dir / "setup_env.py", outside_setup)

        out = io.StringIO()
        with (
            mock.patch.object(check_docs, "SCRIPT_DIR", self.scripts_dir),
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"),
            mock.patch.object(check_docs, "VENV_DIR", venv_dir),
            mock.patch.object(check_docs, "check_venv", return_value=True),
            mock.patch.object(check_docs.subprocess, "run") as run_mock,
            redirect_stdout(out),
        ):
            with self.assertRaises(RuntimeError):
                check_docs._load_setup_env_module()
            self.assertFalse(check_docs.run_crawl(output_dir))
            run_mock.assert_not_called()
        self.assertFalse(marker.exists(), "external setup_env target must not be executed")
        self.assertIn("符号链接", out.getvalue())


if __name__ == "__main__":
    unittest.main()
