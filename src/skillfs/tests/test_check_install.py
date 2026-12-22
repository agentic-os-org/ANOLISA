#!/usr/bin/env python3
"""Unit and CLI regression tests for src/skillfs/packaging/check-install.py."""

from __future__ import annotations

import contextlib
import importlib.util
import os
import socket
import stat
import subprocess
import sys
import tempfile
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

        with self._virtual_posix_root() as (dest_str, _, _):
            MOD.main([dest_str, "file:/usr/local/bin/skillfs"])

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
            err = self.assertRaisesRegex(ValueError, expected)
            with self.subTest(bad_dest=bad_dest), err:
                MOD.validate(bad_dest, [])

        for bad_target, expected in (
            ("", "invalid installation target"),
            ("missing-colon", "invalid installation target"),
            (":", "invalid installation target"),
            ("file:", "invalid installation target"),
            ("tree:", "invalid installation target"),
            ("FILE:/usr/local/bin/skillfs", "invalid installation target"),
            ("File:/usr/local/bin/skillfs", "invalid installation target"),
            ("dir:/usr/local/bin/x", "invalid installation target"),
            ("file:relative/path", "invalid installation target"),
            ("file://unc/path", "invalid installation target"),
            ("file:/usr/local/bin/a\x00b", "invalid installation target"),
            (r"file:/usr\..\..\outside", "invalid installation target"),
            (r"tree:/usr\..\share", "invalid installation target"),
            ("file:/usr/../etc/passwd", "contains traversal"),
            ("tree:/usr/./share", "contains traversal"),
            ("file:/", "must not be the filesystem root"),
            ("tree:///", "invalid installation target"),
            ("tree:/", "must not be the filesystem root"),
            ("file:/usr/local/bin/skillfs/", "invalid installation file target"),
        ):
            err = self.assertRaisesRegex(ValueError, expected)
            with self.subTest(bad_target=bad_target), err:
                MOD.validate("", [bad_target])

    def test_valid_and_invalid_filesystem_targets(self) -> None:
        MOD.validate("", [])
        with self._virtual_posix_root() as (dest_str, real_stage, seen_paths):
            MOD.validate(
                dest_str + "/",
                [
                    "file:/usr/local/bin/skillfs",
                    "tree:/usr/local/share/anolisa/skills/skillfs-mount",
                ],
            )
            self.assertIn(dest_str + "/usr/local/bin/skillfs", seen_paths)
            self.assertIn(
                dest_str + "/usr/local/share/anolisa/skills/skillfs-mount", seen_paths
            )
            self.assertTrue(all("//" not in p for p in seen_paths), seen_paths)

            MOD.validate(
                "",
                [
                    f"file:{dest_str}/usr/local/bin/skillfs",
                    f"tree:{dest_str}/usr/local/share/anolisa/skills/skillfs-mount/",
                ],
            )

            real_stage.write_text("not a dir", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "DESTDIR is not a directory"):
                MOD.validate(dest_str, [])
            real_stage.unlink()

            bin_file = real_stage / "usr/local/bin/skillfs"
            bin_file.parent.mkdir(parents=True)
            bin_file.write_text("binary", encoding="utf-8")
            tree_dir = real_stage / "usr/local/share/anolisa/skills/skillfs-mount"
            nested_file = tree_dir / "scripts/helper.py"
            nested_file.parent.mkdir(parents=True)
            nested_file.write_text("print('ok')\n", encoding="utf-8")
            MOD.validate(
                dest_str,
                [
                    "file:/usr/local/bin/skillfs",
                    "tree:/usr/local/share/anolisa/skills/skillfs-mount",
                ],
            )
            MOD.validate(
                "",
                [
                    f"file:{dest_str}/usr/local/bin/skillfs",
                    f"tree:{dest_str}/usr/local/share/anolisa/skills/skillfs-mount/",
                ],
            )

            with self.assertRaisesRegex(
                ValueError, "installation ancestor is not a directory"
            ):
                MOD.validate(dest_str, ["file:/usr/local/bin/skillfs/nested"])

            with self.assertRaisesRegex(
                ValueError, "installation file target is not a file"
            ):
                MOD.validate(
                    dest_str, ["file:/usr/local/share/anolisa/skills/skillfs-mount"]
                )

            with self.assertRaisesRegex(
                ValueError, "installation tree target is not a directory"
            ):
                MOD.validate(dest_str, ["tree:/usr/local/bin/skillfs"])

            orig_lstat = Path.lstat
            fifo_stat = mock.Mock(st_mode=stat.S_IFIFO | 0o600)

            def fake_lstat(path_self: Path, **kwargs):
                if path_self in (bin_file, nested_file):
                    return fifo_stat
                return orig_lstat(path_self, **kwargs)

            err_file = self.assertRaisesRegex(
                ValueError, "installation file target is not a file"
            )
            with mock.patch.object(Path, "lstat", fake_lstat), err_file:
                MOD.validate(dest_str, ["file:/usr/local/bin/skillfs"])

            err_tree = self.assertRaisesRegex(
                ValueError, "installation tree contains a special file"
            )
            with mock.patch.object(Path, "lstat", fake_lstat), err_tree:
                MOD.validate(
                    dest_str,
                    ["tree:/usr/local/share/anolisa/skills/skillfs-mount/"],
                )

    @unittest.skipUnless(os.name == "posix", "POSIX real FIFO and UNIX socket test")
    def test_posix_real_fifo_and_unix_socket_rejected(self) -> None:
        with self._virtual_posix_root() as (dest_str, real_stage, _):
            os.mkfifo(real_stage)
            with self.assertRaisesRegex(ValueError, "DESTDIR is not a directory"):
                MOD.validate(dest_str, [])
            real_stage.unlink()

            bin_dir = real_stage / "usr/local/bin"
            bin_dir.mkdir(parents=True)
            fifo_file = bin_dir / "skillfs"
            os.mkfifo(fifo_file)
            with self.assertRaisesRegex(
                ValueError, "installation file target is not a file"
            ):
                MOD.validate(dest_str, ["file:/usr/local/bin/skillfs"])
            fifo_file.unlink()

            tree_dir = real_stage / "usr/local/share/skillfs-mount"
            tree_dir.mkdir(parents=True)
            tree_fifo = tree_dir / "pipe"
            os.mkfifo(tree_fifo)
            with self.assertRaisesRegex(
                ValueError, "installation tree contains a special file"
            ):
                MOD.validate(dest_str, ["tree:/usr/local/share/skillfs-mount"])
            tree_fifo.unlink()

            if hasattr(socket, "AF_UNIX"):
                file_sock_path = real_stage / "s"
                file_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    file_sock.bind(str(file_sock_path))
                    with self.assertRaisesRegex(
                        ValueError, "installation file target is not a file"
                    ):
                        MOD.validate(dest_str, ["file:/s"])
                finally:
                    file_sock.close()
                    with contextlib.suppress(FileNotFoundError):
                        file_sock_path.unlink()

                short_tree = real_stage / "t"
                short_tree.mkdir(parents=True, exist_ok=True)
                sock_path = short_tree / "s"
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    sock.bind(str(sock_path))
                    with self.assertRaisesRegex(
                        ValueError, "installation tree contains a special file"
                    ):
                        MOD.validate(dest_str, ["tree:/t"])
                finally:
                    sock.close()
                    with contextlib.suppress(FileNotFoundError):
                        sock_path.unlink()

    def test_tree_unreadable_subdir_fails_closed_and_main_reports_error(self) -> None:
        with self._virtual_posix_root() as (dest_str, real_stage, _):
            tree_dir = real_stage / "usr/local/share/anolisa/skills/skillfs-mount"
            locked_dir = tree_dir / "nested/locked"
            locked_dir.mkdir(parents=True)
            (tree_dir / "nested/ok.py").write_text("ok = 1\n", encoding="utf-8")

            orig_scandir = os.scandir

            def fail_on_locked(path="."):
                if Path(path) == locked_dir:
                    raise PermissionError(13, "Permission denied", str(path))
                return orig_scandir(path)

            patch_scandir = mock.patch.object(
                MOD.os, "scandir", side_effect=fail_on_locked
            )
            with patch_scandir, self.assertRaises(PermissionError):
                MOD.validate(
                    dest_str,
                    ["tree:/usr/local/share/anolisa/skills/skillfs-mount"],
                )

            patch_scandir = mock.patch.object(
                MOD.os, "scandir", side_effect=fail_on_locked
            )
            with patch_scandir, self.assertRaises(SystemExit) as cm:
                MOD.main(
                    [
                        dest_str,
                        "tree:/usr/local/share/anolisa/skills/skillfs-mount",
                    ]
                )
            self.assertIn("ERROR:", str(cm.exception))
            self.assertIn("Permission denied", str(cm.exception))
            self.assertIsInstance(cm.exception.__cause__, PermissionError)

    def test_rejects_symlinks_in_ancestors_targets_and_trees(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        outside_file = outside / "secret"
        outside_file.write_text("keep", encoding="utf-8")

        with self._virtual_posix_root() as (dest_str, real_stage, _):
            try:
                real_stage.symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("symlink creation not permitted in this environment")
            with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                MOD.validate(dest_str, [])
            real_stage.unlink()

            real_stage.symlink_to(self.root / "missing-dest", target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                MOD.validate(dest_str, [])
            real_stage.unlink()

            (real_stage / "usr/local").mkdir(parents=True)
            (real_stage / "usr/local/bin").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                MOD.validate(dest_str, ["file:/usr/local/bin/skillfs"])
            (real_stage / "usr/local/bin").unlink()

            (real_stage / "usr/local/bin").mkdir(parents=True)
            dangling = real_stage / "usr/local/bin/skillfs"
            dangling.symlink_to(self.root / "does-not-exist")
            with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                MOD.validate(dest_str, ["file:/usr/local/bin/skillfs"])
            dangling.unlink()

            tree_dir = real_stage / "usr/local/share/skills"
            nested_dir = tree_dir / "skillfs-mount/scripts"
            nested_dir.mkdir(parents=True)

            leaf_link = tree_dir / "evil-link"
            leaf_link.symlink_to(outside_file)
            with self.assertRaisesRegex(
                ValueError, "installation tree contains a symlink"
            ):
                MOD.validate(dest_str, ["tree:/usr/local/share/skills"])
            leaf_link.unlink()

            tree_dangling = tree_dir / "dangling-link"
            tree_dangling.symlink_to(self.root / "missing-target")
            with self.assertRaisesRegex(
                ValueError, "installation tree contains a symlink"
            ):
                MOD.validate(dest_str, ["tree:/usr/local/share/skills"])
            tree_dangling.unlink()

            nested_link = nested_dir / "nested-evil-link"
            nested_link.symlink_to(outside_file)
            with self.assertRaisesRegex(
                ValueError, "installation tree contains a symlink"
            ):
                MOD.validate(dest_str, ["tree:/usr/local/share/skills"])
            nested_link.unlink()

            dir_link = tree_dir / "evil-dir"
            dir_link.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(
                ValueError, "installation tree contains a symlink"
            ):
                MOD.validate(dest_str, ["tree:/usr/local/share/skills"])

    def test_is_junction_fallback_for_python_below_312(self) -> None:
        class FakePathNoJunction:
            pass

        fake_path = FakePathNoJunction()
        with mock.patch.object(MOD.os, "name", "posix"):
            self.assertFalse(MOD._is_junction(fake_path))  # type: ignore[arg-type]

        with mock.patch.object(MOD.os, "name", "nt"):
            with mock.patch.object(MOD.os, "lstat", side_effect=FileNotFoundError):
                self.assertFalse(MOD._is_junction(fake_path))  # type: ignore[arg-type]

            reparse_stat = mock.Mock(st_reparse_tag=MOD._IO_REPARSE_TAG_MOUNT_POINT)
            with mock.patch.object(MOD.os, "lstat", return_value=reparse_stat):
                self.assertTrue(MOD._is_junction(fake_path))  # type: ignore[arg-type]

            regular_stat = mock.Mock(st_reparse_tag=0)
            with mock.patch.object(MOD.os, "lstat", return_value=regular_stat):
                self.assertFalse(MOD._is_junction(fake_path))  # type: ignore[arg-type]

            symlink_stat = mock.Mock(st_reparse_tag=0xA000000C)
            with mock.patch.object(MOD.os, "lstat", return_value=symlink_stat):
                self.assertFalse(MOD._is_junction(fake_path))  # type: ignore[arg-type]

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
            mklink_junction(real_stage, outside)
            with self.assertRaisesRegex(ValueError, "must not be a junction"):
                MOD.validate(dest_str, [])
            real_stage.unlink()

            (real_stage / "usr/local").mkdir(parents=True)
            junc_bin = real_stage / "usr/local/bin"
            mklink_junction(junc_bin, outside)
            with self.assertRaisesRegex(ValueError, "must not be a junction"):
                MOD.validate(dest_str, ["file:/usr/local/bin/skillfs"])
            junc_bin.unlink()

            junc_bin.mkdir(parents=True)
            junc_file = junc_bin / "skillfs"
            mklink_junction(junc_file, outside)
            with self.assertRaisesRegex(ValueError, "must not be a junction"):
                MOD.validate(dest_str, ["file:/usr/local/bin/skillfs"])
            junc_file.unlink()

            nested_dir = real_stage / "usr/local/share/skills/nested"
            nested_dir.mkdir(parents=True)
            junc_sub = nested_dir / "junc-sub"
            mklink_junction(junc_sub, outside)
            with self.assertRaisesRegex(
                ValueError, "installation tree contains a junction"
            ):
                MOD.validate(dest_str, ["tree:/usr/local/share/skills"])
            junc_sub.unlink()

            vanished_tree_target = self.root / "vanished-tree-target"
            vanished_tree_target.mkdir()
            dangling_tree_junc = nested_dir / "dangling-junc"
            mklink_junction(dangling_tree_junc, vanished_tree_target)
            vanished_tree_target.rmdir()
            with self.assertRaisesRegex(
                ValueError, "installation tree contains a junction"
            ):
                MOD.validate(dest_str, ["tree:/usr/local/share/skills"])
            dangling_tree_junc.unlink()

            vanished_dest_target = self.root / "vanished-dest-target"
            vanished_dest_target.mkdir()
            dangling_dest = real_stage / "dangling-dest"
            mklink_junction(dangling_dest, vanished_dest_target)
            vanished_dest_target.rmdir()
            with self.assertRaisesRegex(ValueError, "must not be a junction"):
                MOD.validate(dest_str + "/dangling-dest", [])
            dangling_dest.unlink()


if __name__ == "__main__":
    unittest.main()
