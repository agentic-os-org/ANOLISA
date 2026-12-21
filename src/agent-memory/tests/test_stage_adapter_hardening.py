#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for agent-memory stage-adapter validation, symlink safety, and atomic writes."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "packaging" / "stage-adapter.py"


def _load_stage_adapter() -> ModuleType:
    spec = importlib.util.spec_from_file_location("stage_adapter_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed_adapter(
    root: Path,
    *,
    files_field: object = None,
    include_index: bool = True,
    extra_meta: dict[str, object] | None = None,
) -> Path:
    adapter = root / "adapter"
    pkg = adapter / "openclaw"
    (pkg / "dist" / "nested").mkdir(parents=True)
    (pkg / "scripts").mkdir(parents=True)
    (adapter / "manifest.json").write_text(
        '{"name":"agent-memory"}\n', encoding="utf-8"
    )
    (pkg / "openclaw.plugin.json").write_text('{"id":"memory"}\n', encoding="utf-8")
    (pkg / "scripts" / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if include_index:
        (pkg / "dist" / "index.js").write_text("export default {};\n", encoding="utf-8")
    (pkg / "dist" / "nested" / "helper.js").write_text("export {};\n", encoding="utf-8")
    (pkg / "dist" / "build-meta.json").write_text('{"skip":true}\n', encoding="utf-8")
    pkg_json: dict[str, object] = {
        "name": "memory-anolisa-openclaw-plugin",
        "files": ["dist/", "openclaw.plugin.json", "scripts/"]
        if files_field is None
        else files_field,
    }
    if extra_meta:
        pkg_json.update(extra_meta)
    (pkg / "package.json").write_text(
        json.dumps(pkg_json, ensure_ascii=False), encoding="utf-8"
    )
    return adapter


def _symlink_or_skip(
    test_case: unittest.TestCase,
    link_path: Path,
    target: Path,
    *,
    target_is_directory: bool = False,
) -> None:
    try:
        link_path.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as exc:
        test_case.skipTest(f"symlinks unavailable: {exc}")


def _junction_or_skip(
    test_case: unittest.TestCase, link_path: Path, target: Path
) -> None:
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link_path), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        test_case.skipTest(f"mklink /J unavailable: {proc.stderr}")


class StageAdapterHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(prefix="stage-adapter-test-")
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name).resolve()
        self.mod = _load_stage_adapter()

    def test_runtime_files_and_stage_happy_path_chmod_and_build_meta_exclusion(
        self,
    ) -> None:
        source = _seed_adapter(self.root)
        destination = self.root / "staged"
        chmod_calls: list[tuple[str, int]] = []
        real_chmod = self.mod.os.chmod

        def _record_chmod(
            path: os.PathLike[str] | str, mode: int, *args: object, **kwargs: object
        ) -> None:
            chmod_calls.append((os.path.basename(os.fspath(path)), mode))
            real_chmod(path, mode, *args, **kwargs)

        with mock.patch.object(self.mod.os, "chmod", side_effect=_record_chmod):
            self.mod.stage(source, destination)

        self.assertTrue((destination / "manifest.json").is_file())
        self.assertTrue((destination / "openclaw" / "package.json").is_file())
        self.assertTrue((destination / "openclaw" / "dist" / "index.js").is_file())
        self.assertTrue(
            (destination / "openclaw" / "dist" / "nested" / "helper.js").is_file()
        )
        self.assertTrue((destination / "openclaw" / "scripts" / "install.sh").is_file())
        self.assertFalse(
            (destination / "openclaw" / "dist" / "build-meta.json").exists()
        )

        sh_modes = [
            mode for name, mode in chmod_calls if name.startswith(".install.sh.")
        ]
        js_modes = [mode for name, mode in chmod_calls if name.startswith(".index.js.")]
        self.assertEqual(sh_modes, [0o755])
        self.assertEqual(js_modes, [0o644])

    def test_runtime_files_rejects_malformed_package_json_files_and_dist_dir(
        self,
    ) -> None:
        for label, content in (
            ("json-array", "[]"),
            ("invalid-json", "{broken"),
            ("files-string", json.dumps({"files": "dist"})),
            ("files-null", json.dumps({"files": None})),
            ("files-non-str-entry", json.dumps({"files": ["dist/", 123]})),
            ("files-empty-entry", json.dumps({"files": [""]})),
            ("files-dot-entry", json.dumps({"files": ["."]})),
            ("files-backslash", json.dumps({"files": ["dist\\..\\secret"]})),
            ("files-drive", json.dumps({"files": ["C:dist/index.js"]})),
            ("files-nul", json.dumps({"files": ["dist\x00/index.js"]})),
            ("files-parent", json.dumps({"files": ["../manifest.json"]})),
            ("files-abs", json.dumps({"files": ["/etc/passwd"]})),
            ("files-missing", json.dumps({"files": ["dist/", "does-not-exist.txt"]})),
            (
                "files-trailing-slash-file",
                json.dumps({"files": ["dist/index.js/", "openclaw.plugin.json"]}),
            ),
        ):
            with self.subTest(label=label):
                case_root = self.root / f"bad-{label}"
                source = _seed_adapter(case_root)
                (source / "openclaw" / "package.json").write_text(
                    content, encoding="utf-8"
                )
                with self.assertRaises(ValueError):
                    self.mod.runtime_files(source)

        missing_index = _seed_adapter(self.root / "no-index", include_index=False)
        with self.assertRaisesRegex(ValueError, "missing dist/index.js"):
            self.mod.runtime_files(missing_index)

        alt_dist = self.root / "alt-dist"
        alt_dist.mkdir()
        (alt_dist / "index.js").write_text("export default 2;\n", encoding="utf-8")
        files = self.mod.runtime_files(missing_index, dist_dir=alt_dist)
        self.assertEqual(files[Path("openclaw/dist/index.js")], alt_dist / "index.js")

        file_dist = self.root / "not-a-dir"
        file_dist.write_text("file", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid or linked dist_dir"):
            self.mod.runtime_files(missing_index, dist_dir=file_dist)

        missing_pkg = _seed_adapter(self.root / "missing-pkg")
        (missing_pkg / "openclaw" / "package.json").unlink()
        with self.assertRaisesRegex(ValueError, "missing or linked runtime file"):
            self.mod.runtime_files(missing_pkg)

        missing_manifest = _seed_adapter(self.root / "missing-manifest")
        (missing_manifest / "manifest.json").unlink()
        with self.assertRaisesRegex(ValueError, "missing or linked runtime file"):
            self.mod.runtime_files(missing_manifest)

        dir_manifest = _seed_adapter(self.root / "dir-manifest")
        (dir_manifest / "manifest.json").unlink()
        (dir_manifest / "manifest.json").mkdir()
        with self.assertRaisesRegex(ValueError, "missing or linked runtime file"):
            self.mod.runtime_files(dir_manifest)

    def test_runtime_files_rejects_special_non_file_non_dir_path(self) -> None:
        source = _seed_adapter(
            self.root / "special-node",
            files_field=["dist/index.js", "openclaw.plugin.json"],
        )
        index_path = source / "openclaw" / "dist" / "index.js"
        real_is_file = Path.is_file
        real_is_dir = Path.is_dir

        def fake_is_file(self_path: Path) -> bool:
            if self_path == index_path:
                return False
            return real_is_file(self_path)

        def fake_is_dir(self_path: Path) -> bool:
            if self_path == index_path:
                return False
            return real_is_dir(self_path)

        with (
            mock.patch.object(Path, "is_file", fake_is_file),
            mock.patch.object(Path, "is_dir", fake_is_dir),
            self.assertRaisesRegex(ValueError, "unsupported runtime path type"),
        ):
            self.mod.runtime_files(source)

    def test_runtime_files_and_stage_reject_all_symlink_positions(self) -> None:
        outside = self.root / "outside-sym"
        outside.mkdir()
        outside_file = outside / "index.js"
        outside_file.write_text("evil();\n", encoding="utf-8")

        # 1. openclaw/ itself is a symlink
        s_openclaw = _seed_adapter(self.root / "sym-openclaw")
        real_openclaw = self.root / "moved-openclaw"
        (s_openclaw / "openclaw").rename(real_openclaw)
        _symlink_or_skip(
            self, s_openclaw / "openclaw", real_openclaw, target_is_directory=True
        )
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.mod.runtime_files(s_openclaw)

        # 2. manifest.json is a symlink
        s_manifest = _seed_adapter(self.root / "sym-manifest")
        (s_manifest / "manifest.json").unlink()
        _symlink_or_skip(self, s_manifest / "manifest.json", outside_file)
        with self.assertRaisesRegex(ValueError, "missing or linked runtime file"):
            self.mod.runtime_files(s_manifest)

        # 3. package.json is a symlink
        s_pkg = _seed_adapter(self.root / "sym-pkg")
        (s_pkg / "openclaw" / "package.json").unlink()
        _symlink_or_skip(self, s_pkg / "openclaw" / "package.json", outside_file)
        with self.assertRaisesRegex(ValueError, "missing or linked runtime file"):
            self.mod.runtime_files(s_pkg)

        # 4. dist_dir itself is a symlink & intermediate symlink inside dist_dir
        s_dist_override = _seed_adapter(
            self.root / "sym-dist-override",
            files_field=["dist/sub/index.js", "dist/index.js"],
            include_index=False,
        )
        linked_dist = self.root / "linked-dist"
        _symlink_or_skip(self, linked_dist, outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "dist_dir"):
            self.mod.runtime_files(s_dist_override, dist_dir=linked_dist)

        real_dist_override = self.root / "real-dist-override"
        real_dist_override.mkdir()
        (real_dist_override / "index.js").write_text("ok\n", encoding="utf-8")
        _symlink_or_skip(
            self, real_dist_override / "sub", outside, target_is_directory=True
        )
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.mod.runtime_files(s_dist_override, dist_dir=real_dist_override)

        # 5. intermediate symlink directory inside source/openclaw
        s_inter = _seed_adapter(
            self.root / "sym-intermediate",
            files_field=["dist/index.js", "openclaw.plugin.json"],
            include_index=False,
        )
        dist_dir = s_inter / "openclaw" / "dist"
        (dist_dir / "nested" / "helper.js").unlink()
        (dist_dir / "nested").rmdir()
        (dist_dir / "build-meta.json").unlink()
        dist_dir.rmdir()
        _symlink_or_skip(self, dist_dir, outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.mod.runtime_files(s_inter)

        # 6. symlink nested inside declared directory (rglob hit)
        s_rglob = _seed_adapter(self.root / "sym-rglob")
        _symlink_or_skip(
            self, s_rglob / "openclaw" / "dist" / "sneaky.js", outside_file
        )
        with self.assertRaisesRegex(ValueError, "contains a symlink"):
            self.mod.runtime_files(s_rglob)

        # 7. stage() destination ancestor symlink, raw dotdot link, and leaf target symlink
        clean_src = _seed_adapter(self.root / "clean-src")
        dest_link = self.root / "dest-link"
        _symlink_or_skip(self, dest_link, outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "must not be a symlink"):
            self.mod.stage(clean_src, dest_link / "staged")
        with self.assertRaisesRegex(ValueError, "must not be a symlink"):
            self.mod.stage(clean_src, dest_link / ".." / "escaped-out")

        dest_leaf = self.root / "dest-leaf"
        (dest_leaf / "openclaw" / "dist").mkdir(parents=True)
        _symlink_or_skip(
            self, dest_leaf / "openclaw" / "dist" / "index.js", outside_file
        )
        with self.assertRaisesRegex(ValueError, "must not be a symlink"):
            self.mod.stage(clean_src, dest_leaf)
        self.assertEqual(outside_file.read_text(encoding="utf-8"), "evil();\n")
        self.assertFalse((dest_leaf / "manifest.json").exists())

    def test_stage_rejects_dotdot_overlap_and_preflight_collisions(self) -> None:
        source = _seed_adapter(self.root / "overlap-case")
        tricky_dest = source.parent / "sibling" / ".." / source.name
        with self.assertRaisesRegex(ValueError, "must not overlap"):
            self.mod.stage(source, tricky_dest)

        dest = self.root / "dir-collision"
        (dest / "openclaw" / "dist" / "index.js").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "is a directory"):
            self.mod.stage(source, dest)
        self.assertFalse((dest / "manifest.json").exists())

        file_parent_dest = self.root / "file-parent-collision"
        file_parent_dest.mkdir()
        (file_parent_dest / "openclaw").write_text("blocker", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "not a directory"):
            self.mod.stage(source, file_parent_dest)
        self.assertFalse((file_parent_dest / "manifest.json").exists())

        file_dest = self.root / "dest-is-a-file"
        file_dest.write_text("blocker", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "not a directory"):
            self.mod.stage(source, file_dest)
        self.assertEqual(file_dest.read_text(encoding="utf-8"), "blocker")

    def test_atomic_copy_preserves_existing_file_and_cleans_temp_on_interrupt(
        self,
    ) -> None:
        source = _seed_adapter(self.root / "atomic-case")
        dest = self.root / "atomic-dest"
        self.mod.stage(source, dest)
        manifest = dest / "manifest.json"
        manifest.write_text("existing-good-manifest\n", encoding="utf-8")
        original = manifest.read_bytes()

        with (
            mock.patch.object(
                self.mod.os, "replace", side_effect=KeyboardInterrupt("interrupted")
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.mod.stage(source, dest)

        self.assertEqual(manifest.read_bytes(), original)
        self.assertEqual([p.name for p in dest.glob(".*.tmp")], [])

    def test_atomic_copy_closes_fd_and_removes_temp_on_fdopen_failure(self) -> None:
        source = _seed_adapter(self.root / "fdopen-case")
        dest = self.root / "fdopen-dest"
        closed_fds: list[int] = []
        real_close = self.mod.os.close

        def _record_close(fd: int) -> None:
            closed_fds.append(fd)
            real_close(fd)

        with (
            mock.patch.object(
                self.mod.os, "fdopen", side_effect=OSError("fdopen boom")
            ),
            mock.patch.object(self.mod.os, "close", side_effect=_record_close),
            self.assertRaisesRegex(OSError, "fdopen boom"),
        ):
            self.mod.stage(source, dest)

        self.assertEqual(len(closed_fds), 1)
        self.assertEqual([p.name for p in dest.glob(".*.tmp")], [])

    def test_cli_utf8_package_json_bad_args_and_corrupt_inputs(self) -> None:
        utf8_source = _seed_adapter(
            self.root / "utf8-case",
            extra_meta={"_comment": "keep in sync — 中文注释"},
        )
        env = {
            **os.environ,
            "PYTHONUTF8": "0",
            "LC_ALL": "C",
            "LANG": "C",
        }
        ok_utf8 = subprocess.run(
            [sys.executable, "-X", "utf8=0", str(SCRIPT), "--check", str(utf8_source)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(ok_utf8.returncode, 0, ok_utf8.stderr)

        bad_utf8 = _seed_adapter(self.root / "bad-utf8-case")
        (bad_utf8 / "openclaw" / "package.json").write_bytes(b"\xff\xfe{bad")
        proc_bad_utf8 = subprocess.run(
            [sys.executable, str(SCRIPT), "--check", str(bad_utf8)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc_bad_utf8.returncode, 0)
        self.assertIn("ERROR:", proc_bad_utf8.stderr)
        self.assertNotIn("Traceback", proc_bad_utf8.stderr)

        bad_json = _seed_adapter(self.root / "bad-json-case")
        (bad_json / "openclaw" / "package.json").write_text("[]", encoding="utf-8")
        proc_bad_json = subprocess.run(
            [sys.executable, str(SCRIPT), "--check", str(bad_json)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc_bad_json.returncode, 0)
        self.assertIn("ERROR:", proc_bad_json.stderr)
        self.assertNotIn("Traceback", proc_bad_json.stderr)

        for bad_argv in (
            [],
            ["--check"],
            ["--check", str(utf8_source), "extra"],
            [str(utf8_source)],
            [str(utf8_source), str(self.root / "out"), "extra"],
            ["", str(self.root / "out")],
            [str(utf8_source), "   "],
        ):
            with self.subTest(bad_argv=bad_argv):
                proc = subprocess.run(
                    [sys.executable, str(SCRIPT), *bad_argv],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("ERROR:", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)

        with self.assertRaisesRegex(ValueError, "NUL"):
            self.mod.main(["--check", "bad\x00source"])

        out_dir = self.root / "main-staged"
        self.mod.main([str(utf8_source), str(out_dir)])
        self.assertTrue((out_dir / "openclaw" / "dist" / "index.js").is_file())
        self.mod.main(["--check", str(utf8_source)])
        with self.assertRaisesRegex(ValueError, "usage:"):
            self.mod.main([])

    def test_windows_ntfs_junction_rejected_in_source_and_destination(self) -> None:
        if os.name != "nt":
            self.skipTest("NTFS junctions are Windows-specific")
        outside = self.root / "junc-outside"
        outside.mkdir()
        keep = outside / "index.js"
        keep.write_text("preserve-outside\n", encoding="utf-8")

        # 1. Source intermediate NTFS junction rejected by runtime_files()
        source = _seed_adapter(self.root / "junc-src", include_index=False)
        dist_dir = source / "openclaw" / "dist"
        (dist_dir / "nested" / "helper.js").unlink()
        (dist_dir / "nested").rmdir()
        (dist_dir / "build-meta.json").unlink()
        dist_dir.rmdir()
        _junction_or_skip(self, dist_dir, outside)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.mod.runtime_files(source)

        # 2. Destination ancestor, raw dotdot, and nested target NTFS junctions rejected by stage()
        clean_src = _seed_adapter(self.root / "junc-clean-src")
        dest_junc = self.root / "junc-dest-root"
        _junction_or_skip(self, dest_junc, outside)
        with self.assertRaisesRegex(ValueError, "must not be a symlink"):
            self.mod.stage(clean_src, dest_junc / "sub")
        with self.assertRaisesRegex(ValueError, "must not be a symlink"):
            self.mod.stage(clean_src, dest_junc / ".." / "real-dest")

        nested_dest = self.root / "junc-nested-dest"
        (nested_dest / "openclaw").mkdir(parents=True)
        _junction_or_skip(self, nested_dest / "openclaw" / "dist", outside)
        with self.assertRaisesRegex(ValueError, "must not be a symlink"):
            self.mod.stage(clean_src, nested_dest)

        self.assertEqual(keep.read_text(encoding="utf-8"), "preserve-outside\n")
        self.assertEqual(set(outside.iterdir()), {keep})
        self.assertFalse((nested_dest / "manifest.json").exists())


if __name__ == "__main__":
    unittest.main()
