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
VALID_MERGE_PAYLOAD = json.dumps({"mcpServers": {"fresh": {"command": "uvx"}}})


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
    def test_new_backup_preserves_malformed_config_and_merge_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)
            res = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPT),
                    VALID_MERGE_PAYLOAD,
                    "--merge",
                    str(config),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(
                (root / "mcp.json.bak").read_bytes(), MALFORMED_SECRET_CONFIG
            )
            self.assertIn(
                "fresh", json.loads(config.read_text(encoding="utf-8"))["mcpServers"]
            )
            self.assertEqual(
                sorted(p.name for p in root.iterdir()), ["mcp.json", "mcp.json.bak"]
            )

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
                [
                    sys.executable,
                    "-B",
                    str(SCRIPT),
                    VALID_MERGE_PAYLOAD,
                    "--merge",
                    str(config),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertNotEqual(res.returncode, 0, res.stderr)
            self.assertIn("already exists", res.stderr)
            self.assertEqual(config.read_bytes(), MALFORMED_SECRET_CONFIG)
            self.assertEqual(
                victim.read_text(encoding="utf-8"),
                "do-not-overwrite",
                "backup must preserve the symlink target",
            )
            self.assertTrue(backup.is_symlink())

    def test_failed_backup_publish_leaves_config_and_no_staging_files(
        self,
    ) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)
            backup = root / "mcp.json.bak"

            with mock.patch.object(module.os, "link", side_effect=OSError("disk full")):
                stderr = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as raised:
                        module.merge(VALID_MERGE_PAYLOAD, str(config))

            self.assertEqual(raised.exception.code, 1)
            self.assertIn("ERROR: Cannot back up", stderr.getvalue())
            self.assertFalse(backup.exists())
            self.assertEqual(config.read_bytes(), MALFORMED_SECRET_CONFIG)
            self.assertEqual([p.name for p in root.iterdir()], ["mcp.json"])

    def test_existing_backup_preserves_both_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)
            backup = root / "mcp.json.bak"
            backup.write_bytes(b"earlier backup")
            res = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPT),
                    VALID_MERGE_PAYLOAD,
                    "--merge",
                    str(config),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("already exists", res.stderr)
            self.assertEqual(config.read_bytes(), MALFORMED_SECRET_CONFIG)
            self.assertEqual(backup.read_bytes(), b"earlier backup")
            self.assertEqual(
                sorted(p.name for p in root.iterdir()), ["mcp.json", "mcp.json.bak"]
            )

    def test_backup_created_during_publish_is_not_overwritten(self) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "mcp.json"
            config.write_bytes(MALFORMED_SECRET_CONFIG)
            backup = root / "mcp.json.bak"
            real_link = os.link

            def concurrent_link(src, dst):
                backup.write_bytes(b"concurrent backup")
                return real_link(src, dst)

            with mock.patch.object(module.os, "link", side_effect=concurrent_link):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        module.merge(VALID_MERGE_PAYLOAD, str(config))
            self.assertEqual(raised.exception.code, 1)
            self.assertEqual(backup.read_bytes(), b"concurrent backup")
            self.assertEqual(config.read_bytes(), MALFORMED_SECRET_CONFIG)
            self.assertEqual(
                sorted(p.name for p in root.iterdir()), ["mcp.json", "mcp.json.bak"]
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


if __name__ == "__main__":
    unittest.main()
