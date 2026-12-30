#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Run the user-data commands documented by backup-restore in a temporary home."""

from __future__ import annotations

import errno
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

DOC = (
    Path(__file__).resolve().parents[1]
    / "system-admin/backup-restore/references/user.md"
)


def _block(heading: str) -> str:
    """Return the first bash block below the ``### heading`` line."""
    section = DOC.read_text(encoding="utf-8").split(f"\n### {heading}\n", 1)[1]
    return re.search(r"```bash\n(.*?)```", section, re.S).group(1)


def _is_gnu_tar() -> bool:
    if not shutil.which("tar"):
        return False
    result = subprocess.run(["tar", "--version"], capture_output=True, text=True)
    return "GNU tar" in result.stdout


@unittest.skipUnless(shutil.which("bash"), "bash not available")
class BackupRestoreUserDocsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home/alice"
        self.home.mkdir(parents=True)
        self.backups = self.root / "backups"
        self.stubs = self.root / "stubs"
        self.stubs.mkdir()

    def _run(self, script: str, home: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "-c", script.replace("/backups/", f"{self.backups}/")],
            env={
                "HOME": str(home or self.home),
                "PATH": f"{self.stubs}:{os.environ['PATH']}",
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def _write(self, path: Path, text: str, mode: int = 0o600) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)

    def _stub(self, name: str, body: str) -> None:
        self._write(self.stubs / name, f"#!/bin/bash\n{body}\n", 0o755)

    def _saved(self, pattern: str) -> Path:
        (path,) = self.backups.glob(pattern)
        return path

    def _package_commands(self) -> tuple[str, str]:
        section = DOC.read_text(encoding="utf-8").split("\n## 软件包列表备份\n", 1)[1]
        export, restore = re.findall(
            r"```bash\n(.*?)```", section.split("\n## ", 1)[0], re.DOTALL
        )
        self._stub("date", "echo 20240315")
        self._stub("yum", "echo 'Packages installed by user'; echo demo-editor-1.0-3.alnx4.noarch")
        self._stub("sudo", 'printf "%s\\n" "$@" > "$HOME/install"')
        return export, restore

    def test_package_restore_keeps_first_spec_and_arch_without_pinning_versions(self) -> None:
        export, restore = self._package_commands()
        (self.backups / "user").mkdir(parents=True)
        self._stub(
            "dnf",
            """
            if [[ "$*" == 'list installed' ]]; then echo 'demo-editor.noarch 1.0-3.alnx4'; exit 0; fi
            [[ "$*" == *repoquery* && "$*" == *--userinstalled* ]] || exit 2
            [[ "$*" == *'%{name}.%{arch}'* ]] || exit 3
            printf '%s\\n' demo-editor.noarch libdemo.x86_64 libdemo.i686 libdemo.x86_64
            """,
        )
        result = self._run(export)
        self.assertEqual(result.returncode, 0, result.stderr)
        inventory = self.backups / "user/packages_20240315.txt"
        self.assertIn("1.0-3.alnx4", inventory.read_text())
        result = self._run(restore)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.home / "install").read_text().splitlines(),
            [
                "dnf", "--setopt=assumeyes=False", "install", "--",
                "demo-editor.noarch", "libdemo.i686", "libdemo.x86_64",
            ],
        )

    def test_failed_package_query_preserves_the_previous_list(self) -> None:
        export, _ = self._package_commands()
        manifest = self.backups / "user/package_specs_20240315.txt"
        inventory = self.backups / "user/packages_20240315.txt"
        self._write(manifest, "demo-editor.noarch\n")
        self._write(inventory, "old version\n")
        for query in ("list", "repoquery"):
            with self.subTest(query=query):
                self._stub("dnf", f'echo partial.noarch; [[ "$*" != *{query}* ]]')
                self.assertNotEqual(self._run(export).returncode, 0)
                self.assertEqual(manifest.read_text(), "demo-editor.noarch\n")
                self.assertEqual(inventory.read_text(), "old version\n")
                self.assertEqual(set(manifest.parent.iterdir()), {manifest, inventory})

    def test_empty_package_list_skips_installation(self) -> None:
        export, restore = self._package_commands()
        self._stub("dnf", "exit 0")
        self.assertEqual(self._run(export).returncode, 0)
        self.assertEqual(self._run(restore).returncode, 0)
        self.assertFalse((self.home / "install").exists())

    def _restore_dotfiles(self, archive: Path, home: Path) -> subprocess.CompletedProcess:
        script, count = re.subn(
            r"/backups/dotfiles/\S+\.tar\.gz", f"/backups/dotfiles/{archive.name}", _block("从 dotfiles 备份恢复")
        )
        self.assertEqual(count, 1)
        return self._run(script, home)

    @unittest.skipUnless(_is_gnu_tar(), "the documented command needs GNU tar")
    def test_dotfiles_return_to_the_home_directory(self) -> None:
        self._write(self.home / ".bashrc", "echo restored\n")
        self._write(self.home / ".ssh/config", "Host a\n")
        backup = self._run(_block("方法二：仅备份 dotfiles（轻量）"))
        self.assertEqual(backup.returncode, 0, backup.stderr)
        archive = self._saved("dotfiles/dotfiles_*.tar.gz")

        # The same user after a change, and another user on a new machine.
        self._write(self.home / ".bashrc", "echo changed\n")
        for home in (self.home, self.root / "home/bob"):
            with self.subTest(home=home.name):
                self._write(home / "keep", "mine\n")
                result = self._restore_dotfiles(archive, home)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.endswith("\nrestored\n"), result.stdout)
                self.assertEqual((home / ".ssh/config").read_text(), "Host a\n")
                self.assertEqual((home / "keep").read_text(), "mine\n")
                self.assertFalse((home / "home").exists())


    @unittest.skipUnless(
        _is_gnu_tar() and hasattr(os, "setxattr"), "requires GNU tar and xattrs"
    )
    def test_home_and_dotfiles_backups_keep_user_attributes(self) -> None:
        self._write(self.home / ".bashrc", "echo restored\n")
        self._write(self.home / "report", "ready\n")
        try:
            os.setxattr(self.home / ".bashrc", "user.shell", b"v1\x00\xff")
            os.setxattr(self.home / "report", "user.report", b"v2\x00\xff")
        except OSError as exc:
            if exc.errno == errno.ENOTSUP:
                self.skipTest("filesystem lacks user xattrs")
            raise

        backup = self._run(_block("方法二：仅备份 dotfiles（轻量）"))
        self.assertEqual(backup.returncode, 0, backup.stderr)
        archive = self._saved("dotfiles/dotfiles_*.tar.gz")
        other = self.root / "home/bob"
        self._write(other / "keep", "mine\n")
        result = self._restore_dotfiles(archive, other)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.getxattr(other / ".bashrc", "user.shell"), b"v1\x00\xff")

        backup = self._run(_block("方法一：完整家目录归档"))
        self.assertEqual(backup.returncode, 0, backup.stderr)
        archive = self._saved("user/home_*.tar.gz")
        stage = self.root / "stage"
        stage.mkdir()
        extract = subprocess.run(
            ["tar", "-xzf", str(archive), "--acls", "--xattrs",
             "--xattrs-include=user.*", "-C", str(stage)],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(extract.returncode, 0, extract.stderr)
        restored = stage / self.home.relative_to("/")
        self.assertEqual(os.getxattr(restored / "report", "user.report"), b"v2\x00\xff")

    @unittest.skipUnless(_is_gnu_tar(), "the documented command needs GNU tar")
    def test_dotfiles_disappearing_during_backup_keep_the_previous_archive(self) -> None:
        # A real tar error even when the test runs as root.
        self._write(self.home / ".bashrc", "keep\n")
        self._write(self.home / ".gitconfig", "settings\n")
        self._stub("date", "echo 20260101_120000")
        script = _block("方法二：仅备份 dotfiles（轻量）")
        first = self._run(script)
        self.assertEqual(first.returncode, 0, first.stderr)
        archive = self._saved("dotfiles/dotfiles_*.tar.gz")
        original = archive.read_bytes()
        self._stub(
            "tar",
            'mv "$HOME/.gitconfig" "$HOME/moved"\n'
            f'exec {shlex.quote(shutil.which("tar"))} "$@"',
        )
        result = self._run(script)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".gitconfig", result.stderr)
        self.assertNotIn("备份完成", result.stdout)
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(list(archive.parent.iterdir()), [archive])

    def test_empty_dotfiles_selection_does_not_publish_an_archive(self) -> None:
        result = self._run(_block("方法二：仅备份 dotfiles（轻量）"))
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stderr)
        self.assertEqual(list(self.backups.rglob("*.tar.gz")), [])

    @unittest.skipUnless(_is_gnu_tar(), "the documented command needs GNU tar")
    def test_dotfile_backup_keeps_a_dangling_link_as_the_only_entry(self) -> None:
        (self.home / ".profile").symlink_to("profiles/work")
        result = self._run(_block("方法二：仅备份 dotfiles（轻量）"))
        self.assertEqual(result.returncode, 0, result.stderr)
        with tarfile.open(self._saved("dotfiles/dotfiles_*.tar.gz")) as archive:
            self.assertEqual(archive.getnames(), [".profile"])
            link = archive.getmember(".profile")
            self.assertTrue(link.issym())
            self.assertEqual(link.linkname, "profiles/work")

    def test_ssh_backup_requires_source_directory(self) -> None:
        result = self._run(_block("方法三：SSH 密钥备份"))
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("SSH 密钥已备份", result.stdout)
        self.assertEqual(list(self.backups.glob("ssh/*")), [])

    def test_ssh_backup_cleans_up_failed_copy_and_chmod(self) -> None:
        self._write(self.home / ".ssh/config", "Host local\n")
        for name, body in (
            ("cp", 'mkdir -p "${!#}"\necho partial > "${!#}/config"\nexit 1'),
            ("chmod", "exit 1"),
        ):
            with self.subTest(command=name):
                self._stub(name, body)
                result = self._run(_block("方法三：SSH 密钥备份"))
                (self.stubs / name).unlink()
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("SSH 密钥已备份", result.stdout)
                self.assertEqual(list(self.backups.glob("ssh/*")), [])

    def test_ssh_backup_keeps_previous_copy_on_timestamp_collision(self) -> None:
        self._stub("date", "echo 20240315_143022")
        config = self.home / ".ssh/config"
        self._write(config, "Host first\n")
        config.parent.chmod(0o755)
        script = _block("方法三：SSH 密钥备份")
        first = self._run(script)
        self.assertEqual(first.returncode, 0, first.stderr)
        saved = self.backups / "ssh/ssh_20240315_143022"
        self.assertIn(str(saved), first.stdout)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o700)
        self._write(config, "Host second\n")
        second = self._run(script)
        self.assertNotEqual(second.returncode, 0)
        self.assertNotIn("SSH 密钥已备份", second.stdout)
        self.assertEqual((saved / "config").read_text(), "Host first\n")
        self.assertFalse((saved / ".ssh").exists())
        self.assertEqual(list(saved.parent.iterdir()), [saved])

    def _ssh_restore(self) -> subprocess.CompletedProcess:
        saved = self._saved("ssh/ssh_*")
        script, count = re.subn(
            r"/backups/ssh/[^\s\"]+", f"/backups/ssh/{saved.name}", _block("SSH 密钥恢复")
        )
        self.assertEqual(count, 1)
        self._stub("ssh-add", "exit 0")
        return self._run(script)

    def test_ssh_restore_replaces_keys_in_an_existing_directory(self) -> None:
        ssh = self.home / ".ssh"
        self._write(ssh / "id_ed25519", "saved\n", 0o400)
        self._write(ssh / "id_ed25519.pub", "saved pub\n", 0o644)
        self._write(ssh / "config.d/work", "Host w\n")
        backup = self._run(_block("方法三：SSH 密钥备份"))
        self.assertEqual(backup.returncode, 0, backup.stderr)

        # A read-only key must be replaced as well.
        (ssh / "id_ed25519").unlink()
        self._write(ssh / "id_ed25519", "other\n", 0o400)
        (ssh / "config.d/work").unlink()
        self._write(ssh / "known_hosts", "host\n")

        result = self._ssh_restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((ssh / "id_ed25519").read_text(), "saved\n")
        self.assertEqual((ssh / "id_ed25519").stat().st_mode & 0o777, 0o600)
        self.assertEqual((ssh / "id_ed25519.pub").stat().st_mode & 0o777, 0o644)
        self.assertEqual((ssh / "config.d/work").read_text(), "Host w\n")
        self.assertEqual((ssh / "known_hosts").read_text(), "host\n")
        self.assertEqual(list(ssh.glob("ssh_*")), [])
        # The keys that were replaced are still available.
        (previous,) = self.home.glob(".ssh.bak_*")
        self.assertEqual((previous / "id_ed25519").read_text(), "other\n")

    def test_ssh_restore_creates_a_missing_directory(self) -> None:
        self._write(self.home / ".ssh/id_rsa", "saved\n")
        self.assertEqual(self._run(_block("方法三：SSH 密钥备份")).returncode, 0)
        shutil.rmtree(self.home / ".ssh")

        self.assertEqual(self._ssh_restore().returncode, 0)
        self.assertEqual((self.home / ".ssh/id_rsa").read_text(), "saved\n")
        self.assertEqual((self.home / ".ssh").stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(self.home.glob(".ssh.bak_*")), [])

    def _sync_home(
        self, owner: str, answer: str, preview_status: int = 0
    ) -> tuple[subprocess.CompletedProcess, Path]:
        self._stub("hostname", "echo lab-1")
        self._stub("id", f'[[ "$1" == -un ]] || exit 1; echo "{owner}"')
        self._stub(
            "rsync",
            'case "$1" in\n'
            '    --dry-run|-avzn) mode=preview; shift ;;\n'
            '    *) mode=write ;;\n'
            'esac\n'
            'printf "%s\\n" "$@" > "$HOME/$mode"\n'
            f'if [[ "$mode" == preview ]]; then exit {preview_status}; fi',
        )
        home = self.root / "source homes" / owner
        home.mkdir(parents=True)
        block = _block("方法五：rsync 同步到远程服务器")
        result = self._run(
            f'export BACKUP_REMOTE=backup@fixture.invalid USER=stale\n{{\n{block}\n}} <<< "{answer}"',
            home=home,
        )
        return result, home

    def test_remote_home_sync_uses_the_reviewed_account_directory(self) -> None:
        for owner in ("alice", "bob"):
            with self.subTest(owner=owner):
                result, home = self._sync_home(owner, "yes")
                self.assertEqual(result.returncode, 0, result.stderr)
                preview = (home / "preview").read_text().splitlines()
                self.assertIn("--exclude=.cache", preview)
                self.assertIn("--exclude=.local/share/Trash", preview)
                self.assertEqual(preview[-2], f"{home}/")
                expected = f"backup@fixture.invalid:/backup/home-by-user/lab-1/{owner}/home/"
                self.assertEqual(preview[-1], expected)
                self.assertEqual(preview, (home / "write").read_text().splitlines())

    def test_remote_home_sync_stops_after_failed_or_declined_preview(self) -> None:
        for owner, answer, status in (("alice", "no", 0), ("bob", "yes", 23)):
            with self.subTest(owner=owner):
                result, home = self._sync_home(owner, answer, status)
                self.assertTrue((home / "preview").is_file())
                self.assertFalse((home / "write").exists())
                self.assertEqual(result.returncode, status or 1)

    def _export_gpg(self, secret: str, encrypt: str) -> subprocess.CompletedProcess:
        self._stub(
            "gpg",
            'case "$1" in\n'
            "  --export) echo public ;;\n"
            f"  --export-secret-keys) {secret} ;;\n"
            f'  --symmetric) file="${{!#}}"; ls -l "$file" | cut -c1-10; {encrypt} ;;\n'
            "esac",
        )
        return self._run("umask 022\n" + _block("方法四：GPG 密钥导出"))

    def _gpg_files(self) -> list[str]:
        names = (p.name for p in (self.backups / "gpg").glob("gpg_private_*"))
        return sorted(re.sub(r"_\d{8}", "", name) for name in names)

    def test_gpg_plaintext_is_removed_only_after_encryption(self) -> None:
        result = self._export_gpg("echo secret", 'cp "$file" "$file.gpg"')
        self.assertIn("-rw-------", result.stdout)
        self.assertIn("私钥已加密保存", result.stdout)
        self.assertEqual(self._gpg_files(), ["gpg_private.asc.gpg"])

    def test_gpg_encryption_failure_keeps_the_private_export(self) -> None:
        result = self._export_gpg("echo secret", "exit 2")
        self.assertNotIn("私钥已加密保存", result.stdout)
        self.assertIn("[FAIL]", result.stderr)
        self.assertEqual(self._gpg_files(), ["gpg_private.asc"])
        saved = self._saved("gpg/gpg_private_*")
        self.assertEqual(saved.read_text(), "secret\n")
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)

    def test_gpg_empty_export_is_not_reported_as_saved(self) -> None:
        result = self._export_gpg("true", 'cp "$file" "$file.gpg"')
        self.assertNotIn("私钥已加密保存", result.stdout)
        self.assertIn("[FAIL]", result.stderr)
        self.assertEqual(self._gpg_files(), [])


if __name__ == "__main__":
    unittest.main()
