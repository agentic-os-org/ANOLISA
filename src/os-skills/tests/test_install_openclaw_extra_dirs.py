#!/usr/bin/env python3
"""Regression tests for preserving OpenClaw skills.load.extraDirs."""

import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_extra_dirs_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class OpenClawExtraDirsPreservationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="openclaw-extradirs-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config_path = self.root / "openclaw.json"
        self.backup_path = self.config_path.with_name("openclaw.json.bak")

    def _build(self, *extra_argv):
        argv = ["install_openclaw.py", "--api-key", "test-placeholder-key", "--skip-preflight", *extra_argv]
        with patch.object(sys, "argv", argv), patch.dict(os.environ, {}, clear=True):
            return self.installer.build_config(self.installer.parse_args())[0]

    def _apply(self, payload, *, dry_run=False):
        with contextlib.redirect_stdout(io.StringIO()):
            self.installer.apply_config(payload, self.config_path, dry_run=dry_run)

    def _seed_existing(self, data):
        raw = json.dumps(data, indent=2) + "\n"
        self.config_path.write_text(raw, encoding="utf-8")
        return raw

    def _read_load(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))["skills"]["load"]

    def test_build_config_omits_skills_when_extra_dir_flags_are_empty(self) -> None:
        for flags in (("--skills-extra-dir", ""), ("--skills-extra-dir", "", "--skills-extra-dir", "")):
            with self.subTest(flags=flags):
                self.assertNotIn("skills", self._build(*flags))

    def test_build_config_filters_empty_and_duplicate_extra_dirs_in_order(self) -> None:
        generated = self._build(
            "--skills-extra-dir", "", "--skills-extra-dir", "/fixture/beta",
            "--skills-extra-dir", "", "--skills-extra-dir", "/fixture/alpha",
            "--skills-extra-dir", "/fixture/beta",
        )
        self.assertEqual(generated["skills"], {"load": {"extraDirs": ["/fixture/beta", "/fixture/alpha"]}})

    def test_apply_config_empty_extra_dirs_preserves_existing_and_updates_siblings(self) -> None:
        original = self._seed_existing(
            {"skills": {"load": {"extraDirs": ["/fixture/one", "/fixture/two"], "watch": False}}}
        )
        payload = {"skills": {"load": {"extraDirs": [], "watch": True}}}
        self._apply(payload)
        self.assertEqual(self._read_load(), {"extraDirs": ["/fixture/one", "/fixture/two"], "watch": True})
        self.assertEqual(payload, {"skills": {"load": {"extraDirs": [], "watch": True}}})
        self.assertEqual(self.backup_path.read_text(encoding="utf-8"), original)

    def test_apply_config_skips_empty_strings_and_preserves_existing_order(self) -> None:
        self._seed_existing({"skills": {"load": {"extraDirs": ["/fixture/one", "/fixture/two"]}}})
        self._apply({"skills": {"load": {"extraDirs": [""]}}})
        self.assertEqual(self._read_load()["extraDirs"], ["/fixture/one", "/fixture/two"])
        self._apply({"skills": {"load": {"extraDirs": ["", "/fixture/three", "/fixture/one", ""]}}})
        self.assertEqual(self._read_load()["extraDirs"], ["/fixture/one", "/fixture/two", "/fixture/three"])

    def test_apply_config_preserves_existing_dirs_for_non_string_or_malformed_values(self) -> None:
        existing_dirs = ["/fixture/one", "/fixture/two"]
        for bad_value in (None, "/not-a-list", [123], ["/fixture/ok", 99]):
            with self.subTest(bad_value=bad_value):
                self._seed_existing({"skills": {"load": {"extraDirs": existing_dirs}}})
                self._apply({"skills": {"load": {"extraDirs": bad_value}}})
                self.assertEqual(self._read_load()["extraDirs"], existing_dirs)

    def test_apply_config_keeps_empty_extra_dirs_when_no_previous_dirs_exist(self) -> None:
        self._seed_existing({"gateway": {"port": 18789}})
        self._apply({"skills": {"load": {"extraDirs": []}}})
        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["skills"]["load"]["extraDirs"], [])
        self.assertEqual(saved["gateway"], {"port": 18789})

    def test_apply_config_dry_run_and_sibling_only_merge_leave_extra_dirs_intact(self) -> None:
        original = self._seed_existing({"skills": {"load": {"extraDirs": ["/fixture/one"], "watch": False}}})
        self._apply({"skills": {"load": {"extraDirs": []}}}, dry_run=True)
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), original)
        self.assertFalse(self.backup_path.exists())
        self._apply({"skills": {"load": {"watch": True}}})
        self.assertEqual(self._read_load(), {"extraDirs": ["/fixture/one"], "watch": True})

    def test_cli_empty_and_mixed_skills_extra_dir_flags_preserve_existing_config(self) -> None:
        original = self._seed_existing(
            {"skills": {"load": {"extraDirs": ["/fixture/alpha", "/fixture/beta"], "watch": False}}}
        )
        base_cmd = [
            sys.executable, "-B", str(SCRIPT), "--config", str(self.config_path),
            "--api-key", "test-placeholder-key", "--skip-preflight", "--skip-install-openclaw", "--skip-gateway",
        ]
        env = {"HOME": str(self.root), "PATH": os.defpath, "PYTHONUTF8": "1"}
        empty_run = subprocess.run(
            base_cmd + ["--skills-extra-dir", ""], env=env, capture_output=True, text=True, check=False, timeout=30
        )
        self.assertEqual(empty_run.returncode, 0, empty_run.stdout + empty_run.stderr)
        self.assertEqual(self._read_load(), {"extraDirs": ["/fixture/alpha", "/fixture/beta"], "watch": False})
        self.assertEqual(self.backup_path.read_text(encoding="utf-8"), original)
        mixed_run = subprocess.run(
            base_cmd + ["--skills-extra-dir", "", "--skills-extra-dir", "/fixture/gamma"],
            env=env, capture_output=True, text=True, check=False, timeout=30,
        )
        self.assertEqual(mixed_run.returncode, 0, mixed_run.stdout + mixed_run.stderr)
        self.assertEqual(
            self._read_load(), {"extraDirs": ["/fixture/alpha", "/fixture/beta", "/fixture/gamma"], "watch": False}
        )

    # An existing value that new directories cannot join, and its diagnostic.
    MALFORMED_EXISTING = (
        (["/fixture/private-one", 42, "/fixture/private-two"], '"skills.load.extraDirs[1]" must be a path string, found a number'),
        (["/fixture/private-one", None], '"skills.load.extraDirs[1]" must be a path string, found null'),
        ([True, "/fixture/private-one"], '"skills.load.extraDirs[0]" must be a path string, found a boolean'),
        (["/fixture/private-one", ["/fixture/private-two"]], '"skills.load.extraDirs[1]" must be a path string, found an array'),
        ([{"path": "/fixture/private-one"}], '"skills.load.extraDirs[0]" must be a path string, found an object'),
        ("/fixture/private-one", '"skills.load.extraDirs" must be a JSON array of paths, found a string'),
        ({"path": "/fixture/private-one"}, '"skills.load.extraDirs" must be a JSON array of paths, found an object'),
    )

    def _run_cli(self, *extra_argv):
        return subprocess.run(
            [
                sys.executable, "-B", str(SCRIPT), "--config", str(self.config_path),
                "--api-key", "test-placeholder-key", "--skip-preflight", "--skip-install-openclaw", "--skip-gateway",
                *extra_argv,
            ],
            env={"HOME": str(self.root), "PATH": os.defpath, "PYTHONUTF8": "1"},
            capture_output=True, text=True, check=False, timeout=30,
        )

    def _snapshot(self):
        return {
            path.name: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
            for path in self.root.iterdir()
        }

    def test_extra_dirs_cannot_replace_non_object_sections(self) -> None:
        for skills, field in (
            (["private"], "skills"),
            ({"load": "private"}, "skills.load"),
            ({"load": ["/private"]}, "skills.load"),
        ):
            with self.subTest(skills=skills):
                self._seed_existing({"skills": skills})
                self.backup_path.write_bytes(b"older backup")
                before = self._snapshot()
                result = self._run_cli("--skills-extra-dir", "/fixture/new")
                self.assertEqual(result.returncode, 1)
                self.assertIn(field, result.stderr)
                self.assertNotIn("private", result.stderr)
                self.assertEqual(self._snapshot(), before)

    def test_extra_dirs_can_populate_null_sections(self) -> None:
        for skills in (None, {"load": None}):
            with self.subTest(skills=skills):
                self._seed_existing({"skills": skills})
                self._apply({"skills": {"load": {"extraDirs": ["/fixture/new"]}}})
                self.assertEqual(self._read_load()["extraDirs"], ["/fixture/new"])

    def test_cli_refuses_to_append_to_malformed_existing_dirs(self) -> None:
        for existing_dirs, message in self.MALFORMED_EXISTING:
            for old_backup in (None, b"older backup"):
                with self.subTest(existing_dirs=existing_dirs, old_backup=old_backup):
                    self._seed_existing({"skills": {"load": {"extraDirs": existing_dirs, "watch": False}}})
                    self.config_path.chmod(0o640)
                    self.backup_path.unlink(missing_ok=True)
                    if old_backup is not None:
                        self.backup_path.write_bytes(old_backup)
                    before = self._snapshot()
                    # The second run used to replace the only good backup.
                    for _ in range(2):
                        result = self._run_cli("--skills-extra-dir", "/fixture/new")
                        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                        self.assertIn(message, result.stderr)
                        self.assertIn(str(self.config_path), result.stderr)
                        self.assertNotIn("private", result.stdout + result.stderr)
                        self.assertNotIn("Traceback", result.stderr)
                        self.assertNotIn("Config written", result.stdout)
                        self.assertEqual(self._snapshot(), before)

    def test_cli_without_new_dirs_keeps_malformed_existing_dirs(self) -> None:
        for existing_dirs, _ in self.MALFORMED_EXISTING:
            for flags in ((), ("--skills-extra-dir", "")):
                with self.subTest(existing_dirs=existing_dirs, flags=flags):
                    original = self._seed_existing({"skills": {"load": {"extraDirs": existing_dirs, "watch": False}}})
                    result = self._run_cli(*flags)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(self._read_load(), {"extraDirs": existing_dirs, "watch": False})
                    self.assertEqual(self.backup_path.read_text(encoding="utf-8"), original)

    def test_apply_config_refuses_to_clear_malformed_existing_dirs(self) -> None:
        original = self._seed_existing({"skills": {"load": {"extraDirs": ["/fixture/one", 42]}}})
        for value in ([], [""], None, [99], ["/fixture/new"]):
            with self.subTest(value=value):
                with self.assertRaisesRegex(SystemExit, "skills.load.extraDirs"):
                    self._apply({"skills": {"load": {"extraDirs": value}}})
                self.assertEqual(self.config_path.read_text(encoding="utf-8"), original)
                self.assertFalse(self.backup_path.exists())

    def test_cli_appends_when_existing_dirs_are_usable(self) -> None:
        for existing_load, expected in (
            ({"extraDirs": ["/fixture/b", "/fixture/a"], "watch": False}, ["/fixture/b", "/fixture/a", "/fixture/new"]),
            ({"extraDirs": [], "watch": False}, ["/fixture/new"]),
            ({"extraDirs": None, "watch": False}, ["/fixture/new"]),
            ({"watch": False}, ["/fixture/new"]),
        ):
            with self.subTest(existing_load=existing_load):
                self._seed_existing({"skills": {"load": existing_load, "entries": {"x": 1}}})
                for _ in range(2):
                    result = self._run_cli("--skills-extra-dir", "/fixture/new")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(self._read_load(), {"extraDirs": expected, "watch": False})
                saved = json.loads(self.config_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["skills"]["entries"], {"x": 1})


if __name__ == "__main__":
    unittest.main()
