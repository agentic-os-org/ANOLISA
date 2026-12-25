# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Regression tests for private, atomic malformed-config backups in validate_mcp.py."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "setup-mcp"
    / "scripts"
    / "validate_mcp.py"
)

MALFORMED_SECRET_CONFIG = (
    b'{"mcpServers": {"secret-srv": {"command": "npx", '
    b'"env": {"API_TOKEN": "sk-mcp-backup-secret"}}}, }'
)
VALID_MERGE_PAYLOAD = json.dumps(
    {"mcpServers": {"fresh": {"command": "uvx"}}}
)


def _load_module():
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location(
            "validate_mcp_private_backup", SCRIPT
        )
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = prev


def _can_create_symlinks(directory: Path) -> bool:
    probe_target = directory / "_symlink_probe_target"
    probe_link = directory / "_symlink_probe_link"
    probe_target.write_text("probe", encoding="utf-8")
    try:
        probe_link.symlink_to(probe_target)
        return True
    except OSError:
        return False
    finally:
        for path in (probe_link, probe_target):
            try:
                path.unlink()
            except OSError:
                pass


class TestValidateMcpPrivateAtomicBackup(unittest.TestCase):
    def test_malformed_backup_does_not_overwrite_symlink_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if not _can_create_symlinks(root):
                self.skipTest("symlinks unavailable in this environment")

            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)
            victim = root / "victim.txt"
            victim.write_text("do-not-overwrite", encoding="utf-8")
            backup = root / "mcp.json.bak"
            backup.symlink_to(victim)

            res = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), VALID_MERGE_PAYLOAD, "--merge", str(config)],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(
                victim.read_text(encoding="utf-8"),
                "do-not-overwrite",
                "backup must replace the .bak symlink atomically without overwriting its target",
            )
            self.assertFalse(backup.is_symlink())
            self.assertEqual(backup.read_bytes(), MALFORMED_SECRET_CONFIG)

    def test_failed_backup_replace_leaves_existing_backup_and_no_staging_files(
        self,
    ) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)
            backup = root / "mcp.json.bak"
            backup.write_bytes(b"prior-backup")

            with mock.patch.object(
                module.os, "replace", side_effect=OSError("disk full")
            ):
                stderr = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as raised:
                        module.merge(VALID_MERGE_PAYLOAD, str(config))

            self.assertEqual(raised.exception.code, 1)
            self.assertIn("ERROR: Cannot back up", stderr.getvalue())
            self.assertEqual(backup.read_bytes(), b"prior-backup")
            self.assertEqual(config.read_bytes(), MALFORMED_SECRET_CONFIG)
            self.assertEqual(
                sorted(p.name for p in root.iterdir()),
                ["mcp.json", "mcp.json.bak"],
            )

    def test_existing_regular_backup_is_preserved_and_aborts_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)
            backup = root / "mcp.json.bak"
            backup.write_bytes(b"earlier valuable backup")

            res = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), VALID_MERGE_PAYLOAD, "--merge", str(config)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )

            self.assertEqual(res.returncode, 1, res.stderr)
            self.assertIn("backup already exists", res.stderr)
            self.assertIn("refusing to overwrite", res.stderr)
            self.assertEqual(backup.read_bytes(), b"earlier valuable backup")
            self.assertEqual(config.read_bytes(), MALFORMED_SECRET_CONFIG)
            self.assertEqual(
                sorted(p.name for p in root.iterdir()),
                ["mcp.json", "mcp.json.bak"],
            )

    @unittest.skipUnless(os.name == "posix", "POSIX file modes are required")
    def test_malformed_backup_stages_0600_before_writing_secrets(self) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)
            config.chmod(0o644)
            backup = root / "mcp.json.bak"

            observed_modes: list[int] = []
            real_copyfileobj = module.shutil.copyfileobj

            def spy_copyfileobj(src, dst, *args, **kwargs):
                observed_modes.append(stat.S_IMODE(os.fstat(dst.fileno()).st_mode))
                return real_copyfileobj(src, dst, *args, **kwargs)

            old_umask = os.umask(0o022)
            try:
                with mock.patch.object(
                    module.shutil, "copyfileobj", side_effect=spy_copyfileobj
                ):
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        module.merge(VALID_MERGE_PAYLOAD, str(config))
            finally:
                os.umask(old_umask)

            self.assertEqual(observed_modes, [0o600])
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
            self.assertEqual(backup.read_bytes(), MALFORMED_SECRET_CONFIG)
            self.assertEqual(
                sorted(p.name for p in root.iterdir()),
                ["mcp.json", "mcp.json.bak"],
            )

    def test_absent_backup_replace_failure_leaves_no_staging_files(self) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)
            stderr = io.StringIO()
            with mock.patch.object(module.os, "replace", side_effect=OSError("disk full")), \
                    redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as raised:
                    module.merge(VALID_MERGE_PAYLOAD, str(config))
            self.assertEqual(raised.exception.code, 1)
            self.assertIn("ERROR: Cannot back up", stderr.getvalue())
            self.assertNotIn("Original kept at", stderr.getvalue())
            self.assertEqual(config.read_bytes(), MALFORMED_SECRET_CONFIG)
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["mcp.json"])

    def _fail_on_config_replace(self, module, config: Path):
        real_replace = module.os.replace

        def _replace(src, dst, *args, **kwargs):
            if Path(dst).resolve() == config.resolve():
                raise OSError("simulated replace failure")
            return real_replace(src, dst, *args, **kwargs)

        return mock.patch.object(module.os, "replace", side_effect=_replace)

    def test_failed_replace_restores_preexisting_backup_symlink(self) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if not _can_create_symlinks(root):
                self.skipTest("symlinks unavailable in this environment")
            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)
            victim = root / "victim.txt"
            victim.write_text("keep", encoding="utf-8")
            backup = root / "mcp.json.bak"
            backup.symlink_to(victim)

            stderr = io.StringIO()
            with self._fail_on_config_replace(module, config), \
                    redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as raised:
                    module.merge(VALID_MERGE_PAYLOAD, str(config))
            self.assertEqual(raised.exception.code, 1)
            self.assertIn("ERROR: Cannot write", stderr.getvalue())
            self.assertTrue(backup.is_symlink(), "the pre-existing .bak symlink must be restored")
            self.assertEqual(os.readlink(backup), str(victim))
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
            self.assertEqual(config.read_bytes(), MALFORMED_SECRET_CONFIG)
            self.assertEqual(
                sorted(p.name for p in root.iterdir()),
                ["mcp.json", "mcp.json.bak", "victim.txt"],
            )

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                module.merge(VALID_MERGE_PAYLOAD, str(config))
            self.assertFalse(backup.is_symlink())
            self.assertEqual(backup.read_bytes(), MALFORMED_SECRET_CONFIG)
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
            merged = json.loads(config.read_text(encoding="utf-8"))
            self.assertIn("fresh", merged["mcpServers"])

    def test_failed_replace_restores_dangling_backup_symlink(self) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if not _can_create_symlinks(root):
                self.skipTest("symlinks unavailable in this environment")
            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)
            missing = root / "missing-target"
            backup = root / "mcp.json.bak"
            backup.symlink_to(missing)

            with self._fail_on_config_replace(module, config), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    module.merge(VALID_MERGE_PAYLOAD, str(config))
            self.assertEqual(raised.exception.code, 1)
            self.assertTrue(backup.is_symlink())
            self.assertEqual(os.readlink(backup), str(missing))
            self.assertFalse(missing.exists())
            self.assertEqual(config.read_bytes(), MALFORMED_SECRET_CONFIG)

    def test_failed_replace_removes_newly_created_backup(self) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)

            with self._fail_on_config_replace(module, config), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    module.merge(VALID_MERGE_PAYLOAD, str(config))
            self.assertEqual(raised.exception.code, 1)
            self.assertEqual(config.read_bytes(), MALFORMED_SECRET_CONFIG)
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["mcp.json"])

    def test_failed_backup_replace_leaves_symlink_intact(self) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if not _can_create_symlinks(root):
                self.skipTest("symlinks unavailable in this environment")
            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)
            victim = root / "victim.txt"
            victim.write_text("keep", encoding="utf-8")
            backup = root / "mcp.json.bak"
            backup.symlink_to(victim)
            real_replace = module.os.replace

            def _replace(src, dst, *args, **kwargs):
                if Path(dst).resolve() == backup.resolve():
                    raise OSError("simulated backup failure")
                return real_replace(src, dst, *args, **kwargs)

            stderr = io.StringIO()
            with mock.patch.object(module.os, "replace", side_effect=_replace), \
                    redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as raised:
                    module.merge(VALID_MERGE_PAYLOAD, str(config))
            self.assertEqual(raised.exception.code, 1)
            self.assertIn("ERROR: Cannot back up", stderr.getvalue())
            self.assertTrue(backup.is_symlink())
            self.assertEqual(os.readlink(backup), str(victim))
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
            self.assertEqual(config.read_bytes(), MALFORMED_SECRET_CONFIG)

    def test_failed_replace_preserves_relative_symlink_target(self) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if not _can_create_symlinks(root):
                self.skipTest("symlinks unavailable in this environment")
            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)
            victim = root / "victim.txt"
            victim.write_text("keep", encoding="utf-8")
            backup = root / "mcp.json.bak"
            backup.symlink_to("victim.txt")

            with self._fail_on_config_replace(module, config), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    module.merge(VALID_MERGE_PAYLOAD, str(config))
            self.assertEqual(raised.exception.code, 1)
            self.assertTrue(backup.is_symlink())
            self.assertEqual(os.readlink(backup), "victim.txt")
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep")


if __name__ == "__main__":
    unittest.main()
