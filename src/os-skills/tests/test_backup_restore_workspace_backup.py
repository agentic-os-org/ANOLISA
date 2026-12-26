# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the backup-restore workspace backup helper."""

import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "system-admin/backup-restore/scripts/workspace_backup.sh"
BASH = shutil.which("bash")


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _make_stubs(bin_dir: Path) -> None:
    _write_stub(bin_dir, "date", 'printf "%s\\n" "20261226_120000"\n')
    _write_stub(bin_dir, "df", 'printf "%s\\n" "${DF_AVAIL:-2048}"\n')
    _write_stub(bin_dir, "du", 'printf "%s\\n" "${DU_SIZE:-1024}"\n')
    _write_stub(
        bin_dir,
        "tar",
        'printf "tar %s\\n" "$*" >> "$LOG_FILE"\n'
        'case "$1" in\n'
        '  -czf)\n'
        '    if [ "${TAR_CREATE_RC:-0}" -eq 0 ] && [ "${TAR_CREATE_EMPTY:-0}" -eq 0 ]; then\n'
        '      printf "archive" > "$2"\n'
        '    fi\n'
        '    exit "${TAR_CREATE_RC:-0}"\n'
        '    ;;\n'
        '  -tzf) exit "${TAR_VERIFY_RC:-0}" ;;\n'
        'esac\n'
        'exit 0\n',
    )
    _write_stub(bin_dir, "find", 'printf "find %s\\n" "$*" >> "$LOG_FILE"\nexit "${FIND_RC:-0}"\n')


@unittest.skipUnless(BASH, "requires Bash")
class BackupRestoreWorkspaceBackupTests(unittest.TestCase):
    """Verify old backups are pruned only after the new archive passes verification."""

    def _run_script(self, tmpdir: str, args: tuple[str, ...] = (), **overrides: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        root = Path(tmpdir)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        _make_stubs(bin_dir)
        source = root / "project"
        source.mkdir()
        (source / "main.txt").write_text("hello", encoding="utf-8")
        log_file = root / "commands.log"
        env = {
            "HOME": tmpdir,
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "LOG_FILE": str(log_file),
            "SOURCE": str(source),
            "DEST": str(root / "backups"),
            "KEEP_DAYS": "14",
            "BACKUP_PREFIX": "workspace",
            "DF_AVAIL": "2048",
            "DU_SIZE": "1024",
            "TAR_CREATE_RC": "0",
            "TAR_CREATE_EMPTY": "0",
            "TAR_VERIFY_RC": "0",
            "FIND_RC": "0",
        }
        env.update(overrides)
        result = subprocess.run(
            [BASH, str(SCRIPT), *args],
            cwd=root,
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
            check=False,
        )
        lines = log_file.read_text(encoding="utf-8").splitlines() if log_file.exists() else []
        return result, lines

    def test_success_verifies_before_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("workspace_20261226_120000.tar.gz", result.stdout)
            self.assertIn("已清理 14 天前的旧备份", result.stdout)
            self.assertEqual([line.split()[0] for line in lines], ["tar", "tar", "find"])
            self.assertIn("-mtime +14", lines[2])
            self.assertIn("workspace_*.tar.gz", lines[2])
            self.assertTrue((Path(tmpdir) / "backups/workspace_20261226_120000.tar.gz").is_file())

    def test_verify_failure_exits_before_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, TAR_VERIFY_RC="2")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertNotIn("已清理", result.stdout)
            self.assertEqual([line.split()[0] for line in lines], ["tar", "tar"])
            self.assertIn("[FAIL] 归档校验失败", result.stderr)

    def test_create_failure_exits_before_verify_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, TAR_CREATE_RC="7")
            self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
            self.assertNotIn("已清理", result.stdout)
            self.assertEqual([line.split()[0] for line in lines], ["tar"])

    def test_empty_archive_is_rejected_before_verify_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, TAR_CREATE_EMPTY="1")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertNotIn("已清理", result.stdout)
            self.assertEqual([line.split()[0] for line in lines], ["tar"])
            self.assertIn("[FAIL] 备份文件不存在或为空", result.stderr)

    def test_prune_failure_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, FIND_RC="1")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertEqual([line.split()[0] for line in lines], ["tar", "tar", "find"])
            self.assertNotIn("已清理", result.stdout)

    def test_low_space_warning_does_not_skip_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, DF_AVAIL="1000", DU_SIZE="1024")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("[WARN] 目标空间可能不足", result.stderr)
            self.assertEqual([line.split()[0] for line in lines], ["tar", "tar", "find"])

    def test_help_and_invalid_arguments_do_not_run_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, ("--help",))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Usage:", result.stdout)
            self.assertEqual(lines, [])
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, ("unexpected",))
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("Error: unexpected argument", result.stderr)
            self.assertEqual(lines, [])


if __name__ == "__main__":
    unittest.main()
