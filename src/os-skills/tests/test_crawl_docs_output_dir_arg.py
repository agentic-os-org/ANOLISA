"""Regression tests for --output-dir CLI argument validation in crawl_docs.py.

Previously, ``main()`` checked ``if args.output_dir:`` using string truthiness
instead of ``if args.output_dir is not None:``. As a result:

1. ``--output-dir ""`` silently fell back to ``_resolve_default_output_dir()``
   and exited ``0`` after writing into the user's cache directory.
2. Whitespace-only values such as ``--output-dir "   "`` or ``"\\t\\n"`` passed
   truthiness and created literal whitespace directories in the working dir.
3. Embedded NUL bytes such as ``--output-dir "bad\\x00dir"`` bypassed
   ``except OSError`` and crashed with an unhandled ``ValueError`` traceback at
   ``Path.mkdir()``.

These offline tests use only the Python standard library so CI and isolated
verification environments can execute them without third-party dependencies.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import runpy
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

# Avoid writing .pyc files into tracked skill directories (keeps raw packaging tests clean).
sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"


def _build_stub_modules():
    stubs = {}
    for mod_name, attrs in (
        ("requests", {"HTTPError": RuntimeError, "get": None}),
        ("bs4", {"BeautifulSoup": lambda *_args, **_kwargs: None}),
        ("markdownify", {"markdownify": lambda text, **_kwargs: text}),
    ):
        if mod_name not in sys.modules:
            try:
                __import__(mod_name)
            except ImportError:
                mod = types.ModuleType(mod_name)
                mod.__dict__.update(attrs)
                stubs[mod_name] = mod
    return stubs


def _load_crawl_docs():
    with mock.patch.dict(sys.modules, _build_stub_modules()):
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_output_dir_arg_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


def _make_dirs(td: str):
    root = Path(td).resolve()
    workdir, home_dir = root / "work", root / "home"
    workdir.mkdir(); home_dir.mkdir()
    return root, workdir, home_dir


class CrawlDocsOutputDirArgValidationTests(unittest.TestCase):
    """Verify --output-dir rejects blank, whitespace-only, and NUL inputs cleanly."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = _load_crawl_docs()

    def _run_main_isolated(self, workdir: Path, home_dir: Path, argv):
        stdout, stderr, captured_dirs, old_cwd = io.StringIO(), io.StringIO(), [], os.getcwd()

        def _fake_crawl(ref_dir: Path):
            captured_dirs.append(Path(ref_dir))
            return {"total_docs": 1, "success_count": 1, "failed_count": 0, "results": []}

        try:
            os.chdir(workdir)
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(Path, "home", return_value=home_dir))
                resolve_default_mock = stack.enter_context(mock.patch.object(self.crawl_docs, "_resolve_default_output_dir", wraps=self.crawl_docs._resolve_default_output_dir))
                load_lock_mock = stack.enter_context(mock.patch.object(self.crawl_docs, "_load_dir_lock_helpers", wraps=self.crawl_docs._load_dir_lock_helpers))
                crawl_mock = stack.enter_context(mock.patch.object(self.crawl_docs, "crawl_all_docs", side_effect=_fake_crawl))
                stack.enter_context(contextlib.redirect_stdout(stdout))
                stack.enter_context(contextlib.redirect_stderr(stderr))
                rc = self.crawl_docs.main(argv)
        finally:
            os.chdir(old_cwd)
        return {
            "rc": rc, "stdout": stdout.getvalue(), "stderr": stderr.getvalue(),
            "captured_dirs": captured_dirs, "resolve_default_mock": resolve_default_mock,
            "load_lock_mock": load_lock_mock, "crawl_mock": crawl_mock,
        }

    def _assert_rejected_without_side_effects(self, res: dict, workdir: Path, home_dir: Path, label: str) -> None:
        self.assertEqual(res["rc"], 1, f"{label}: main() must fail with exit code 1")
        self.assertIn("--output-dir", res["stderr"], f"{label}: stderr diagnostic must identify --output-dir")
        self.assertNotIn("Traceback", res["stderr"], f"{label}: stderr must not contain an unhandled traceback")
        self.assertNotIn("\x00", res["stderr"], f"{label}: stderr diagnostic must not echo raw NUL bytes")
        self.assertEqual(res["stdout"], "", f"{label}: stdout must remain empty on argument rejection")
        res["resolve_default_mock"].assert_not_called()
        res["load_lock_mock"].assert_not_called()
        res["crawl_mock"].assert_not_called()
        self.assertEqual(list(workdir.iterdir()), [], f"{label}: must not create any directory or file in cwd")
        self.assertFalse((home_dir / ".cache").exists(), f"{label}: must not fall back to creating ~/.cache")

    def test_empty_output_dir_rejected_without_default_fallback(self) -> None:
        for argv in (["--output-dir", ""], ["--output-dir="]):
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as td:
                _, workdir, home_dir = _make_dirs(td)
                self._assert_rejected_without_side_effects(self._run_main_isolated(workdir, home_dir, argv), workdir, home_dir, f"argv={argv!r}")

    def test_whitespace_only_output_dir_rejected_without_creating_cwd_dir(self) -> None:
        for raw_value in (" ", "   ", "\t", "\n", "\t\n ", "\r\v\f"):
            with self.subTest(output_dir=repr(raw_value)), tempfile.TemporaryDirectory() as td:
                _, workdir, home_dir = _make_dirs(td)
                self._assert_rejected_without_side_effects(self._run_main_isolated(workdir, home_dir, ["--output-dir", raw_value]), workdir, home_dir, f"whitespace={raw_value!r}")

    def test_nul_byte_output_dir_rejected_without_value_error_traceback(self) -> None:
        for raw_value in ("\x00", "bad\x00dir", "/tmp/anolisa\x00reference", " \x00 "):
            with self.subTest(output_dir=repr(raw_value)), tempfile.TemporaryDirectory() as td:
                _, workdir, home_dir = _make_dirs(td)
                self._assert_rejected_without_side_effects(self._run_main_isolated(workdir, home_dir, ["--output-dir", raw_value]), workdir, home_dir, f"nul={raw_value!r}")

    def test_valid_explicit_output_dir_and_spaces_in_name_succeed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root, workdir, home_dir = _make_dirs(td)
            for label, arg_value, expected_path in (
                ("absolute_new_dir", str(root / "explicit-out"), root / "explicit-out"),
                ("relative_nested_dir", "nested/docs-out", workdir / "nested" / "docs-out"),
                ("embedded_space_dir", "guide docs", workdir / "guide docs"),
            ):
                with self.subTest(case=label):
                    res = self._run_main_isolated(workdir, home_dir, ["--output-dir", arg_value])
                    expected_abs = Path(os.path.abspath(os.fspath(expected_path)))
                    self.assertEqual((res["rc"], res["stderr"], res["captured_dirs"]), (0, "", [expected_abs]))
                    self.assertTrue(expected_abs.is_dir(), f"{label}: output directory must be created")
                    res["resolve_default_mock"].assert_not_called(); res["load_lock_mock"].assert_called_once(); res["crawl_mock"].assert_called_once()

    def test_omitted_output_dir_uses_default_cache_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, workdir, home_dir = _make_dirs(td)
            expected = Path(os.path.abspath(os.fspath(home_dir / ".cache" / "anolisa" / "skills" / "anolisa-guide" / "reference")))
            res = self._run_main_isolated(workdir, home_dir, [])
            self.assertEqual(res["rc"], 0, "omitting --output-dir must succeed using default cache dir")
            self.assertEqual(res["stderr"], "")
            self.assertEqual(res["captured_dirs"], [expected])
            self.assertTrue(expected.is_dir(), "default user cache directory must be created when omitted")
            res["resolve_default_mock"].assert_called_once()
            res["crawl_mock"].assert_called_once()

    def test_script_entrypoint_exits_one_on_invalid_output_dir(self) -> None:
        for bad_value in ("", "   ", "\t\n", "bad\x00dir"):
            with self.subTest(output_dir=repr(bad_value)), tempfile.TemporaryDirectory() as td:
                _, workdir, home_dir = _make_dirs(td)
                stdout, stderr, old_cwd = io.StringIO(), io.StringIO(), os.getcwd()
                try:
                    os.chdir(workdir)
                    with contextlib.ExitStack() as stack:
                        for ctx in (
                            mock.patch.dict(sys.modules, _build_stub_modules()),
                            mock.patch.object(Path, "home", return_value=home_dir),
                            mock.patch.object(sys, "argv", [str(SCRIPT), "--output-dir", bad_value]),
                            contextlib.redirect_stdout(stdout),
                            contextlib.redirect_stderr(stderr),
                        ):
                            stack.enter_context(ctx)
                        with self.assertRaises(SystemExit) as cm:
                            runpy.run_path(str(SCRIPT), run_name="__main__")
                finally:
                    os.chdir(old_cwd)
                self.assertEqual(cm.exception.code, 1, f"__main__ must exit 1 for --output-dir={bad_value!r}")
                self.assertTrue("--output-dir" in stderr.getvalue() and "Traceback" not in stderr.getvalue() and stdout.getvalue() == "")
                self.assertEqual(list(workdir.iterdir()), [], "__main__ must not create dirs in cwd on invalid arg")
                self.assertFalse((home_dir / ".cache").exists(), "__main__ must not fall back to default ~/.cache")

    def test_valid_output_dir_reports_clean_error_when_lock_helper_load_fails(self) -> None:
        for label, exc in (
            ("missing_setup_env", FileNotFoundError(2, "No such file or directory", "setup_env.py")),
            ("unreadable_setup_env", PermissionError(13, "Permission denied", "setup_env.py")),
            ("missing_loader_spec", ImportError("无法加载目录锁辅助模块: setup_env.py")),
            ("missing_helper_attr", AttributeError("module 'setup_env' has no attribute 'acquire_dir_lock'")),
            ("corrupt_syntax", SyntaxError("invalid syntax in setup_env.py")),
            ("import_runtime_error", RuntimeError("setup_env initialization failed")),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                _, workdir, home_dir = _make_dirs(td)
                with mock.patch.object(self.crawl_docs, "_load_dir_lock_helpers", side_effect=exc):
                    res = self._run_main_isolated(workdir, home_dir, ["--output-dir", "nested/lock-fail-out"])
                self.assertEqual((res["rc"], res["stdout"]), (1, ""), f"{label}: main() must exit 1 with empty stdout")
                self.assertTrue("错误: 无法加载目录锁辅助模块:" in res["stderr"] and "Traceback" not in res["stderr"])
                res["crawl_mock"].assert_not_called()
                self.assertEqual(list(workdir.iterdir()), [], f"{label}: must not create --output-dir before helpers load")


def _blocked_crawl_libs(root):
    """Create stub packages that fail to import, as on a host without the crawl libraries."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for name in ("markdownify", "requests", "bs4"):
        package = root / name
        package.mkdir(exist_ok=True)
        (package / "__init__.py").write_text(
            "raise ImportError('blocked %s')\n" % name, encoding="utf-8"
        )
    return root


class CrawlDocsHelpWithoutDependenciesTests(unittest.TestCase):
    """--help and argument errors must not need requests, bs4, or markdownify."""

    def _cli(self, args, root):
        import subprocess

        blocked = _blocked_crawl_libs(Path(root) / "blocked-libs")
        env = {**os.environ, "PYTHONPATH": str(blocked), "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_help_prints_usage_when_crawl_libraries_are_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            for flag in ("--help", "-h"):
                with self.subTest(flag=flag):
                    proc = self._cli([flag], Path(td).resolve())
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn("--output-dir", proc.stdout)
                    self.assertNotIn("Traceback", proc.stderr)

    def test_unknown_option_is_a_usage_error_when_crawl_libraries_are_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc = self._cli(["--no-such-option"], Path(td).resolve())
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn("usage:", proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)

    def test_invalid_output_dir_is_reported_before_missing_libraries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            proc = self._cli(["--output-dir", "   "], root)
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertIn("--output-dir", proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)

    def test_real_crawl_without_libraries_reports_missing_dependency_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            out = root / "crawl-out"
            proc = self._cli(["--output-dir", str(out)], root)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("缺少爬取依赖", proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
            self.assertFalse(out.exists())

    def test_module_import_succeeds_when_crawl_libraries_are_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            blocked = _blocked_crawl_libs(root / "blocked-libs")
            import subprocess

            proc = subprocess.run(
                [sys.executable, "-B", "-c",
                 "import runpy, sys; runpy.run_path(sys.argv[1], run_name='crawl_import_probe')",
                 str(SCRIPT)],
                env={**os.environ, "PYTHONPATH": str(blocked)},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
