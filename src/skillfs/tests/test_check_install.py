#!/usr/bin/env python3
"""Unit and CLI regression tests for src/skillfs/packaging/check-install.py."""

from __future__ import annotations

import errno
import importlib.util
import os
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "packaging/check-install.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("skillfs_check_install_mod", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = _load_module()


class SkillfsCheckInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.stage = self.root / "stage"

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
            (r"/tmp\stage", "non-root temporary directory"),
            ("/tmp/../escape", "DESTDIR contains traversal"),
            ("/tmp/./stage", "DESTDIR contains traversal"),
        ):
            with self.subTest(bad_dest=bad_dest):
                with self.assertRaisesRegex(ValueError, expected):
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
            with self.subTest(bad_target=bad_target):
                with self.assertRaisesRegex(ValueError, expected):
                    MOD.validate("", [bad_target])

    def test_valid_and_invalid_filesystem_targets(self) -> None:
        dest_str = str(self.stage)
        seen_paths: list[str] = []

        def track_path(raw: str | os.PathLike[str]) -> Path:
            seen_paths.append(os.fspath(raw))
            return Path(raw)

        # 1. Trailing-slash DESTDIR must not form '//'
        with mock.patch.object(MOD, "Path", side_effect=track_path):
            MOD.validate(
                dest_str + "/",
                ["file:/usr/bin/skillfs", "tree:/usr/share/anolisa/skills/skillfs-mount"],
            )
        self.assertIn(dest_str + "/usr/bin/skillfs", seen_paths)
        self.assertIn(
            dest_str + "/usr/share/anolisa/skills/skillfs-mount", seen_paths
        )
        self.assertTrue(all("//" not in p for p in seen_paths), seen_paths)

        # 2. Existing non-directory DESTDIR rejected even with empty target list
        self.stage.write_text("not a dir", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "DESTDIR is not a directory"):
            MOD.validate(dest_str, [])
        self.stage.unlink()

        # 3. Valid existing file and nested tree pass
        bin_file = self.stage / "usr/bin/skillfs"
        bin_file.parent.mkdir(parents=True)
        bin_file.write_text("binary", encoding="utf-8")
        tree_dir = self.stage / "usr/share/anolisa/skills/skillfs-mount"
        nested_file = tree_dir / "scripts/mount.py"
        nested_file.parent.mkdir(parents=True)
        nested_file.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        MOD.validate(
            dest_str,
            ["file:/usr/bin/skillfs", "tree:/usr/share/anolisa/skills/skillfs-mount"],
        )

        # 4. Non-directory ancestor, directory at file target, file at tree target
        with self.assertRaisesRegex(
            ValueError, "installation ancestor is not a directory"
        ):
            MOD.validate(dest_str, ["file:/usr/bin/skillfs/nested"])

        with self.assertRaisesRegex(
            ValueError, "installation file target is not a file"
        ):
            MOD.validate(dest_str, ["file:/usr/share/anolisa/skills/skillfs-mount"])

        with self.assertRaisesRegex(
            ValueError, "installation tree target is not a directory"
        ):
            MOD.validate(dest_str, ["tree:/usr/bin/skillfs"])

        # 5. Special file (e.g., FIFO) at file target & nested inside tree rejected
        orig_lstat = Path.lstat
        fifo_stat = types.SimpleNamespace(st_mode=stat.S_IFIFO | 0o600)

        def fake_lstat(path_self: Path, **kwargs):
            if path_self in (bin_file, nested_file):
                return fifo_stat
            return orig_lstat(path_self, **kwargs)

        with mock.patch.object(Path, "lstat", fake_lstat):
            with self.assertRaisesRegex(
                ValueError, "installation file target is not a file"
            ):
                MOD.validate(dest_str, ["file:/usr/bin/skillfs"])

        with mock.patch.object(Path, "lstat", fake_lstat):
            with self.assertRaisesRegex(
                ValueError, "installation tree contains a special file"
            ):
                MOD.validate(
                    dest_str, ["tree:/usr/share/anolisa/skills/skillfs-mount"]
                )

    def test_tree_unreadable_subdir_fails_closed_and_main_reports_error(self) -> None:
        dest_str = str(self.stage)
        tree_dir = self.stage / "usr/share/anolisa/skills/skillfs-mount"
        locked_dir = tree_dir / "nested/locked"
        locked_dir.mkdir(parents=True)
        (tree_dir / "nested/SKILL.md").write_text("# skill\n", encoding="utf-8")

        orig_scandir = os.scandir

        def fail_on_locked(path="."):
            if Path(path) == locked_dir:
                raise PermissionError(13, "Permission denied", str(path))
            return orig_scandir(path)

        with mock.patch.object(MOD.os, "scandir", side_effect=fail_on_locked):
            with self.assertRaises(PermissionError):
                MOD.validate(
                    dest_str, ["tree:/usr/share/anolisa/skills/skillfs-mount"]
                )

        with mock.patch.object(MOD.os, "scandir", side_effect=fail_on_locked):
            with self.assertRaises(SystemExit) as cm:
                MOD.main([dest_str, "tree:/usr/share/anolisa/skills/skillfs-mount"])
        self.assertIn("ERROR:", str(cm.exception))
        self.assertIn("Permission denied", str(cm.exception))
        self.assertIsInstance(cm.exception.__cause__, PermissionError)

    def test_rejects_symlinks_in_ancestors_targets_and_trees(self) -> None:
        dest_str = str(self.stage)
        outside = self.root / "outside"
        outside.mkdir()
        outside_file = outside / "secret"
        outside_file.write_text("keep", encoding="utf-8")

        self.stage.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "must not be a symlink"):
            MOD.validate(dest_str, [])
        self.stage.unlink()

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

        tree_dir = self.stage / "usr/share/skills"
        nested_dir = tree_dir / "skillfs-mount/scripts"
        nested_dir.mkdir(parents=True)

        nested_link = nested_dir / "evil-link"
        nested_link.symlink_to(outside_file)
        with self.assertRaisesRegex(
            ValueError, "installation tree contains a symlink"
        ):
            MOD.validate(dest_str, ["tree:/usr/share/skills"])
        nested_link.unlink()

        dir_link = tree_dir / "evil-dir"
        dir_link.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(
            ValueError, "installation tree contains a symlink"
        ):
            MOD.validate(dest_str, ["tree:/usr/share/skills"])

    def test_is_link_handles_eloop_and_propagates_permission_error(self) -> None:
        dest_str = str(self.stage)
        orig_lstat = Path.lstat
        symlink_stat = types.SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)

        loop_dir = self.stage / "usr/bin"
        loop_dir.mkdir(parents=True)
        leaf = loop_dir / "skillfs"

        def fake_loop_lstat(path_self: Path, **kwargs):
            if path_self == leaf:
                raise OSError(errno.ELOOP, "symlink loop")
            if path_self == loop_dir:
                return symlink_stat
            return orig_lstat(path_self, **kwargs)

        with mock.patch.object(Path, "lstat", fake_loop_lstat):
            with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                MOD.validate(dest_str, ["file:/usr/bin/skillfs"])

        def fake_perm_lstat(path_self: Path, **kwargs):
            if path_self == leaf:
                raise PermissionError(13, "Permission denied", str(path_self))
            return orig_lstat(path_self, **kwargs)

        with mock.patch.object(Path, "lstat", fake_perm_lstat):
            with self.assertRaises(PermissionError):
                MOD.validate(dest_str, ["file:/usr/bin/skillfs"])


if __name__ == "__main__":
    unittest.main()
