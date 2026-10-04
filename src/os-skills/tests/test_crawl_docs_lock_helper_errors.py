#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for guarded lock-helper loading in anolisa-guide/scripts/crawl_docs.py.

Previously, ``crawl_docs.main()`` invoked ``_load_dir_lock_helpers()`` outside its
``try/except`` block and ``_load_dir_lock_helpers()`` passed ``spec`` directly to
``importlib.util.module_from_spec()`` without validating ``spec`` or ``spec.loader``.
When sibling ``setup_env.py`` was missing, unreadable, syntactically corrupt, missing
expected lock-helper attributes, or failed module-spec construction, ``crawl_docs.py``
aborted with an unhandled Python traceback instead of printing an actionable ``错误:``
diagnostic to stderr and returning exit code ``1``.
"""

from __future__ import annotations

import contextlib, errno, importlib.util, io, os, shutil, subprocess, sys, tempfile, types, unittest
from pathlib import Path
from unittest import mock

# Must precede local script loading so no __pycache__ is written into tracked skill directories.
sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
CRAWL_SCRIPT, SETUP_SCRIPT = SCRIPTS_DIR / "crawl_docs.py", SCRIPTS_DIR / "setup_env.py"


def _build_stub_modules():
    """Return lightweight in-memory stubs for optional crawler dependencies when absent."""
    stubs = {}
    for mod_name, attrs in (("requests", {"HTTPError": RuntimeError, "get": None}), ("bs4", {"BeautifulSoup": lambda *_a, **_kw: None}), ("markdownify", {"markdownify": lambda text, **_kw: text})):
        if mod_name not in sys.modules:
            try:
                __import__(mod_name)
            except ImportError:
                mod = types.ModuleType(mod_name)
                mod.__dict__.update(attrs)
                stubs[mod_name] = mod
    return stubs


def _write_subprocess_stubs(stub_dir: Path) -> None:
    """Write minimal stub packages for offline CLI subprocess execution of crawl_docs.py."""
    stub_dir.mkdir(parents=True, exist_ok=True)
    for name, body in (("requests.py", "class HTTPError(RuntimeError): pass\n"), ("bs4.py", "class BeautifulSoup: pass\n"), ("markdownify.py", "def markdownify(text, **_kw): return text\n")):
        (stub_dir / name).write_text(body, encoding="utf-8")


def _load_crawl_docs_from(script_path: Path, module_name: str):
    """Load an isolated copy of crawl_docs.py from ``script_path`` with stubbed third-party deps."""
    with mock.patch.dict(sys.modules, _build_stub_modules()):
        spec = importlib.util.spec_from_file_location(module_name, script_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


class CrawlDocsLockHelperErrorTests(unittest.TestCase):
    """Verify crawl_docs.py degrades cleanly when setup_env.py lock helpers cannot be loaded."""

    def _stage_scripts(self, root: Path, *, include_setup: bool = True, setup_content=None) -> Path:
        scripts_dir = root / "skill" / "scripts"
        scripts_dir.mkdir(parents=True)
        shutil.copy2(CRAWL_SCRIPT, scripts_dir / "crawl_docs.py")
        shutil.copy2(SCRIPTS_DIR / "doc_manifest.py", scripts_dir / "doc_manifest.py")
        if setup_content is not None:
            (scripts_dir / "setup_env.py").write_text(setup_content, encoding="utf-8")
        elif include_setup:
            shutil.copy2(SETUP_SCRIPT, scripts_dir / "setup_env.py")
        return scripts_dir

    def _invoke_main(self, crawl_mod, argv, extra_patches=()):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            crawl_mock = stack.enter_context(mock.patch.object(crawl_mod, "crawl_all_docs"))
            for ctx in (*extra_patches, contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
                stack.enter_context(ctx)
            rc = crawl_mod.main(argv)
        return rc, stdout.getvalue(), stderr.getvalue(), crawl_mock

    def _assert_clean_helper_failure(self, rc: int, out: str, err: str, crawl_mock, out_dir: Path, label: str) -> None:
        self.assertEqual(rc, 1, f"{label}: main() must return exit code 1 when lock helpers fail to load")
        self.assertIn("错误: 无法加载目录锁辅助模块:", err, f"{label}: stderr must contain actionable Chinese error")
        self.assertNotIn("Traceback", err, f"{label}: stderr must never expose an unhandled Python traceback")
        self.assertEqual(out, "", f"{label}: stdout must remain empty when helper loading fails")
        crawl_mock.assert_not_called()
        self.assertFalse(out_dir.exists(), f"{label}: output directory must not be created before helpers load")

    def test_missing_setup_env_returns_one_without_creating_output_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            crawl_mod = _load_crawl_docs_from(self._stage_scripts(root, include_setup=False) / "crawl_docs.py", "crawl_docs_missing_setup")
            out_dir, home_dir = root / "explicit-output", root / "fresh-home"
            home_dir.mkdir()
            default_cache = home_dir / ".cache" / "anolisa" / "skills" / "anolisa-guide" / "reference"
            self._assert_clean_helper_failure(*self._invoke_main(crawl_mod, ["--output-dir", str(out_dir)]), out_dir, "missing_setup_explicit")
            self._assert_clean_helper_failure(*self._invoke_main(crawl_mod, [], (mock.patch.object(Path, "home", return_value=home_dir),)), default_cache, "missing_setup_default")

    def test_unreadable_setup_env_mocked_permission_error_returns_one(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            scripts_dir = self._stage_scripts(root, include_setup=True)
            crawl_mod = _load_crawl_docs_from(scripts_dir / "crawl_docs.py", "crawl_docs_mocked_perm")
            out_dir, perm_err = root / "perm-denied-out", PermissionError(errno.EACCES, "Permission denied", str(scripts_dir / "setup_env.py"))
            rc, out, err, crawl_mock = self._invoke_main(crawl_mod, ["--output-dir", str(out_dir)], (mock.patch.object(crawl_mod, "_load_dir_lock_helpers", side_effect=perm_err),))
            self._assert_clean_helper_failure(rc, out, err, crawl_mock, out_dir, "mocked_permission_error")
            self.assertIn("Permission denied", err, "stderr must preserve the underlying PermissionError message")

    @unittest.skipUnless(os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0, "Requires non-root POSIX permissions")
    def test_unreadable_setup_env_real_posix_0000_returns_one(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            scripts_dir = self._stage_scripts(root, include_setup=True)
            setup_copy, out_dir = scripts_dir / "setup_env.py", root / "posix-0000-out"
            crawl_mod = _load_crawl_docs_from(scripts_dir / "crawl_docs.py", "crawl_docs_posix_0000")
            setup_copy.chmod(0o000)
            try:
                res = self._invoke_main(crawl_mod, ["--output-dir", str(out_dir)])
            finally:
                setup_copy.chmod(0o644)
            self._assert_clean_helper_failure(*res, out_dir, "real_posix_0000_setup_env")

    def test_corrupt_or_incomplete_setup_env_returns_one_without_traceback(self) -> None:
        for label, content in (
            ("syntax_error", "def broken_syntax(:\n    return None\n"),
            ("missing_acquire_dir_lock", "def release_dir_lock(_fd): pass\ndef inherited_dir_lock_matches(_d): return False\n"),
            ("missing_release_dir_lock", "def acquire_dir_lock(_d, timeout=0): return -1, False\ndef inherited_dir_lock_matches(_d): return False\n"),
            ("missing_inherited_matcher", "def acquire_dir_lock(_d, timeout=0): return -1, False\ndef release_dir_lock(_fd): pass\n"),
            ("import_error_in_setup", "raise ImportError('missing setup helper dependency')\n"),
            ("runtime_error_in_setup", "raise RuntimeError('corrupted setup_env state')\n"),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                crawl_mod = _load_crawl_docs_from(self._stage_scripts(root, setup_content=content) / "crawl_docs.py", f"crawl_docs_{label}")
                out_dir = root / f"out-{label}"
                self._assert_clean_helper_failure(*self._invoke_main(crawl_mod, ["--output-dir", str(out_dir)]), out_dir, label)

    def test_null_spec_or_null_loader_raises_import_error_and_main_returns_one(self) -> None:
        for label, spec_value in (("spec_is_none", None), ("loader_is_none", types.SimpleNamespace(loader=None))):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                crawl_mod = _load_crawl_docs_from(self._stage_scripts(root, include_setup=True) / "crawl_docs.py", f"crawl_docs_{label}")
                out_dir = root / f"out-{label}"
                with mock.patch("importlib.util.spec_from_file_location", return_value=spec_value):
                    with self.assertRaises(ImportError) as ctx:
                        crawl_mod._load_dir_lock_helpers()
                    self.assertTrue("无法加载目录锁辅助模块" in str(ctx.exception) and "setup_env.py" in str(ctx.exception))
                    res = self._invoke_main(crawl_mod, ["--output-dir", str(out_dir)])
                self._assert_clean_helper_failure(*res, out_dir, label)

    def test_cli_subprocess_with_missing_or_corrupt_setup_env_exits_one_cleanly(self) -> None:
        for label, content in (("missing_setup_env", None), ("corrupt_setup_env", "def invalid(:\n    pass\n")):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                scripts_dir, stub_dir, out_dir = self._stage_scripts(root, include_setup=False, setup_content=content), root / "stubs", root / f"cli-out-{label}"
                _write_subprocess_stubs(stub_dir)
                env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(stub_dir) + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")}
                proc = subprocess.run([sys.executable, "-B", str(scripts_dir / "crawl_docs.py"), "--output-dir", str(out_dir)], cwd=str(root), env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.returncode, 1, f"{label}: CLI must exit 1, got {proc.returncode}; stderr={proc.stderr!r}")
                self.assertTrue("错误: 无法加载目录锁辅助模块:" in proc.stderr and "Traceback" not in proc.stderr and proc.stdout == "" and not out_dir.exists())

    def test_control_valid_setup_env_loads_helpers_and_invokes_crawl_all_docs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            crawl_mod = _load_crawl_docs_from(self._stage_scripts(root, include_setup=True) / "crawl_docs.py", "crawl_docs_valid_control")
            helpers = crawl_mod._load_dir_lock_helpers()
            self.assertTrue(len(helpers) == 3 and all(callable(fn) for fn in helpers), "all three loaded lock helpers must be callable")
            out_dir, stdout, stderr = root / "valid-output", io.StringIO(), io.StringIO()
            expected_abs = Path(os.path.abspath(os.fspath(out_dir)))
            with mock.patch.object(crawl_mod, "crawl_all_docs", return_value={"total_docs": 1, "success_count": 1, "failed_count": 0, "results": []}) as crawl_mock, contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = crawl_mod.main(["--output-dir", str(out_dir)])
            self.assertEqual((rc, stderr.getvalue()), (0, ""), f"valid setup_env must succeed; stderr={stderr.getvalue()!r}")
            self.assertTrue(f"输出目录: {expected_abs}" in stdout.getvalue() and expected_abs.is_dir())
            crawl_mock.assert_called_once_with(expected_abs)


def _blocked_crawl_libs(root):
    """Create stub packages that fail to import, as on a host without the crawl libraries."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for name in ("markdownify", "requests", "bs4"):
        package = root / name
        package.mkdir()
        (package / "__init__.py").write_text(
            "raise ImportError('blocked %s')\n" % name, encoding="utf-8"
        )
    return root


class CrawlDocsDeferredDependencyTests(CrawlDocsLockHelperErrorTests):
    """Loading crawl_docs.py must not import the optional crawl libraries."""

    def test_staged_copy_imports_without_crawl_libraries(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            scripts_dir = self._stage_scripts(root, include_setup=True)
            blocked = _blocked_crawl_libs(root / "blocked-libs")
            proc = subprocess.run(
                [sys.executable, "-B", "-c",
                 "import runpy, sys; runpy.run_path(sys.argv[1], run_name='crawl_import_probe')",
                 str(scripts_dir / "crawl_docs.py")],
                env={**os.environ, "PYTHONPATH": str(blocked)},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("ModuleNotFoundError", proc.stderr)

    def test_help_on_staged_copy_without_libraries_or_setup_env(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            scripts_dir = self._stage_scripts(root, include_setup=False)
            blocked = _blocked_crawl_libs(root / "blocked-libs")
            proc = subprocess.run(
                [sys.executable, "-B", str(scripts_dir / "crawl_docs.py"), "--help"],
                env={**os.environ, "PYTHONPATH": str(blocked)},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("usage:", proc.stdout)
            self.assertNotIn("Traceback", proc.stderr)

    def test_missing_library_error_names_the_crawl_dependencies(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            scripts_dir = self._stage_scripts(root, include_setup=True)
            blocked = _blocked_crawl_libs(root / "blocked-libs")
            out_dir = root / "missing-deps-out"
            proc = subprocess.run(
                [sys.executable, "-B", str(scripts_dir / "crawl_docs.py"), "--output-dir", str(out_dir)],
                env={**os.environ, "PYTHONPATH": str(blocked)},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            for lib in ("requests", "beautifulsoup4", "markdownify"):
                self.assertIn(lib, proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
            self.assertFalse(out_dir.exists())


if __name__ == "__main__":
    unittest.main()
