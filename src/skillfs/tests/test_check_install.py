#!/usr/bin/env python3
"""Unit and CLI regression tests for src/skillfs/packaging/check-install.py."""

from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "packaging/check-install.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("check_install_mod", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = _load_module()


@unittest.skipUnless(os.name == "posix", "SkillFS install validation is Linux-only")
class CheckInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.stage = self.root / "stage"
        self.stage.mkdir()

    def test_cli_rejects_missing_args_and_invalid_targets_without_traceback(
        self,
    ) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT)],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("ERROR: usage:", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

        with self.assertRaises(SystemExit) as cm:
            MOD.main([])
        self.assertIn("ERROR: usage:", str(cm.exception))

        with self.assertRaises(SystemExit) as cm2:
            MOD.main(["", "no-colon-target"])
        self.assertIn(
            "ERROR: invalid installation target: no-colon-target", str(cm2.exception)
        )

        MOD.main([str(self.stage), "file:/usr/bin/skillfs"])

    def test_rejects_invalid_destdir_and_target_syntax(self) -> None:
        for bad_dest, expected in (
            ("/", "non-root temporary directory"),
            ("///", "non-root temporary directory"),
            ("relative/stage", "non-root temporary directory"),
            ("//unc/stage", "non-root temporary directory"),
            ("/tmp/bad\x00stage", "non-root temporary directory"),
            (r"/tmp\..\escape", "non-root temporary directory"),
            ("/tmp/../escape", "DESTDIR contains traversal"),
            ("/tmp/./stage", "DESTDIR contains traversal"),
        ):
            with (
                self.subTest(bad_dest=bad_dest),
                self.assertRaisesRegex(ValueError, expected),
            ):
                MOD.validate(bad_dest, [])

        for bad_target, expected in (
            ("missing-colon", "invalid installation target"),
            ("dir:/usr/bin/x", "invalid installation target"),
            ("file:relative/path", "invalid installation target"),
            ("file://unc/path", "invalid installation target"),
            ("file:/usr/bin/a\x00b", "invalid installation target"),
            (r"file:/usr\..\..\outside", "invalid installation target"),
            (r"tree:/usr\..\share", "invalid installation target"),
            ("file:/usr/../etc/passwd", "contains traversal"),
            ("tree:/usr/./share", "contains traversal"),
            ("file:/", "must not be the filesystem root"),
            ("tree:///", "invalid installation target"),
            ("tree:/", "must not be the filesystem root"),
            ("file:/usr/bin/skillfs/", "invalid installation file target"),
        ):
            with (
                self.subTest(bad_target=bad_target),
                self.assertRaisesRegex(ValueError, expected),
            ):
                MOD.validate("", [bad_target])

    def test_valid_and_invalid_filesystem_targets(self) -> None:
        dest_str = str(self.stage)

        MOD.validate(
            dest_str + "/",
            ["file:/usr/bin/skillfs", "tree:/usr/share/anolisa/skillfs"],
        )
        MOD.validate(
            "",
            [
                f"file:{dest_str}/usr/bin/skillfs",
                f"tree:{dest_str}/usr/share/anolisa/skillfs",
            ],
        )

        not_dir = self.root / "not-a-dir"
        not_dir.write_text("not a dir", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "DESTDIR is not a directory"):
            MOD.validate(str(not_dir), [])

        bin_file = self.stage / "usr/bin/skillfs"
        bin_file.parent.mkdir(parents=True)
        bin_file.write_text("binary", encoding="utf-8")
        tree_dir = self.stage / "usr/share/anolisa/skillfs"
        nested_file = tree_dir / "nested/index.js"
        nested_file.parent.mkdir(parents=True)
        nested_file.write_text("export {};\n", encoding="utf-8")
        MOD.validate(
            dest_str,
            ["file:/usr/bin/skillfs", "tree:/usr/share/anolisa/skillfs"],
        )
        MOD.validate(
            "",
            [
                f"file:{dest_str}/usr/bin/skillfs",
                f"tree:{dest_str}/usr/share/anolisa/skillfs",
            ],
        )

        with self.assertRaisesRegex(
            ValueError, "installation ancestor is not a directory"
        ):
            MOD.validate(dest_str, ["file:/usr/bin/skillfs/nested"])
        with self.assertRaisesRegex(
            ValueError, "installation file target is not a file"
        ):
            MOD.validate(dest_str, ["file:/usr/share/anolisa/skillfs"])
        with self.assertRaisesRegex(
            ValueError, "installation tree target is not a directory"
        ):
            MOD.validate(dest_str, ["tree:/usr/bin/skillfs"])

        orig_lstat = Path.lstat
        fifo_stat = mock.Mock(st_mode=stat.S_IFIFO | 0o600)

        def fake_lstat(path_self: Path, **kwargs):
            if path_self in (bin_file, nested_file):
                return fifo_stat
            return orig_lstat(path_self, **kwargs)

        with (
            mock.patch.object(Path, "lstat", fake_lstat),
            self.assertRaisesRegex(
                ValueError, "installation file target is not a file"
            ),
        ):
            MOD.validate(dest_str, ["file:/usr/bin/skillfs"])
        with (
            mock.patch.object(Path, "lstat", fake_lstat),
            self.assertRaisesRegex(
                ValueError, "installation tree contains a special file"
            ),
        ):
            MOD.validate(dest_str, ["tree:/usr/share/anolisa/skillfs"])

    def test_tree_unreadable_subdir_fails_closed_and_main_reports_error(self) -> None:
        dest_str = str(self.stage)
        tree_dir = self.stage / "usr/share/anolisa/skillfs"
        locked_dir = tree_dir / "nested/locked"
        locked_dir.mkdir(parents=True)
        (tree_dir / "nested/ok.js").write_text("ok", encoding="utf-8")

        orig_scandir = os.scandir

        def fail_on_locked(path="."):
            if Path(path) == locked_dir:
                raise PermissionError(13, "Permission denied", str(path))
            return orig_scandir(path)

        with (
            mock.patch.object(MOD.os, "scandir", side_effect=fail_on_locked),
            self.assertRaises(PermissionError),
        ):
            MOD.validate(dest_str, ["tree:/usr/share/anolisa/skillfs"])

        with (
            mock.patch.object(MOD.os, "scandir", side_effect=fail_on_locked),
            self.assertRaises(SystemExit) as cm,
        ):
            MOD.main([dest_str, "tree:/usr/share/anolisa/skillfs"])
        self.assertIn("ERROR:", str(cm.exception))
        self.assertIn("Permission denied", str(cm.exception))
        self.assertIsInstance(cm.exception.__cause__, PermissionError)

    def test_rejects_symlinks_in_ancestors_targets_and_trees(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        outside_file = outside / "secret"
        outside_file.write_text("keep", encoding="utf-8")

        try:
            stage_link = self.root / "stage-link"
            stage_link.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation not permitted in this environment")

        dest_str = str(self.stage)
        with self.assertRaisesRegex(ValueError, "must not be a symlink"):
            MOD.validate(str(stage_link), [])
        stage_link.unlink()

        (self.stage / "usr").mkdir(parents=True)
        (self.stage / "usr/bin").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "must not be a symlink"):
            MOD.validate(dest_str, ["file:/usr/bin/skillfs"])
        (self.stage / "usr/bin").unlink()

        (self.stage / "usr/bin").mkdir(parents=True)
        dangling = self.stage / "usr/bin/skillfs"
        dangling.symlink_to(self.root / "does-not-exist")
        with self.assertRaisesRegex(ValueError, "must not be a symlink"):
            MOD.validate(dest_str, ["file:/usr/bin/skillfs"])
        dangling.unlink()

        tree_dir = self.stage / "usr/share/skillfs"
        nested_dir = tree_dir / "openclaw/dist"
        nested_dir.mkdir(parents=True)

        leaf_link = tree_dir / "evil-link"
        leaf_link.symlink_to(outside_file)
        with self.assertRaisesRegex(
            ValueError, "installation tree contains a symlink"
        ):
            MOD.validate(dest_str, ["tree:/usr/share/skillfs"])
        leaf_link.unlink()

        tree_dangling = tree_dir / "dangling-link"
        tree_dangling.symlink_to(self.root / "missing-target")
        with self.assertRaisesRegex(
            ValueError, "installation tree contains a symlink"
        ):
            MOD.validate(dest_str, ["tree:/usr/share/skillfs"])
        tree_dangling.unlink()

        nested_link = nested_dir / "nested-evil-link"
        nested_link.symlink_to(outside_file)
        with self.assertRaisesRegex(
            ValueError, "installation tree contains a symlink"
        ):
            MOD.validate(dest_str, ["tree:/usr/share/skillfs"])
        nested_link.unlink()

        dir_link = tree_dir / "evil-dir"
        dir_link.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(
            ValueError, "installation tree contains a symlink"
        ):
            MOD.validate(dest_str, ["tree:/usr/share/skillfs"])


if __name__ == "__main__":
    unittest.main()
