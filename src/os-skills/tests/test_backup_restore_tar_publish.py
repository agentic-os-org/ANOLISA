#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Verify documented backup jobs publish only complete, private archives."""

from __future__ import annotations

import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

REFERENCES = Path(__file__).resolve().parents[1] / "system-admin/backup-restore/references"
BASH = shutil.which("bash")
REAL_TAR = shutil.which("tar")

CASES = (
    ("user.md", "### 方法一：完整家目录归档", "user/home_*.tar.gz", "tar", "home_alice_20261227_120000.tar.gz"),
    ("user.md", "### 方法二：仅备份 dotfiles（轻量）", "dotfiles/dotfiles_*.tar.gz", "tar", "dotfiles_20261227_120000.tar.gz"),
    ("user.md", "## 自动化用户备份脚本", "user/home_*.tar.gz", "tar", "home_alice_20261227_120000.tar.gz"),
    ("workspace.md", "### 方法一：压缩归档（tar + gzip）", "workspace_*.tar.gz", "tar", "workspace_20261227_120000.tar.gz"),
    ("workspace.md", "### SQLite", "db/sqlite_*.db", "sqlite3", "sqlite_20261227_120000.db"),
    ("workspace.md", "## 自动化备份脚本", "workspace/workspace_*.tar.gz", "tar", "workspace_20261227_120000.tar.gz"),
    ("os.md", "## 方法二：tar 全量系统打包", "system/system_*.tar.gz", "tar", "system_20261227_120000.tar.gz"),
    ("os.md", "## /etc 配置目录单独备份", "etc/etc_*.tar.gz", "tar", "etc_20261227_120000.tar.gz"),
)
SYSTEM_TAR = "## 方法二：tar 全量系统打包"
STUBS = {
    "date": "echo 20261227_120000",
    "df": "echo 1000",
    "du": "echo 1",
    "find": "echo rotation-called",
    "sudo": 'exec "$@"',
    "tar": r"""case "$1" in
    -czf|-czpf)
        if [ "${TAR_RC:-0}" = changed ]; then "$REAL_TAR" "$@" || exit; exit 1; fi
        if [ "${TAR_RC:-0}" != 0 ]; then printf partial > "$2"; exit "$TAR_RC"; fi
        exec "$REAL_TAR" "$@" ;;
    -tzf)
        if [ "${VERIFY_RC:-0}" != 0 ]; then exit "$VERIFY_RC"; fi
        exec "$REAL_TAR" "$@" ;;
    *) exec "$REAL_TAR" "$@" ;;
esac""",
    "sqlite3": r"""[[ " $* " == *" -readonly "* ]] || exit 2
cmd=${!#}
case "$cmd" in
    ".backup "*)
        p=${cmd#.backup }
        if [ "${SQLITE_RC:-0}" != 0 ]; then printf partial > "$p"; exit "$SQLITE_RC"; fi
        printf sqlite-db > "$p" ;;
    "PRAGMA quick_check;")
        if [ "${VERIFY_RC:-0}" != 0 ]; then echo damaged; else echo ok; fi ;;
    *) exit 2 ;;
esac""",
}



def _block(doc: str, heading: str) -> str:
    text = (REFERENCES / doc).read_text(encoding="utf-8")
    section = text.split(f"\n{heading}\n", 1)[1]
    return re.search(r"```bash\n(.*?)```", section, re.S).group(1)


@unittest.skipUnless(BASH and REAL_TAR, "requires Bash and tar")
class BackupArchivePublishTests(unittest.TestCase):
    def _run(
        self, doc, heading, pattern, *, seed=None, tar_rc=0, verify_rc=0,
        sqlite_rc=0, source=None, home=None, tar_options=None,
    ):
        tmp = tempfile.TemporaryDirectory(prefix="backup-publish-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        stubs = root / "stubs"
        stubs.mkdir()
        for name, body in STUBS.items():
            path = stubs / name
            path.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8")
            path.chmod(0o755)
        if home is None:
            home = root / "home/alice"
        for path, text in (
            ("home/alice/.bashrc", "export A=1\n"),
            ("home/alice/.ssh/config", "Host a\n"),
            ("project/main.py", "print(1)\n"),
            ("app.db", "db"),
            ("etc/hosts", "127.0.0.1 localhost\n"),
            ("source/etc/kept", "keep"),
        ):
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        old = None
        if seed:
            directory = root / "backups" / Path(pattern).parent
            directory.mkdir(parents=True, exist_ok=True)
            old = directory / seed
            old.write_bytes(b"previous")
        script = _block(doc, heading)
        script = script.replace("/backups/", f"{root}/backups/")
        script = script.replace("/path/to/backups", f"{root}/backups")
        script = script.replace("/path/to/project", str(source or root / "project"))
        script = script.replace("/path/to/database.db", str(root / "app.db"))
        if heading == SYSTEM_TAR:
            script = re.sub(r"(--exclude='?)/", rf"\g<1>{root}/", script)
            script, count = re.subn(r"(?m)^    /( \|\||$)", rf"    {root}/source\1", script)
            self.assertEqual(count, 1)
        if heading == "## /etc 配置目录单独备份":
            script = script.replace('"$TMP_BACKUP" /etc', f'"$TMP_BACKUP" {root}/etc')
        env = {
            "HOME": str(home), "USER": "alice", "PATH": f"{stubs}:/usr/bin:/bin", "REAL_TAR": REAL_TAR,
            "TAR_RC": str(tar_rc), "VERIFY_RC": str(verify_rc), "SQLITE_RC": str(sqlite_rc),
        }
        if tar_options is not None:
            env["TAR_OPTIONS"] = tar_options
        result = subprocess.run(
            [BASH, "-c", script], cwd=root, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=30,
        )
        archives = sorted((root / "backups").glob(pattern))
        directory = root / "backups" / Path(pattern).parent
        prefix = "." + Path(pattern).name.split("*", 1)[0]
        staged = sorted(p for p in directory.iterdir() if p.name.startswith(prefix)) if directory.is_dir() else []
        return result, old, archives, staged

    def test_failed_backup_publishes_nothing_and_keeps_existing_archive(self) -> None:
        for doc, heading, pattern, tool, final in CASES:
            with self.subTest(doc=doc, heading=heading):
                rc = {"tar_rc": 2} if tool == "tar" else {"sqlite_rc": 1}
                result, old, archives, staged = self._run(doc, heading, pattern, seed=final, **rc)
                self.assertEqual(result.returncode, 2 if tool == "tar" else 1, result.stdout + result.stderr)
                self.assertEqual(old.read_bytes(), b"previous")
                self.assertEqual(archives, [old])
                self.assertEqual(staged, [])

    def test_system_backup_is_kept_when_files_change_during_the_run(self) -> None:
        (case,) = [case for case in CASES if case[1] == SYSTEM_TAR]
        doc, heading, pattern, _, final = case
        result, old, archives, staged = self._run(doc, heading, pattern, seed=final, tar_rc="changed")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[WARN]", result.stderr)
        self.assertEqual(archives, [old])
        self.assertEqual(staged, [])
        with tarfile.open(old) as package:
            self.assertTrue(any(name.endswith("etc/kept") for name in package.getnames()))

        # An unreadable archive, as left by a failed sudo, still exits 1.
        for options in ({"tar_rc": 1}, {"tar_rc": "changed", "verify_rc": 2}):
            with self.subTest(options=options):
                result, old, archives, staged = self._run(doc, heading, pattern, seed=final, **options)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("校验", result.stderr)
                self.assertEqual(old.read_bytes(), b"previous")
                self.assertEqual(archives, [old])
                self.assertEqual(staged, [])

    def test_inherited_tar_options_preserve_previous_archive(self) -> None:
        for doc, heading, pattern, tool, final in CASES:
            if tool != "tar":
                continue
            with self.subTest(doc=doc, heading=heading):
                result, old, archives, staged = self._run(
                    doc, heading, pattern, seed=final, tar_options="--no-recursion"
                )
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("TAR_OPTIONS", result.stderr)
                self.assertNotIn("rotation-called", result.stdout)
                self.assertEqual(old.read_bytes(), b"previous")
                self.assertEqual(archives, [old])
                self.assertEqual(staged, [])

    def test_home_backup_rejects_a_link_or_file_before_publish_and_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "moved").mkdir()
            document = root / "moved/document"
            document.write_text("keep", encoding="utf-8")
            link = root / "alice"
            link.symlink_to("moved", target_is_directory=True)
            for doc, heading, pattern, _, final in CASES:
                if not pattern.startswith("user/home_"):
                    continue
                for home in (link, f"{link}///", document):
                    with self.subTest(heading=heading, home=home):
                        result, old, archives, staged = self._run(
                            doc, heading, pattern, seed=final, home=home
                        )
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("HOME", result.stderr)
                        self.assertNotIn("rotation-called", result.stdout)
                        self.assertEqual(old.read_bytes(), b"previous")
                        self.assertEqual(archives, [old])
                        self.assertEqual(staged, [])

    def test_home_backup_matches_only_literal_exclusions_below_the_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for name in ("real home", "dev[1]", "dev*", r"dev\1"):
                home = Path(directory).resolve() / name
                home.mkdir()
                (home / "document").write_text("keep", encoding="utf-8")
                (home / "pointer").symlink_to("document")
                for excluded in (".cache", ".local/share/Trash", "Downloads"):
                    (home / excluded).mkdir(parents=True)
                    (home / excluded / "omit").touch()
                prefix = str(home).lstrip("/")
                for nested in ("project", f"saved/{prefix}"):
                    (home / nested / "Downloads").mkdir(parents=True)
                    (home / nested / "Downloads/keep").touch()
                for doc, heading, pattern, _, _ in CASES:
                    if not pattern.startswith("user/home_"):
                        continue
                    with self.subTest(heading=heading, home=home):
                        result, _, archives, _ = self._run(
                            doc, heading, pattern, home=f"{home}///"
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                        with tarfile.open(archives[0]) as package:
                            names = package.getnames()
                            self.assertTrue(package.getmember(f"{prefix}/document").isfile())
                            self.assertTrue(package.getmember(f"{prefix}/pointer").issym())
                            self.assertIn(f"{prefix}/project/Downloads/keep", names)
                            self.assertIn(f"{prefix}/saved/{prefix}/Downloads/keep", names)
                            self.assertFalse(any(path.endswith("/omit") for path in names))

    def test_workspace_link_cannot_replace_a_previous_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "release").mkdir()
            (root / "release/main.py").write_text("work", encoding="utf-8")
            link = root / "current"
            link.symlink_to("release", target_is_directory=True)
            for doc, heading, pattern, tool, final in CASES:
                if doc != "workspace.md" or tool != "tar":
                    continue
                for source in (str(link), f"{link}/"):
                    with self.subTest(heading=heading, source=source):
                        result, old, archives, staged = self._run(doc, heading, pattern, seed=final, source=source)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("SOURCE", result.stderr)
                        self.assertEqual(old.read_bytes(), b"previous")
                        self.assertEqual(archives, [old])
                        self.assertEqual(staged, [])

    def test_workspace_exclusions_only_apply_below_the_project_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "node_modules"
            (project / "src/node_modules").mkdir(parents=True)
            (project / "main.py").write_text("work", encoding="utf-8")
            (project / "src/node_modules/omit").touch()
            for doc, heading, pattern, tool, _ in CASES:
                if doc != "workspace.md" or tool != "tar":
                    continue
                with self.subTest(heading=heading):
                    result, _, archives, _ = self._run(doc, heading, pattern, source=project)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    with tarfile.open(archives[0]) as package:
                        self.assertIn("node_modules/main.py", package.getnames())
                        self.assertNotIn("node_modules/src/node_modules/omit", package.getnames())

    def test_verify_failure_publishes_nothing(self) -> None:
        for doc, heading, pattern, tool, final in CASES:
            if "自动化" not in heading and tool != "sqlite3":
                continue
            with self.subTest(doc=doc, heading=heading):
                result, old, archives, staged = self._run(doc, heading, pattern, seed=final, verify_rc=1)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("校验", result.stderr)
                self.assertEqual(archives, [old])
                self.assertEqual(old.read_bytes(), b"previous")
                self.assertEqual(staged, [])

    def test_success_publishes_private_archive_and_replaces_same_second_retry(self) -> None:
        for doc, heading, pattern, tool, final in CASES:
            with self.subTest(doc=doc, heading=heading):
                result, old, archives, staged = self._run(doc, heading, pattern, seed=final)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(archives, [old])
                self.assertEqual(old.name, final)
                self.assertEqual(stat.S_IMODE(old.stat().st_mode), 0o600)
                self.assertEqual(staged, [])
                if tool == "tar":
                    with tarfile.open(old) as package:
                        self.assertTrue(package.getmembers())
                else:
                    self.assertEqual(old.read_bytes(), b"sqlite-db")
