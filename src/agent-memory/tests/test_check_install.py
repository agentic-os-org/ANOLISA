#!/usr/bin/env python3
"""Unit and CLI regression tests for src/agent-memory/packaging/check-install.py."""

from __future__ import annotations

import contextlib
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


class CheckInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    @contextlib.contextmanager
    def _virtual_posix_root(self):
        """Map '/__stage__...' into self.root on Windows and record raw MOD.Path inputs."""
        seen_paths: list[str] = []
        real_stage = self.root / "stage"

        if os.name == "posix":
            dest_str = str(real_stage)

            def track_path(raw: str | os.PathLike[str]) -> Path:
                seen_paths.append(os.fspath(raw))
                return Path(raw)

            with mock.patch.object(MOD, "Path", side_effect=track_path):
                yield dest_str, real_stage, seen_paths
            return

        prefix = "/__stage__"

        def map_path(raw: str | os.PathLike[str]) -> Path:
            text = os.fspath(raw)
            seen_paths.append(text)
            if text == prefix or text.startswith(prefix + "/"):
                rel = text[len(prefix) :].lstrip("/")
                return real_stage / rel if rel else real_stage
            return Path(raw)

        with mock.patch.object(MOD, "Path", side_effect=map_path):
            yield prefix, real_stage, seen_paths

    def test_cli_rejects_missing_args_and_invalid_targets_without_traceback(
        self,
    ) -> None:
        # Missing arguments must exit 1 with clean ERROR: usage (no IndexError traceback)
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

        # Invalid target syntax (no colon) reports clean ERROR via main()
        with self.assertRaises(SystemExit) as cm2:
            MOD.main(["", "no-colon-target"])
        self.assertIn(
            "ERROR: invalid installation target: no-colon-target", str(cm2.exception)
        )

        # Valid main() invocation succeeds cleanly
        with self._virtual_posix_root() as (dest_str, _, _):
            MOD.main([dest_str, "file:/usr/bin/agent-memory"])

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
            ("file:/usr/bin/agent-memory/", "invalid installation file target"),
        ):
            with (
                self.subTest(bad_target=bad_target),
                self.assertRaisesRegex(ValueError, expected),
            ):
                MOD.validate("", [bad_target])

    def test_valid_and_invalid_filesystem_targets(self) -> None:
        with self._virtual_posix_root() as (dest_str, real_stage, seen_paths):
            # 1. Valid fresh install with trailing-slash DESTDIR must not form '//'
            MOD.validate(
                dest_str + "/",
                ["file:/usr/bin/agent-memory", "tree:/usr/share/anolisa/adapters"],
            )
            self.assertIn(dest_str + "/usr/bin/agent-memory", seen_paths)
            self.assertIn(dest_str + "/usr/share/anolisa/adapters", seen_paths)
            self.assertTrue(all("//" not in p for p in seen_paths), seen_paths)

            # 2. Valid direct install with empty DESTDIR (file + tree, fresh & existing)
            MOD.validate(
                "",
                [
                    f"file:{dest_str}/usr/bin/agent-memory",
                    f"tree:{dest_str}/usr/share/anolisa/adapters",
                ],
            )

            # 3. Existing non-directory DESTDIR rejected even with empty target list
            real_stage.write_text("not a dir", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "DESTDIR is not a directory"):
                MOD.validate(dest_str, [])
            real_stage.unlink()

            # 4. Valid existing file and multi-level nested tree pass (staged & direct)
            bin_file = real_stage / "usr/bin/agent-memory"
            bin_file.parent.mkdir(parents=True)
            bin_file.write_text("binary", encoding="utf-8")
            tree_dir = real_stage / "usr/share/anolisa/adapters"
            nested_file = tree_dir / "openclaw/dist/nested/index.js"
            nested_file.parent.mkdir(parents=True)
            nested_file.write_text("export {};\n", encoding="utf-8")
            MOD.validate(
                dest_str,
                ["file:/usr/bin/agent-memory", "tree:/usr/share/anolisa/adapters"],
            )
            MOD.validate(
                "",
                [
                    f"file:{dest_str}/usr/bin/agent-memory",
                    f"tree:{dest_str}/usr/share/anolisa/adapters",
                ],
            )

            # 5. Non-directory ancestor rejected
            with self.assertRaisesRegex(
                ValueError, "installation ancestor is not a directory"
            ):
                MOD.validate(dest_str, ["file:/usr/bin/agent-memory/nested"])

            # 6. Directory at file target rejected
            with self.assertRaisesRegex(
                ValueError, "installation file target is not a file"
            ):
                MOD.validate(dest_str, ["file:/usr/share/anolisa/adapters"])

            # 7. Regular file at tree target rejected
            with self.assertRaisesRegex(
                ValueError, "installation tree target is not a directory"
            ):
                MOD.validate(dest_str, ["tree:/usr/bin/agent-memory"])

            # 8. Special file (e.g., FIFO) at file target & nested inside tree rejected
            orig_lstat = Path.lstat
            fifo_stat = mock.Mock(
                st_mode=stat.S_IFIFO | 0o600, st_file_attributes=0
            )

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
                MOD.validate(dest_str, ["file:/usr/bin/agent-memory"])

            with (
                mock.patch.object(Path, "lstat", fake_lstat),
                self.assertRaisesRegex(
                    ValueError, "installation tree contains a special file"
                ),
            ):
                MOD.validate(dest_str, ["tree:/usr/share/anolisa/adapters"])

    def test_tree_unreadable_subdir_fails_closed_and_main_reports_error(self) -> None:
        with self._virtual_posix_root() as (dest_str, real_stage, _):
            tree_dir = real_stage / "usr/share/anolisa/adapters"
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
                MOD.validate(dest_str, ["tree:/usr/share/anolisa/adapters"])

            with (
                mock.patch.object(MOD.os, "scandir", side_effect=fail_on_locked),
                self.assertRaises(SystemExit) as cm,
            ):
                MOD.main([dest_str, "tree:/usr/share/anolisa/adapters"])
            self.assertIn("ERROR:", str(cm.exception))
            self.assertIn("Permission denied", str(cm.exception))
            self.assertIsInstance(cm.exception.__cause__, PermissionError)

    def test_rejects_symlinks_in_ancestors_targets_and_trees(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        outside_file = outside / "secret"
        outside_file.write_text("keep", encoding="utf-8")

        with self._virtual_posix_root() as (dest_str, real_stage, _):
            # 1. Symlinked DESTDIR
            try:
                real_stage.symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("symlink creation not permitted in this environment")
            with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                MOD.validate(dest_str, [])
            real_stage.unlink()

            # 2. Symlinked ancestor directory
            (real_stage / "usr").mkdir(parents=True)
            (real_stage / "usr/bin").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                MOD.validate(dest_str, ["file:/usr/bin/agent-memory"])
            (real_stage / "usr/bin").unlink()

            # 3. Dangling symlink at file target
            (real_stage / "usr/bin").mkdir(parents=True)
            dangling = real_stage / "usr/bin/agent-memory"
            dangling.symlink_to(self.root / "does-not-exist")
            with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                MOD.validate(dest_str, ["file:/usr/bin/agent-memory"])
            dangling.unlink()

            # 4. Symlinked leaf, dangling symlink, subdir link & nested link inside tree
            tree_dir = real_stage / "usr/share/adapters"
            nested_dir = tree_dir / "openclaw/dist"
            nested_dir.mkdir(parents=True)

            leaf_link = tree_dir / "evil-link"
            leaf_link.symlink_to(outside_file)
            with self.assertRaisesRegex(
                ValueError, "installation tree contains a symlink"
            ):
                MOD.validate(dest_str, ["tree:/usr/share/adapters"])
            leaf_link.unlink()

            tree_dangling = tree_dir / "dangling-link"
            tree_dangling.symlink_to(self.root / "missing-target")
            with self.assertRaisesRegex(
                ValueError, "installation tree contains a symlink"
            ):
                MOD.validate(dest_str, ["tree:/usr/share/adapters"])
            tree_dangling.unlink()

            nested_link = nested_dir / "nested-evil-link"
            nested_link.symlink_to(outside_file)
            with self.assertRaisesRegex(
                ValueError, "installation tree contains a symlink"
            ):
                MOD.validate(dest_str, ["tree:/usr/share/adapters"])
            nested_link.unlink()

            dir_link = tree_dir / "evil-dir"
            dir_link.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(
                ValueError, "installation tree contains a symlink"
            ):
                MOD.validate(dest_str, ["tree:/usr/share/adapters"])

    def test_rejects_reparse_points_without_pathlib_junction_support(self) -> None:
        with self._virtual_posix_root() as (dest_str, stage, _):
            tree = stage / "share/adapters"
            tree.mkdir(parents=True)
            leaf = tree / "config.json"
            leaf.write_text("{}", encoding="utf-8")
            original = Path.lstat

            def with_reparse_point(path: Path):
                if marked in path.parents:
                    self.fail(f"probed a descendant of a reparse point: {path}")
                info = original(path)
                if path == marked:
                    return mock.Mock(
                        st_mode=info.st_mode,
                        st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                    )
                return info

            for marked, target, message in (
                (stage / "share", "file:/share/adapters/config.json", "must not be"),
                (leaf, "file:/share/adapters/config.json", "must not be"),
                (leaf, "tree:/share/adapters", "tree contains"),
            ):
                with (
                    self.subTest(marked=marked, target=target),
                    mock.patch.object(Path, "lstat", with_reparse_point),
                    self.assertRaisesRegex(ValueError, message + " a symlink"),
                ):
                    MOD.validate(dest_str, [target])

    @unittest.skipUnless(os.name == "nt", "Windows NTFS junction test")
    def test_rejects_windows_junction_in_ancestors_and_tree(self) -> None:
        outside = self.root / "junction-outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("keep", encoding="utf-8")

        def mklink_junction(link_path: Path, target_path: Path) -> None:
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
                check=False,
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                self.skipTest(f"mklink /J unavailable: {proc.stderr}")

        with self._virtual_posix_root() as (dest_str, real_stage, _):
            # 1. Junction DESTDIR itself
            mklink_junction(real_stage, outside)
            with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                MOD.validate(dest_str, [])
            real_stage.unlink()

            # 2. Junction ancestor
            (real_stage / "usr").mkdir(parents=True)
            junc_bin = real_stage / "usr/bin"
            mklink_junction(junc_bin, outside)
            with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                MOD.validate(dest_str, ["file:/usr/bin/agent-memory"])
            junc_bin.unlink()

            # 3. Junction inside nested tree (must reject without traversing target)
            nested_dir = real_stage / "usr/share/adapters/nested"
            nested_dir.mkdir(parents=True)
            mklink_junction(nested_dir / "junc-sub", outside)
            with self.assertRaisesRegex(
                ValueError, "installation tree contains a symlink"
            ):
                MOD.validate(dest_str, ["tree:/usr/share/adapters"])


if __name__ == "__main__":
    unittest.main()
