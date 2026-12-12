"""Regression tests for Hermes install-hermes.sh and detect-hermes.sh."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[4] / "scripts" / "hermes"


class TestHermesInstallAndDetect(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ws-ckpt-hermes-lifecycle-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "hermes home"
        self.home.mkdir(parents=True)

        self.payload = self.root / "payload"
        self.plugin_src = self.payload / "share/anolisa/plugins/ws-ckpt/hermes"
        self.plugin_src.mkdir(parents=True)
        (self.plugin_src / "plugin.yaml").write_text("name: ws-ckpt\n", encoding="utf-8")
        (self.plugin_src / "__init__.py").write_text("# plugin entry\n", encoding="utf-8")

        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.hermes_bin = self.bin_dir / "hermes"
        self.hermes_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.hermes_bin.chmod(0o755)
        self.ws_ckpt_bin = self.bin_dir / "ws-ckpt"
        self.ws_ckpt_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.ws_ckpt_bin.chmod(0o755)

        self.plugin_dst = self.home / "plugins/ws-ckpt"
        self.skill_dst = self.home / "skills/ws-ckpt"

    def _base_env(self, *, include_hermes_bin: bool = True, extra=None):
        # Keep a minimal deterministic PATH so host tools like a real `hermes`
        # binary cannot interfere with the test fixture.
        path_entries = [str(self.bin_dir), "/usr/bin", "/bin"]
        if not include_hermes_bin:
            ws_only_bin = self.root / "ws-only-bin"
            ws_only_bin.mkdir(exist_ok=True)
            link = ws_only_bin / "ws-ckpt"
            if not link.exists():
                link.symlink_to(self.ws_ckpt_bin)
            path_entries = [str(ws_only_bin), "/usr/bin", "/bin"]
        env = {
            "HOME": str(self.root / "empty-user-home"),
            "PATH": os.pathsep.join(path_entries),
            "HERMES_HOME": str(self.home) + "/",
            "HERMES_BIN": str(self.hermes_bin) if include_hermes_bin else "",
            "HERMES_SKILLS_DIR": str(self.home / "skills"),
            "ANOLISA_TARGET_DIR": str(self.payload),
            "ANOLISA_PROJECT_ROOT": "",
            "ANOLISA_DRY_RUN": "0",
        }
        if extra:
            env.update(extra)
        return env

    def run_install(self, *, dry_run: bool = False, extra_env=None):
        env = self._base_env(include_hermes_bin=False, extra=extra_env)
        env["ANOLISA_DRY_RUN"] = "1" if dry_run else "0"
        return subprocess.run(
            ["bash", str(SCRIPTS / "install-hermes.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def run_detect(self, *, extra_env=None):
        env = self._base_env(include_hermes_bin=True, extra=extra_env)
        return subprocess.run(
            ["bash", str(SCRIPTS / "detect-hermes.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    # ------------------------------------------------------------------
    # install-hermes.sh
    # ------------------------------------------------------------------

    def test_install_fresh_creates_symlink(self):
        proc = self.run_install()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.plugin_dst.is_symlink())
        self.assertEqual(self.plugin_dst.resolve(), self.plugin_src.resolve())

    def test_install_replaces_existing_real_directory_instead_of_nesting(self):
        # Simulate a legacy copied/extracted plugin directory at PLUGIN_DST.
        self.plugin_dst.mkdir(parents=True)
        stale_file = self.plugin_dst / "stale.py"
        stale_file.write_text("# stale copy\n", encoding="utf-8")

        proc = self.run_install()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(
            self.plugin_dst.is_symlink(),
            f"expected {self.plugin_dst} to be replaced by a symlink, not kept as a directory",
        )
        self.assertEqual(self.plugin_dst.resolve(), self.plugin_src.resolve())
        self.assertFalse((self.plugin_dst / "hermes").exists())
        self.assertFalse((self.plugin_dst / "stale.py").exists())

    def test_install_dry_run_reports_directory_removal_without_mutating(self):
        self.plugin_dst.mkdir(parents=True)
        stale_file = self.plugin_dst / "stale.py"
        stale_file.write_text("# stale copy\n", encoding="utf-8")

        proc = self.run_install(dry_run=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"DRY-RUN: rm -rf {self.plugin_dst}", proc.stdout)
        self.assertIn(f"DRY-RUN: ln -sfn {self.plugin_src} {self.plugin_dst}", proc.stdout)
        self.assertFalse(self.plugin_dst.is_symlink())
        self.assertTrue(stale_file.is_file())

    def test_install_replaces_existing_dangling_symlink(self):
        self.plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        self.plugin_dst.symlink_to(self.root / "removed-target")

        proc = self.run_install()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.plugin_dst.is_symlink())
        self.assertEqual(self.plugin_dst.resolve(), self.plugin_src.resolve())

    def test_install_preserves_source_when_dst_is_same_physical_directory(self):
        self.plugin_dst.mkdir(parents=True)
        (self.plugin_dst / "plugin.yaml").write_text("name: ws-ckpt\n", encoding="utf-8")
        (self.plugin_dst / "__init__.py").write_text("# in-place\n", encoding="utf-8")
        alias_payload = self.root / "alias-payload"
        alias_src = alias_payload / "share/anolisa/plugins/ws-ckpt/hermes"
        alias_src.parent.mkdir(parents=True)
        alias_src.symlink_to(self.plugin_dst, target_is_directory=True)

        proc = self.run_install(extra_env={"ANOLISA_TARGET_DIR": str(alias_payload)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.plugin_dst / "plugin.yaml").is_file())
        self.assertTrue((self.plugin_dst / "__init__.py").is_file())
        self.assertFalse((self.plugin_dst / "hermes").exists())

    def test_install_refuses_when_plugin_src_is_inside_plugin_dst(self):
        nested_payload = self.plugin_dst / "nested-payload"
        nested_src = nested_payload / "share/anolisa/plugins/ws-ckpt/hermes"
        nested_src.mkdir(parents=True)
        (nested_src / "plugin.yaml").write_text("name: ws-ckpt\n", encoding="utf-8")
        (nested_src / "__init__.py").write_text("# nested\n", encoding="utf-8")

        proc = self.run_install(extra_env={"ANOLISA_TARGET_DIR": str(nested_payload)})
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("inside", proc.stderr)
        self.assertTrue((nested_src / "plugin.yaml").is_file())
        self.assertTrue((nested_src / "__init__.py").is_file())

    # ------------------------------------------------------------------
    # detect-hermes.sh
    # ------------------------------------------------------------------

    def test_detect_rejects_dangling_plugin_symlink(self):
        self.plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        self.plugin_dst.symlink_to(self.root / "deleted-plugin-target")

        proc = self.run_detect()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("broken symlink", proc.stdout)
        self.assertNotIn("hermes: ready", proc.stdout)

    def test_detect_rejects_empty_and_incomplete_plugin_directories(self):
        cases = {
            "empty": [],
            "missing_init": ["plugin.yaml"],
            "missing_manifest": ["__init__.py"],
            "nested_symlink_bug": ["nested"],
        }
        for name, contents in cases.items():
            with self.subTest(case=name):
                if self.plugin_dst.is_symlink() or self.plugin_dst.is_file():
                    self.plugin_dst.unlink()
                elif self.plugin_dst.is_dir():
                    for p in sorted(self.plugin_dst.rglob("*"), reverse=True):
                        if p.is_symlink() or p.is_file():
                            p.unlink()
                        else:
                            p.rmdir()
                    self.plugin_dst.rmdir()
                self.plugin_dst.mkdir(parents=True)
                for item in contents:
                    if item == "nested":
                        (self.plugin_dst / "hermes").symlink_to(
                            self.plugin_src, target_is_directory=True
                        )
                    else:
                        (self.plugin_dst / item).write_text("stub\n", encoding="utf-8")

                proc = self.run_detect()
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("incomplete", proc.stdout)
                self.assertNotIn("hermes: ready", proc.stdout)

    def test_detect_rejects_symlink_to_regular_file(self):
        regular = self.root / "not-a-directory"
        regular.write_text("file\n", encoding="utf-8")
        self.plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        self.plugin_dst.symlink_to(regular)

        proc = self.run_detect()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("incomplete", proc.stdout)
        self.assertNotIn("hermes: ready", proc.stdout)

    def test_detect_accepts_valid_plugin_symlink_and_directory(self):
        # 1. Valid symlink to valid plugin directory
        self.plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        self.plugin_dst.symlink_to(self.plugin_src, target_is_directory=True)
        proc = self.run_detect()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("installed", proc.stdout)
        self.assertIn("hermes: ready", proc.stdout)

        # 2. Valid copied real directory containing both required plugin files
        self.plugin_dst.unlink()
        self.plugin_dst.mkdir(parents=True)
        (self.plugin_dst / "plugin.yaml").write_text("name: ws-ckpt\n", encoding="utf-8")
        (self.plugin_dst / "__init__.py").write_text("# entry\n", encoding="utf-8")
        proc = self.run_detect()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("installed", proc.stdout)
        self.assertIn("hermes: ready", proc.stdout)

    def test_detect_allows_skill_fallback_while_reporting_broken_plugin_symlink(self):
        self.plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        self.plugin_dst.symlink_to(self.root / "deleted-plugin-target")
        self.skill_dst.mkdir(parents=True)
        (self.skill_dst / "SKILL.md").write_text("# skill\n", encoding="utf-8")

        proc = self.run_detect()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("broken symlink", proc.stdout)
        self.assertIn("skill fallback", proc.stdout)
        self.assertIn("hermes: ready", proc.stdout)

    def test_install_recovers_stale_directory_so_detect_passes(self):
        self.plugin_dst.mkdir(parents=True)
        (self.plugin_dst / "old.txt").write_text("stale\n", encoding="utf-8")

        before = self.run_detect()
        self.assertEqual(before.returncode, 1, before.stdout + before.stderr)

        install = self.run_install()
        self.assertEqual(install.returncode, 0, install.stderr)

        after = self.run_detect()
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        self.assertIn("hermes: ready", after.stdout)


if __name__ == "__main__":
    unittest.main()
