#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for abspath normalization and lock-helper fallback in anolisa-guide."""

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

# Must precede local imports so no __pycache__ is written into tracked skill directories.
sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"


def _load_script(module_name: str, scripts_dir: Path = SCRIPTS_DIR):
    spec = importlib.util.spec_from_file_location(module_name, scripts_dir / f"{module_name}.py")
    module = importlib.util.module_from_spec(spec)
    stubs = {}
    if module_name == "crawl_docs":
        for pkg in ("requests", "bs4", "markdownify"):
            if pkg not in sys.modules:
                stub = types.ModuleType(pkg)
                stub.BeautifulSoup, stub.markdownify = object, (lambda text, **_kw: text)
                stubs[pkg] = stub
    with mock.patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    return module


class AnolisaGuideRunCrawlCwdTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name).resolve()
        self.skill_copy = self.root / "skill-copy"
        self.scripts_copy = self.skill_copy / "scripts"
        shutil.copytree(SCRIPTS_DIR, self.scripts_copy)
        self.caller_dir = self.root / "caller-cwd"
        self.caller_dir.mkdir()
        self.addCleanup(os.chdir, os.getcwd())

    def _write_fake_venv_python(self, record_path: Path) -> Path:
        wrapper = self.root / "fake_venv_python.py"
        wrapper.write_text(
            "import importlib.util, json, os, sys, types\n"
            "from datetime import datetime, timezone\n"
            "from pathlib import Path\n"
            "sys.dont_write_bytecode = True\n"
            "script, cli_args = Path(sys.argv[1]), sys.argv[2:]\n"
            "for name in ('requests', 'bs4', 'markdownify'):\n"
            "    m = types.ModuleType(name); m.BeautifulSoup, m.markdownify = object, (lambda s, **_kw: s); sys.modules[name] = m\n"
            "def load(n, p):\n"
            "    s = importlib.util.spec_from_file_location(n, p); m = importlib.util.module_from_spec(s); s.loader.exec_module(m); return m\n"
            "cd, se = load('crawl_docs', script), load('setup_env', script.parent / 'setup_env.py')\n"
            "captured = {}\n"
            "def fake_crawl(ref_dir):\n"
            "    ref_dir = Path(ref_dir)\n"
            "    stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')\n"
            "    for name, _ in cd.DOC_URLS:\n"
            "        (ref_dir / f'{name}.md').write_text(f'# {name}\\n**爬取时间**: {stamp}\\n', encoding='utf-8')\n"
            "    captured.update(ref_dir=str(ref_dir), cwd=os.getcwd(), cli_args=cli_args,\n"
            "        lock_env=os.environ.get('ANOLISA_GUIDE_LOCK_FD', ''), inherited_match=se.inherited_dir_lock_matches(ref_dir))\n"
            "    return {'failed_count': 0, 'total_docs': len(cd.DOC_URLS)}\n"
            "cd.crawl_all_docs = fake_crawl\n"
            "rc = cd.main(cli_args)\n"
            f"Path({str(record_path)!r}).write_text(json.dumps(captured), encoding='utf-8')\n"
            "raise SystemExit(rc)\n",
            encoding="utf-8",
        )
        launcher = self.root / "venv_python.sh"
        launcher.write_text(f"#!/bin/sh\nexec '{sys.executable}' -B '{wrapper}' \"$@\"\n", encoding="utf-8")
        launcher.chmod(0o755)
        return launcher

    def test_run_crawl_relative_output_dir_preserves_caller_cwd_and_lock_inheritance(self) -> None:
        check_docs = _load_script("check_docs", self.scripts_copy)
        record_path = self.root / "child_record.json"
        launcher = self._write_fake_venv_python(record_path)
        expected_dir = self.caller_dir / "rel" / "reference"
        os.chdir(self.caller_dir)
        with mock.patch.object(check_docs, "ensure_venv", return_value=launcher), contextlib.redirect_stdout(io.StringIO()) as out:
            ok = check_docs.run_crawl(Path("rel/reference"))
        self.assertTrue(ok, out.getvalue())
        self.assertEqual(
            {page.stem for page in expected_dir.glob("*.md")},
            set(check_docs.REQUIRED_DOC_NAMES),
        )
        self.assertFalse((self.scripts_copy / "rel").exists())
        self.assertNotIn("ANOLISA_GUIDE_LOCK_FD", os.environ)
        record = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertEqual(record["cwd"], str(self.scripts_copy))
        self.assertEqual(record["cli_args"], ["--output-dir", str(expected_dir)])
        self.assertEqual(record["ref_dir"], str(expected_dir))
        self.assertTrue(record["lock_env"].isdigit() and record["inherited_match"])

    @unittest.skipUnless(os.name == "posix", "Requires POSIX symlinks")
    def test_run_crawl_rejects_relative_symlink_without_resolving_target(self) -> None:
        check_docs = _load_script("check_docs", self.scripts_copy)
        real_target = self.root / "external-docs"
        real_target.mkdir()
        os.chdir(self.caller_dir)
        link_path = Path("linked_ref")
        link_path.symlink_to(real_target)
        with mock.patch.object(check_docs, "ensure_venv", return_value=Path(sys.executable)), mock.patch.object(check_docs.subprocess, "run") as run_mock, contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(check_docs.run_crawl(link_path))
        run_mock.assert_not_called()
        self.assertTrue(link_path.is_symlink())
        self.assertEqual(list(real_target.iterdir()), [])

    def test_run_crawl_missing_setup_env_returns_false_and_main_falls_back(self) -> None:
        (self.scripts_copy / "setup_env.py").unlink()
        static_dir = self.skill_copy / "reference"
        static_dir.mkdir()
        (static_dir / "faq.md").write_text("# Fallback FAQ\n", encoding="utf-8")
        check_docs = _load_script("check_docs", self.scripts_copy)
        cache_dir = self.root / "cache" / "reference"
        cache_dir.mkdir(parents=True)
        out = io.StringIO()
        with mock.patch.object(check_docs, "ensure_venv", return_value=Path(sys.executable)), mock.patch.object(check_docs, "STATIC_DIR", static_dir), mock.patch.object(check_docs, "CACHE_DIR", cache_dir), contextlib.redirect_stdout(out):
            rc = check_docs.main()
        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(out.getvalue().strip().splitlines()[-1], str(static_dir))
        self.assertIn("[异常]", out.getvalue())

    def test_ensure_venv_and_module_constants_anchor_relative_home(self) -> None:
        probe = (
            "import importlib.util, io, json, subprocess, sys, types\n"
            "from contextlib import redirect_stdout\n"
            "from pathlib import Path\n"
            "from unittest import mock\n"
            "sys.dont_write_bytecode = True\n"
            f"scripts = Path({str(self.scripts_copy)!r})\n"
            "for name in ('requests', 'bs4', 'markdownify'):\n"
            "    m = types.ModuleType(name); m.BeautifulSoup, m.markdownify = object, (lambda s, **_kw: s); sys.modules[name] = m\n"
            "def load(n):\n"
            "    s = importlib.util.spec_from_file_location(n, scripts / f'{n}.py'); m = importlib.util.module_from_spec(s); s.loader.exec_module(m); return m\n"
            "cd, se, cr = load('check_docs'), load('setup_env'), load('crawl_docs')\n"
            "seen = {}\n"
            "def fake_run(cmd, **kw):\n"
            "    seen.update(cwd=str(kw.get('cwd')), env_home=kw.get('env', {}).get('HOME')); return subprocess.CompletedProcess(cmd, 1, '', 'stop')\n"
            "with mock.patch.object(cd, 'check_venv', return_value=False), mock.patch.object(cd.subprocess, 'run', side_effect=fake_run), redirect_stdout(io.StringIO()):\n"
            "    cd.ensure_venv()\n"
            "print(json.dumps({'cd_cache': str(cd.USER_CACHE_DIR), 'se_cache': str(se.USER_CACHE_DIR),\n"
            "    'cr_default': str(cr._resolve_default_output_dir(static_dir=scripts / 'missing-static')), 'seen': seen}))\n"
        )
        env = {**os.environ, "HOME": "rel-home", "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run([sys.executable, "-B", "-c", probe], cwd=self.caller_dir, env=env, capture_output=True, text=True, check=True)
        payload = json.loads(proc.stdout)
        expected_home = self.caller_dir / "rel-home"
        expected_cache = expected_home / ".cache" / "anolisa"
        self.assertEqual((payload["cd_cache"], payload["se_cache"]), (str(expected_cache), str(expected_cache)))
        self.assertEqual(payload["cr_default"], str(expected_cache / "skills" / "anolisa-guide" / "reference"))
        self.assertEqual((payload["seen"]["env_home"], payload["seen"]["cwd"]), (str(expected_home), str(self.scripts_copy)))

    @unittest.skipUnless(os.name == "posix", "Requires POSIX symlinks and flock")
    def test_crawl_docs_and_setup_env_handle_relative_paths_and_bad_lock_env(self) -> None:
        crawl_docs, setup_env = _load_script("crawl_docs", self.scripts_copy), _load_script("setup_env", self.scripts_copy)
        os.chdir(self.caller_dir)
        target_rel, link_rel = Path("rel-docs"), Path("rel-docs-link")
        target_rel.mkdir()
        expected_abs = Path(os.path.abspath(target_rel))
        link_rel.symlink_to(expected_abs)
        fd, waited = setup_env.acquire_dir_lock(target_rel, timeout=0.0)
        self.assertTrue(fd is not None and not waited)
        try:
            with mock.patch.dict(os.environ, {"ANOLISA_GUIDE_LOCK_FD": str(fd)}):
                self.assertTrue(setup_env.inherited_dir_lock_matches(Path("./rel-docs")))
                self.assertFalse(setup_env.inherited_dir_lock_matches(link_rel))
                with mock.patch.object(crawl_docs, "OUTPUT_LOCK_TIMEOUT", 0.0), mock.patch.object(crawl_docs, "crawl_all_docs", return_value={"failed_count": 0, "total_docs": 13}) as crawl_mock, contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(crawl_docs.main(["--output-dir", "rel-docs"]), 0)
                crawl_mock.assert_called_once_with(expected_abs)
            with self.assertRaises(OSError):
                setup_env.acquire_dir_lock(link_rel, timeout=0.0)
            with mock.patch.dict(os.environ, {"ANOLISA_GUIDE_LOCK_FD": "9" * 40}):
                self.assertFalse(setup_env.inherited_dir_lock_matches(target_rel))
        finally:
            setup_env.release_dir_lock(fd)

    def test_crawl_docs_missing_or_corrupt_setup_env_exits_one_without_creating_output_dir(self) -> None:
        for label, mutate_setup in (
            ("missing_setup_env", lambda p: p.unlink()),
            ("syntax_error_setup_env", lambda p: p.write_text("def broken(:\n    pass\n", encoding="utf-8")),
            ("missing_helper_attr", lambda p: p.write_text("def release_dir_lock(_fd): pass\n", encoding="utf-8")),
        ):
            with self.subTest(case=label):
                case_scripts, out_dir = self.root / f"scripts-{label}", self.caller_dir / f"never-created-{label}"
                shutil.copytree(SCRIPTS_DIR, case_scripts)
                mutate_setup(case_scripts / "setup_env.py")
                crawl_docs = _load_script("crawl_docs", case_scripts)
                stdout, stderr = io.StringIO(), io.StringIO()
                with mock.patch.object(crawl_docs, "crawl_all_docs") as crawl_mock, contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    rc = crawl_docs.main(["--output-dir", str(out_dir)])
                self.assertEqual((rc, stdout.getvalue()), (1, ""), f"{label}: crawl_docs.main() must exit 1 with empty stdout")
                self.assertTrue("错误: 无法加载目录锁辅助模块:" in stderr.getvalue() and "Traceback" not in stderr.getvalue())
                crawl_mock.assert_not_called()
                self.assertFalse(out_dir.exists(), f"{label}: must not create output directory before lock helpers load")


if __name__ == "__main__":
    unittest.main()
