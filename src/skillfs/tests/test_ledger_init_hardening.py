#!/usr/bin/env python3
"""Hardening regression tests for src/skillfs/container/ledger-init.py."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "container/ledger-init.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("ledger_init_hardening_mod", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = _load_module()


def _create_bundle(root: Path, skill_name: str = "demo") -> Path:
    package = root / "package"
    skill = package / skill_name
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Demo skill\n", encoding="utf-8")
    (skill / "scripts" / "run.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    return package


class LedgerInitHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.package = _create_bundle(self.root)
        self.source = self.root / "source"

    def test_rejects_non_directory_package_and_source(self) -> None:
        with self.assertRaises(FileNotFoundError):
            MOD.seed(self.root / "missing-package", self.source)

        package_file = self.root / "package-file"
        package_file.write_text("not a dir", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "package must be a directory"):
            MOD.seed(package_file, self.source)

        self.source.write_text("not a dir", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "source must be a directory"):
            MOD.seed(self.package, self.source)

    def test_rejects_overlapping_trees_and_empty_bundle(self) -> None:
        with self.assertRaisesRegex(ValueError, "separate trees"):
            MOD.seed(self.package, self.package)
        with self.assertRaisesRegex(ValueError, "separate trees"):
            MOD.seed(self.package, self.package / "nested")

        empty_package = self.root / "empty-package"
        empty_package.mkdir()
        with self.assertRaisesRegex(ValueError, "no flat skills"):
            MOD.seed(empty_package, self.source)

    def test_rejects_symlinked_source_parent_and_bundle_entries(self) -> None:
        real_target = self.root / "real-target"
        real_target.mkdir()
        link_source = self.root / "link-source"
        try:
            link_source.symlink_to(real_target, target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation not permitted in this environment")

        with self.assertRaisesRegex(ValueError, "source must not be a symlink"):
            MOD.seed(self.package, link_source)
        with self.assertRaisesRegex(ValueError, "source must not be a symlink"):
            MOD.seed(self.package, link_source / "nested-source")
        self.assertEqual(list(real_target.iterdir()), [])

        dangling_source = self.root / "dangling-source"
        dangling_source.symlink_to(self.root / "missing-target")
        with self.assertRaisesRegex(ValueError, "source must not be a symlink"):
            MOD.seed(self.package, dangling_source)

        external_skill = self.root / "external-skill"
        external_skill.mkdir()
        (external_skill / "SKILL.md").write_text("# External\n", encoding="utf-8")
        linked_package = self.root / "linked-package"
        linked_package.mkdir()
        (linked_package / "linked-demo").symlink_to(
            external_skill, target_is_directory=True
        )
        with self.assertRaisesRegex(ValueError, "bundle contains a link"):
            MOD.seed(linked_package, self.source)

        bundle_link = self.package / "demo" / "evil-link"
        bundle_link.symlink_to(self.package / "demo" / "SKILL.md")
        with self.assertRaisesRegex(ValueError, "bundle contains a link"):
            MOD.seed(self.package, self.source)
        bundle_link.unlink()

        meta = self.package / "demo" / ".skill-meta"
        meta.mkdir()
        with self.assertRaisesRegex(ValueError, "must not supply Ledger state"):
            MOD.seed(self.package, self.source)

    def test_rejects_symlinked_marker_even_when_contents_match(self) -> None:
        MOD.seed(self.package, self.source)
        marker = self.source / ".skillfs-seed.json"
        outside_marker = self.root / "outside-marker.json"
        outside_marker.write_text(marker.read_text(encoding="utf-8"), encoding="utf-8")
        marker.unlink()
        try:
            marker.symlink_to(outside_marker)
        except OSError:
            self.skipTest("symlink creation not permitted in this environment")
        with self.assertRaisesRegex(ValueError, "seed differs or is unrecognized"):
            MOD.seed(self.package, self.source)

    def test_link_detection_falls_back_to_reparse_tag_without_is_junction(self) -> None:
        class FakePath:
            def is_symlink(self) -> bool:
                return False

        junction_stat = types.SimpleNamespace(
            st_reparse_tag=getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
        )
        with (
            mock.patch.object(MOD.os, "name", "nt"),
            mock.patch.object(MOD.os, "lstat", return_value=junction_stat),
        ):
            self.assertTrue(MOD._is_link(FakePath()))
        with (
            mock.patch.object(MOD.os, "name", "nt"),
            mock.patch.object(
                MOD.os, "lstat", return_value=types.SimpleNamespace(st_reparse_tag=0)
            ),
        ):
            self.assertFalse(MOD._is_link(FakePath()))

    @unittest.skipUnless(os.name == "nt", "Windows NTFS junction test")
    def test_rejects_windows_junction_source_parent_bundle_and_marker(self) -> None:
        real_target = self.root / "junction-target"
        real_target.mkdir()

        def mklink_junction(link_path: Path, target_path: Path) -> None:
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
                check=False,
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                self.skipTest(f"mklink /J unavailable: {proc.stderr}")

        junction_source = self.root / "junction-source"
        mklink_junction(junction_source, real_target)
        with self.assertRaisesRegex(ValueError, "source must not be a symlink"):
            MOD.seed(self.package, junction_source)
        with self.assertRaisesRegex(ValueError, "source must not be a symlink"):
            MOD.seed(self.package, junction_source / "nested-source")
        self.assertEqual(list(real_target.iterdir()), [])

        MOD.seed(self.package, self.source)
        marker = self.source / ".skillfs-seed.json"
        marker.unlink()
        mklink_junction(marker, real_target)
        with self.assertRaisesRegex(ValueError, "seed differs or is unrecognized"):
            MOD.seed(self.package, self.source)
        self.assertEqual(list(real_target.iterdir()), [])

        junction_inside_bundle = self.package / "demo" / "sub-junction"
        mklink_junction(junction_inside_bundle, real_target)
        with self.assertRaisesRegex(ValueError, "bundle contains a link"):
            MOD.seed(self.package, self.root / "fresh-source")

    def test_inventory_uses_posix_keys_and_rejects_bad_markers(self) -> None:
        seeded = MOD.seed(self.package, self.source)
        self.assertEqual(seeded, [self.source / "demo"])
        marker = self.source / ".skillfs-seed.json"
        inventory = json.loads(marker.read_text(encoding="utf-8"))
        self.assertIn("demo/SKILL.md", inventory)
        self.assertIn("demo/scripts/run.sh", inventory)
        self.assertFalse(any("\\" in key for key in inventory))

        marker.unlink()
        with self.assertRaisesRegex(ValueError, "seed differs or is unrecognized"):
            MOD.seed(self.package, self.source)

        marker.mkdir()
        with self.assertRaisesRegex(ValueError, "seed differs or is unrecognized"):
            MOD.seed(self.package, self.source)
        marker.rmdir()

        deep_json = ("[" * 5000 + "]" * 5000).encode("ascii")
        for raw in (b"{truncated", b"\xff\xfe", deep_json):
            with self.subTest(size=len(raw)):
                marker.write_bytes(raw)
                with self.assertRaisesRegex(
                    ValueError, "seed differs or is unrecognized"
                ):
                    MOD.seed(self.package, self.source)

        marker.write_text(
            '{"other/SKILL.md": ["deadbeef", 0]}\n', encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "seed differs or is unrecognized"):
            MOD.seed(self.package, self.source)

    def test_utf8_marker_works_under_c_locale(self) -> None:
        MOD.seed(self.package, self.source)
        marker = self.source / ".skillfs-seed.json"
        marker.write_text(
            json.dumps({"技能/SKILL.md": ["deadbeef", 0]}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        probe = (
            "import importlib.util, pathlib, sys\n"
            "spec = importlib.util.spec_from_file_location('m', sys.argv[1])\n"
            "m = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(m)\n"
            "try:\n"
            "    m.seed(pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]))\n"
            "except ValueError as exc:\n"
            "    assert 'seed differs' in str(exc), str(exc)\n"
            "    assert exc.__cause__ is None, repr(exc.__cause__)\n"
            "else:\n"
            "    raise AssertionError('expected ValueError')\n"
        )
        env = {
            **os.environ,
            "PYTHONUTF8": "0",
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONCOERCECLOCALE": "0",
        }
        proc = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8=0",
                "-c",
                probe,
                str(SCRIPT),
                str(self.package),
                str(self.source),
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        if sys.getfilesystemencoding().lower().replace("-", "") == "utf8":
            utf8_package = _create_bundle(self.root / "utf8-roundtrip", skill_name="技能")
            utf8_source = self.root / "utf8-roundtrip" / "source"
            seeded = MOD.seed(utf8_package, utf8_source)
            self.assertEqual(seeded, [utf8_source / "技能"])
            utf8_marker = utf8_source / ".skillfs-seed.json"
            data = json.loads(utf8_marker.read_text(encoding="utf-8"))
            self.assertIn("技能/SKILL.md", data)

    def test_existing_source_allows_skill_meta_state(self) -> None:
        MOD.seed(self.package, self.source)
        meta = self.source / "demo" / ".skill-meta"
        meta.mkdir()
        (meta / "activation.json").write_text(
            '{"schemaVersion": 1}\n', encoding="utf-8"
        )
        orig_stat = Path.stat

        def fake_stat(path_self: Path, **kwargs):
            if path_self == self.source:
                return mock.Mock(st_uid=1000, st_mode=stat.S_IFDIR | 0o700)
            return orig_stat(path_self, **kwargs)

        with (
            mock.patch.object(os, "geteuid", create=True, return_value=1000),
            mock.patch.object(Path, "stat", fake_stat),
        ):
            self.assertEqual(
                MOD.seed(self.package, self.source),
                [self.source / "demo"],
            )

    def test_existing_source_wrong_uid_or_mode_is_rejected(self) -> None:
        MOD.seed(self.package, self.source)
        orig_stat = Path.stat

        def run_with_stat(fake_info):
            def fake_stat(path_self: Path, **kwargs):
                if path_self == self.source:
                    return fake_info
                return orig_stat(path_self, **kwargs)

            with (
                mock.patch.object(os, "geteuid", create=True, return_value=1000),
                mock.patch.object(Path, "stat", fake_stat),
            ):
                return MOD.seed(self.package, self.source)

        with self.assertRaisesRegex(ValueError, "owned by this UID with mode 0700"):
            run_with_stat(mock.Mock(st_uid=1000, st_mode=stat.S_IFDIR | 0o755))
        with self.assertRaisesRegex(ValueError, "owned by this UID with mode 0700"):
            run_with_stat(mock.Mock(st_uid=9999, st_mode=stat.S_IFDIR | 0o700))
        self.assertEqual(
            run_with_stat(mock.Mock(st_uid=1000, st_mode=stat.S_IFDIR | 0o700)),
            [self.source / "demo"],
        )


if __name__ == "__main__":
    unittest.main()
