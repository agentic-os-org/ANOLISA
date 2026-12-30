#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests: Skill CLI path arguments expand a leading current-user tilde.

``packaging/raw/package.py --source-dir/--output-dir``,
``packaging/release_catalog.py`` positional paths and
``others/anolisa-guide/scripts/crawl_docs.py --output-dir`` used to treat a
quoted ``~/...`` value as a literal directory relative to the working
directory. They now expand a leading ``~`` or ``~/`` to the current user's
home directory, and keep the value unchanged when no home directory is known.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import tomllib
import types
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
PACKAGE_SCRIPT = PACKAGING / "raw" / "package.py"
RELEASE_CATALOG_SCRIPT = PACKAGING / "release_catalog.py"
CRAWL_DOCS_SCRIPT = ROOT / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"
MDADM_SCRIPT = ROOT / "system-admin" / "alinux-admin" / "scripts" / "mdadm-config.sh"
DUMP_SQL_SCRIPT = ROOT / "system-admin" / "backup-restore" / "scripts" / "dump_sql_gzip.sh"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _build_crawl_stubs():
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
                module = types.ModuleType(mod_name)
                module.__dict__.update(attrs)
                stubs[mod_name] = module
    return stubs


class RawPackageTildePathTest(unittest.TestCase):
    def run_package(self, workdir: Path, home: Path, *arguments: str):
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [sys.executable, "-B", str(PACKAGE_SCRIPT), *arguments],
            cwd=workdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )

    def test_tilde_source_and_output_dirs_are_expanded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, workdir = root / "home", root / "work"
            home.mkdir()
            workdir.mkdir()
            source = home / "src"
            source.mkdir()
            contract = (ROOT / "component.toml").read_bytes()
            (source / "component.toml").write_bytes(contract)
            version = tomllib.loads(contract.decode())["component"]["version"]
            skill = source / "ai" / "example" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("# Example skill\n", encoding="utf-8")
            catalog = source / "packaging" / "released-skills.txt"
            catalog.parent.mkdir()
            catalog.write_text("ai/example\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(source)], check=True)
            subprocess.run(
                ["git", "-C", str(source), "add", "component.toml", "packaging", "ai/example/SKILL.md"],
                check=True,
            )
            result = self.run_package(
                workdir, home,
                "--source-dir", "~/src",
                "--output-dir", "~/out",
                "--version", version,
                "--target-arch", "x86_64",
                "--epoch", "1",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            archive = home / "out" / f"os-skills-{version}-linux-x86_64.tar.gz"
            self.assertTrue(archive.is_file(), f"archive not under expanded home: {result.stdout}")
            self.assertFalse((workdir / "~").exists(), "literal ~ directory created in cwd")
            self.assertFalse((workdir / "~" / "src").exists(), "literal ~ source resolved in cwd")


class ReleaseCatalogTildePathTest(unittest.TestCase):
    def run_catalog(self, workdir: Path, home: Path, *arguments: str):
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [sys.executable, "-B", str(RELEASE_CATALOG_SCRIPT), *arguments],
            cwd=workdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def make_source(self, home: Path) -> Path:
        source = home / "src"
        (source / "packaging").mkdir(parents=True)
        (source / "packaging" / "released-skills.txt").write_text(
            "# default delivery\ndevops/released\n", encoding="utf-8"
        )
        for name in ("released", "incubating"):
            skill = source / "devops" / name
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(name + "\n", encoding="utf-8")
        (source / "component.toml").write_text(
            '[component]\nname = "os-skills"\n'
            '[[adapters]]\nframework = "hermes"\n'
            '[[adapters.hermes.skills]]\nname = "released"\n'
            'source = "{datadir}/skills/released/"\n'
            '[[adapters.hermes.skills]]\nname = "incubating"\n'
            'source = "{datadir}/skills/incubating/"\n',
            encoding="utf-8",
        )
        return source

    def test_paths_expands_tilde_source(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, workdir = root / "home", root / "work"
            home.mkdir()
            workdir.mkdir()
            self.make_source(home)
            result = self.run_catalog(workdir, home, "paths", "~/src")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "./devops/released/SKILL.md")
            self.assertFalse((workdir / "~").exists())

    def test_manifest_expands_tilde_source_and_output(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, workdir = root / "home", root / "work"
            home.mkdir()
            workdir.mkdir()
            self.make_source(home)
            result = self.run_catalog(workdir, home, "manifest", "~/src", "~/release.toml")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((home / "release.toml").is_file())
            self.assertFalse((workdir / "~").exists())

    def test_stage_expands_tilde_source_and_destination(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, workdir = root / "home", root / "work"
            home.mkdir()
            workdir.mkdir()
            self.make_source(home)
            result = self.run_catalog(workdir, home, "stage", "~/src", "~/staged", "--layout", "source")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((home / "staged" / "devops" / "released" / "SKILL.md").is_file())
            self.assertFalse((workdir / "~").exists())


class CrawlDocsTildePathTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with mock.patch.dict(sys.modules, _build_crawl_stubs()):
            cls.mod = _load_module("crawl_docs_tilde_under_test", CRAWL_DOCS_SCRIPT)

    def run_main(self, workdir: Path, home: Path, argv):
        captured, stdout, stderr, old_cwd = [], io.StringIO(), io.StringIO(), os.getcwd()

        def fake_crawl(ref_dir):
            captured.append(Path(ref_dir))
            return {"total_docs": 1, "success_count": 1, "failed_count": 0, "results": []}

        try:
            os.chdir(workdir)
            with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}), \
                    mock.patch.object(Path, "home", return_value=home), \
                    mock.patch.object(self.mod, "_resolve_default_output_dir", wraps=self.mod._resolve_default_output_dir), \
                    mock.patch.object(self.mod, "_load_dir_lock_helpers", wraps=self.mod._load_dir_lock_helpers), \
                    mock.patch.object(self.mod, "crawl_all_docs", side_effect=fake_crawl), \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = self.mod.main(argv)
        finally:
            os.chdir(old_cwd)
        return rc, captured, stdout.getvalue(), stderr.getvalue()

    def test_output_dir_tilde_is_expanded(self) -> None:
        for value, expected in (("~/docs", "docs"), ("~", "")):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                home, workdir = root / "home", root / "work"
                home.mkdir()
                workdir.mkdir()
                rc, captured, _, stderr = self.run_main(workdir, home, ["--output-dir", value])
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(captured, [Path(os.path.abspath(home / expected))])
                self.assertFalse((workdir / "~").exists(), "literal ~ directory created in cwd")

    def test_helper_collapses_redundant_tilde_separators(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "home"
            home.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
                for value in ("~//docs", "~///docs"):
                    self.assertEqual(Path(self.mod._expand_user_path(value)), home / "docs")

    def test_absolute_output_dir_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, workdir = root / "home", root / "work"
            home.mkdir()
            workdir.mkdir()
            target = root / "absolute"
            rc, captured, _, stderr = self.run_main(workdir, home, ["--output-dir", str(target)])
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(captured, [Path(os.path.abspath(target))])

    def test_helper_leaves_other_users_and_missing_home_unchanged(self) -> None:
        self.assertEqual(self.mod._expand_user_path("/tmp/plain"), "/tmp/plain")
        self.assertEqual(self.mod._expand_user_path("~other/docs"), "~other/docs")
        with mock.patch.dict(os.environ, {"HOME": "", "USERPROFILE": ""}):
            self.assertEqual(self.mod._expand_user_path("~/docs"), "~/docs")
            self.assertEqual(self.mod._expand_user_path("~"), "~")

    def test_path_normalized_tilde_is_expanded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "home"
            home.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
                value = os.fspath(Path("~/docs"))
                self.assertEqual(Path(self.mod._expand_user_path(value)), home / "docs")

    def test_windows_backslash_tilde_expands_only_on_windows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "home"
            home.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
                expanded = self.mod._expand_user_path("~\\docs")
            expected = str(home / "docs") if os.name == "nt" else "~\\docs"
            self.assertEqual(expanded, expected)


class PackagingHelperTildeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with mock.patch.object(sys, "path", [str(PACKAGING), *sys.path]):
            cls.release_catalog = _load_module(
                "release_catalog_tilde_helper_under_test", RELEASE_CATALOG_SCRIPT
            )
        cls.package = _load_module("raw_package_tilde_helper_under_test", PACKAGE_SCRIPT)

    def test_path_normalized_tilde_is_expanded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "home"
            home.mkdir()
            value = os.fspath(Path("~/docs"))
            with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
                for name, module in (
                    ("package", self.package),
                    ("release_catalog", self.release_catalog),
                ):
                    with self.subTest(module=name):
                        self.assertEqual(
                            Path(module._expand_user_path(value)), home / "docs"
                        )


@unittest.skipIf(os.name == "nt", "bash scripts run on POSIX")
class ShellScriptTildePathTest(unittest.TestCase):
    def run_shell(self, script: Path, workdir: Path, home: Path, env_extra, *arguments: str):
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env.update(env_extra)
        return subprocess.run(
            ["bash", str(script), *arguments],
            cwd=workdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_mdadm_config_tilde_option_and_env_are_expanded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, workdir = root / "home", root / "work"
            home.mkdir()
            workdir.mkdir()
            expected = str(home / "mdadm.conf")
            option = self.run_shell(
                MDADM_SCRIPT, workdir, home, {"SUDO": ""},
                "--dry-run", "--config", "~/mdadm.conf",
            )
            self.assertEqual(option.returncode, 0, option.stderr)
            self.assertIn(expected, option.stdout)
            self.assertNotIn("~/mdadm.conf", option.stdout)
            env_override = self.run_shell(
                MDADM_SCRIPT, workdir, home,
                {"SUDO": "", "MDADM_CONFIG_FILE": "~/mdadm.conf"}, "--dry-run",
            )
            self.assertEqual(env_override.returncode, 0, env_override.stderr)
            self.assertIn(expected, env_override.stdout)
            self.assertNotIn("~/mdadm.conf", env_override.stdout)
            self.assertFalse((workdir / "~").exists())

    def test_mdadm_config_keeps_tilde_when_home_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workdir = root / "work"
            workdir.mkdir()
            env = dict(os.environ, HOME="", SUDO="")
            env.pop("USERPROFILE", None)
            result = subprocess.run(
                ["bash", str(MDADM_SCRIPT), "--dry-run", "--config", "~/mdadm.conf"],
                cwd=workdir, env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("~/mdadm.conf", result.stdout)
            self.assertFalse((workdir / "~").exists())

    def test_dump_sql_gzip_tilde_output_is_expanded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, workdir, bindir = root / "home", root / "work", root / "bin"
            for directory in (home, workdir, bindir):
                directory.mkdir()
            dump = bindir / "mysqldump"
            dump.write_text("#!/usr/bin/env bash\nprintf 'CREATE TABLE t (id INT);\\n'\n", encoding="utf-8")
            dump.chmod(0o755)
            env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
            env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
            result = subprocess.run(
                ["bash", str(DUMP_SQL_SCRIPT), "~/dump.sql.gz", "mysqldump", "--databases", "demo"],
                cwd=workdir, env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            archive = home / "dump.sql.gz"
            self.assertTrue(archive.is_file(), f"archive missing under expanded home: {result.stdout}")
            self.assertGreater(archive.stat().st_size, 0)
            self.assertFalse((workdir / "~").exists())


if __name__ == "__main__":
    unittest.main()
