# SPDX-License-Identifier: Apache-2.0
"""Exercise OpenClaw config publication at the directory's filename limit."""

import errno
import io
import json
import os
import runpy
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
apply_config = runpy.run_path(str(SCRIPT))["apply_config"]
ORIGINAL = b'\xef\xbb\xbf{ "old": 1 }\r\n'
UPDATED = {"new": 2}


@unittest.skipUnless(hasattr(os, "pathconf"), "requires POSIX filename limits")
class StagingNameTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.limit = os.pathconf(self.root, "PC_NAME_MAX")
        if self.limit <= 0:
            self.skipTest("directory has no finite filename limit")

    def config(self, size: int, prefix: str = "") -> Path:
        padding = size - len(os.fsencode(prefix + ".json"))
        self.assertGreaterEqual(padding, 0)
        return self.root / (prefix + "x" * padding + ".json")

    def apply(self, path: Path, *, dry_run: bool = False) -> None:
        with redirect_stdout(io.StringIO()):
            apply_config(UPDATED, path, dry_run=dry_run)

    def assert_updated(self, config: Path, backup: Path) -> None:
        self.assertEqual(json.loads(config.read_bytes()), {"old": 1, "new": 2})
        self.assertEqual(backup.read_bytes(), ORIGINAL)
        for path in (config, backup):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_first_creation_uses_full_filename_limit_without_backup(self) -> None:
        config = self.config(self.limit)
        with patch.object(os, "pathconf") as query:
            self.apply(config)
        query.assert_not_called()
        self.assertEqual(json.loads(config.read_bytes()), UPDATED)
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        self.assertEqual(list(self.root.iterdir()), [config])

    def test_update_replaces_previous_backup_up_to_exact_limit(self) -> None:
        for prefix, spare in (("", 1), ("", 0), ("界", 0)):
            with self.subTest(prefix=prefix, spare=spare):
                config = self.config(self.limit - 4 - spare, prefix)
                backup = config.with_name(config.name + ".bak")
                config.write_bytes(ORIGINAL)
                backup.write_bytes(b"previous")
                self.apply(config)
                self.assert_updated(config, backup)
                self.assertEqual(set(self.root.iterdir()), {config, backup})
                config.unlink()
                backup.unlink()

    def test_long_symlink_stages_each_write_beside_its_destination(self) -> None:
        alias = self.config(self.limit - 4)
        backup = alias.with_name(alias.name + ".bak")
        target = self.root / "real" / self.config(self.limit).name
        target.parent.mkdir()
        target.write_bytes(ORIGINAL)
        alias.symlink_to(target)
        with patch.object(os, "replace", wraps=os.replace) as replace:
            self.apply(alias)
        self.assertTrue(alias.is_symlink())
        self.assert_updated(alias, backup)
        self.assertEqual(replace.call_count, 2)
        for call, path in zip(replace.call_args_list, (backup, target)):
            source, destination = map(Path, call.args)
            self.assertTrue(destination.samefile(path))
            self.assertTrue(source.parent.samefile(path.parent))
            self.assertLess(len(os.fsencode(source.name)), self.limit)
        self.assertEqual(list(target.parent.iterdir()), [target])
        self.assertEqual(set(self.root.iterdir()), {alias, backup, target.parent})

    def test_staging_resolves_directory_link_before_parent_traversal(self) -> None:
        child = self.root / "real" / "child"
        child.mkdir(parents=True)
        (self.root / "link").symlink_to(child, target_is_directory=True)
        with patch.object(os, "replace", wraps=os.replace) as replace:
            self.apply(self.root / "link" / ".." / self.config(self.limit).name)
        self.assertTrue(Path(replace.call_args.args[0]).parent.samefile(child.parent))

    def test_only_rerun_needs_room_for_the_entire_backup_suffix(self) -> None:
        config = self.config(self.limit - 3)
        config.write_bytes(ORIGINAL)
        with patch.object(tempfile, "mkstemp", wraps=tempfile.mkstemp) as stage:
            self.apply(config, dry_run=True)
            with self.assertRaises(SystemExit) as error:
                self.apply(config)
        stage.assert_not_called()
        self.assertIn(".bak", str(error.exception))
        self.assertIn(str(self.limit), str(error.exception))
        self.assertIn("--config", str(error.exception))
        self.assertEqual(config.read_bytes(), ORIGINAL)
        self.assertEqual(list(self.root.iterdir()), [config])

    def test_multibyte_backup_overflows_byte_limit_by_one(self) -> None:
        config = self.config(self.limit - 3, "界")
        config.write_bytes(ORIGINAL)
        self.assertLess(len(config.name + ".bak"), self.limit)
        with patch.object(sys, "platform", "linux"):
            with self.assertRaisesRegex(SystemExit, r"\.bak"):
                self.apply(config)
        self.assertEqual(config.read_bytes(), ORIGINAL)
        self.assertEqual(list(self.root.iterdir()), [config])

    def test_darwin_can_accept_more_encoded_bytes_than_reported(self) -> None:
        config = self.config(24, "界")
        backup = config.with_name(config.name + ".bak")
        config.write_bytes(ORIGINAL)
        with patch.object(sys, "platform", "darwin"), patch.object(
            os, "pathconf", return_value=27
        ):
            self.apply(config)
        self.assert_updated(config, backup)

    def test_unavailable_or_indeterminate_limit_allows_valid_update(self) -> None:
        config = self.config(self.limit - 4)
        backup = config.with_name(config.name + ".bak")
        for result in (AttributeError(), ValueError(), OSError(), -1):
            with self.subTest(result=result):
                config.write_bytes(ORIGINAL)
                with patch.object(os, "pathconf", side_effect=[result]):
                    self.apply(config)
                self.assert_updated(config, backup)

    def test_unknown_limit_preserves_system_error_and_cleans_both_stages(self) -> None:
        config = self.config(self.limit)
        config.write_bytes(ORIGINAL)
        with patch.object(os, "pathconf", return_value=-1):
            with self.assertRaises(OSError) as error:
                self.apply(config)
        self.assertEqual(error.exception.errno, errno.ENAMETOOLONG)
        self.assertEqual(Path(error.exception.filename2).name, config.name + ".bak")
        self.assertEqual(config.read_bytes(), ORIGINAL)
        self.assertEqual(list(self.root.iterdir()), [config])

    def test_failed_backup_replace_preserves_files_and_releases_lock(self) -> None:
        config = self.config(self.limit - 4)
        backup = config.with_name(config.name + ".bak")
        config.write_bytes(ORIGINAL)
        backup.write_bytes(b"previous")
        with patch.object(os, "replace", side_effect=PermissionError) as replace:
            with self.assertRaises(PermissionError):
                self.apply(config)
        self.assertEqual(replace.call_args.args[1], backup)
        self.assertEqual(config.read_bytes(), ORIGINAL)
        self.assertEqual(backup.read_bytes(), b"previous")
        self.assertEqual(set(self.root.iterdir()), {config, backup})
        self.apply(config)
        self.assert_updated(config, backup)


if __name__ == "__main__":
    unittest.main()
