#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Exercise both documented backup jobs without running a real deletion."""

from __future__ import annotations

import glob
import io
import os
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

REFERENCES = (
    Path(__file__).resolve().parents[1] / "system-admin/backup-restore/references"
)
JOBS = {
    "workspace": ("自动化备份脚本", "workspace_", 14),
    "user": ("自动化用户备份脚本", "home_{user}_", 30),
}
STUBS = r"""
mkdir() { :; }
date() { echo 20260101_120000; }
df() { echo 1000; }
du() { echo 1; }
record() { local IFS=$'\t'; printf '%s\n' "$*" >> calls; }
tar() {
    record "$1" "$2"
    [[ "$2" == "$EXPECTED".* ]] || return 98
    case "$1" in
        -czf)
            if (( CREATE_RC )); then return "$CREATE_RC"; fi
            if [[ -f payload ]]; then cp payload "$2"; fi ;;
        -tzf)
            if (( VERIFY_RC )); then echo partial-listing; return "$VERIFY_RC"; fi
            command tar "$@" ;;
        *) return 99 ;;
    esac
}
find() { record find "$@"; return "$CLEAN_RC"; }
"""


def backup_script(name: str) -> str:
    text = (REFERENCES / f"{name}.md").read_text(encoding="utf-8")
    section = text.split(f"## {JOBS[name][0]}\n", 1)[1].split("\n## ", 1)[0]
    script = section.split("```bash\n", 1)[1].split("\n```", 1)[0]
    return script.replace(f'DEST="/backups/{name}"', 'DEST="$TARGET"')


def archive_bytes() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("hello.txt")
        info.size = 5
        archive.addfile(info, io.BytesIO(b"hello"))
    return buffer.getvalue()


class BackupRotationTests(unittest.TestCase):
    def run_job(
        self,
        name: str,
        payload: bytes | None,
        *,
        create: int = 0,
        verify: int = 0,
        clean: int = 0,
        user: str = "demo",
    ) -> tuple[
        subprocess.CompletedProcess[str], list[list[str]], bytes | None, int | None
    ]:
        prefix = JOBS[name][1].format(user=user)
        with tempfile.TemporaryDirectory(prefix="backup rotation ") as directory:
            root = Path(directory)
            old = root / f"{prefix}20200101_120000.tar.gz"
            original = archive_bytes()
            old.write_bytes(original)
            script = backup_script(name)
            if name == "workspace":
                (root / "project").mkdir()
                script = script.replace("/path/to/project", "$TARGET/project")
            else:
                (root / user).mkdir()
            if payload is not None:
                (root / "payload").write_bytes(payload)
            expected = str(root / f"{prefix}20260101_120000.tar.gz")
            staged_prefix = str(root / f".{prefix}20260101_120000")
            result = subprocess.run(
                ["bash", "-c", STUBS + script],
                cwd=root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": str(root / user),
                    "USER": user,
                    "TARGET": directory,
                    "EXPECTED": staged_prefix,
                    "CREATE_RC": str(create),
                    "VERIFY_RC": str(verify),
                    "CLEAN_RC": str(clean),
                },
            )
            self.assertEqual(old.read_bytes(), original)
            self.assertEqual(
                list(root.glob(f".{glob.escape(prefix)}20260101_120000.*")), []
            )
            log = (root / "calls").read_text(encoding="utf-8").splitlines()
            calls = [line.split("\t") for line in log]
            self.assertEqual(calls[0][0], "-czf")
            self.assertTrue(calls[0][1].startswith(staged_prefix + "."), calls[0])
            self.assertNotEqual(calls[0][1], expected)
            self.assertNotIn("[FAIL]", result.stdout)
            if result.returncode:
                self.assertIn("[FAIL]", result.stderr)
                self.assertNotIn("[OK]", result.stdout)
                self.assertNotIn("已清理", result.stdout)
            published = Path(expected)
            return (
                result,
                calls,
                published.read_bytes() if published.exists() else None,
                published.stat().st_mode & 0o777 if published.exists() else None,
            )

    def test_success_prunes_only_after_verifying_the_new_archive(self) -> None:
        for name, (_, _, days) in JOBS.items():
            with self.subTest(job=name):
                payload = archive_bytes()
                result, calls, published, mode = self.run_job(name, payload)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(published, payload)
                self.assertEqual(mode, 0o600)
                path = calls[0][1]
                dest = str(Path(path).parent)
                self.assertEqual(calls[1], ["-tzf", path])
                self.assertEqual(len(calls), 3)
                self.assertEqual(calls[2][:2], ["find", dest])
                self.assertEqual(calls[2][-3:], ["-mtime", f"+{days}", "-delete"])
                self.assertIn("[OK]", result.stdout)
                self.assertIn(f"已清理 {days}", result.stdout)

    def test_user_rotation_selects_only_own_expired_archives(self) -> None:
        for user in ("demo", "team_one", "dev[1]", "dev?", "dev*", r"dev\1"):
            with self.subTest(user=user), tempfile.TemporaryDirectory() as directory:
                result, calls, _, _ = self.run_job("user", archive_bytes(), user=user)
                self.assertEqual(result.returncode, 0, result.stderr)
                root = Path(directory)
                expired = f"home_{user}_20200101_120000.tar.gz"
                (root / "hold").mkdir()
                for name in (
                    expired,
                    f"hold/{expired}",
                    f"home_{user}_two_20200101_120000.tar.gz",
                    f"home_{user}_manual.tar.gz",
                    f"home_{user}_20200101_manual.tar.gz",
                    "home_dev1_20200101_120000.tar.gz",
                ):
                    (root / name).touch()
                (root / f"home_{user}_20200102_120000.tar.gz").mkdir()
                (root / f"home_{user}_20200103_120000.tar.gz").symlink_to(expired)
                old = time.time() - 35 * 86400
                for path in root.rglob("*"):
                    os.utime(path, (old, old), follow_symlinks=False)
                (root / f"home_{user}_20200104_120000.tar.gz").touch()

                # Replay the recorded predicate without its destructive action.
                args = calls[-1]
                self.assertEqual(args[-1], "-delete")
                self.assertNotIn("-delete", args[:-1])
                selected = subprocess.check_output(
                    ["find", ".", *args[2:-1], "-print"], cwd=root, text=True, timeout=5
                )
                self.assertEqual(selected.splitlines(), [f"./{expired}"])

    def test_workspace_rotation_selects_only_own_expired_archives(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result, calls, _, _ = self.run_job("workspace", archive_bytes())
            self.assertEqual(result.returncode, 0, result.stderr)
            root = Path(directory)
            expired = "workspace_20200101_120000.tar.gz"
            (root / "hold").mkdir()
            for name in (
                expired,
                f"hold/{expired}",
                "workspace_manual.tar.gz",
                "workspace_20200101_manual.tar.gz",
            ):
                (root / name).touch()
            (root / "workspace_20200102_120000.tar.gz").mkdir()
            (root / "workspace_20200103_120000.tar.gz").symlink_to(expired)
            old = time.time() - 20 * 86400
            for path in root.rglob("*"):
                os.utime(path, (old, old), follow_symlinks=False)
            (root / "workspace_20200104_120000.tar.gz").touch()

            # Replay the recorded predicate without its destructive action.
            args = calls[-1]
            self.assertEqual(args[-1], "-delete")
            self.assertNotIn("-delete", args[:-1])
            selected = subprocess.check_output(
                ["find", ".", *args[2:-1], "-print"], cwd=root, text=True, timeout=5
            )
            self.assertEqual(selected.splitlines(), [f"./{expired}"])

    def test_create_failure_stops_before_verification(self) -> None:
        for name in JOBS:
            with self.subTest(job=name):
                result, calls, published, _ = self.run_job(name, None, create=3)
                self.assertEqual(result.returncode, 3)
                self.assertEqual(len(calls), 1)
                self.assertIsNone(published)

    def test_verification_status_reaches_the_scheduler_without_cleanup(self) -> None:
        for name in JOBS:
            for status in (1, 2):
                with self.subTest(job=name, status=status):
                    result, calls, published, _ = self.run_job(
                        name, archive_bytes(), verify=status
                    )
                    self.assertEqual(result.returncode, status)
                    self.assertEqual(calls[1:], [["-tzf", calls[0][1]]])
                    self.assertIn("校验", result.stderr)
                    self.assertIsNone(published)

    def test_unusable_archive_preserves_old_backups(self) -> None:
        for name in JOBS:
            for data in (None, b"", b"not-an-archive", archive_bytes()[:32]):
                with self.subTest(job=name, data=data):
                    result, calls, published, _ = self.run_job(name, data)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(calls[1:], [["-tzf", calls[0][1]]] if data else [])
                    self.assertIsNone(published)

    def test_inherited_tar_options_stop_before_backup_and_rotation(self) -> None:
        for job in JOBS:
            for options in ("--no-recursion", "--listed-incremental=state", "--exclude=*.py"):
                with self.subTest(job=job, options=options), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    source = root / "project"
                    source.mkdir()
                    (source / "module.py").write_bytes(b"source\n")
                    dest = root / "backups"
                    dest.mkdir()
                    old = dest / (JOBS[job][1].format(user="demo") + "20200101_120000.tar.gz")
                    original = archive_bytes()
                    old.write_bytes(original)
                    script = backup_script(job).replace("/path/to/project", "$HOME")
                    result = subprocess.run(
                        ["bash", "-c", "find() { touch rotation; }\n" + script],
                        cwd=root,
                        env={
                            "HOME": str(source),
                            "TARGET": str(dest),
                            "USER": "demo",
                            "PATH": "/usr/bin:/bin",
                            "TAR_OPTIONS": options,
                        },
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn("TAR_OPTIONS", result.stderr)
                    self.assertNotIn(options, result.stderr)
                    self.assertFalse((root / "state").exists())
                    self.assertFalse((root / "rotation").exists())
                    self.assertEqual(list(dest.iterdir()), [old])
                    self.assertEqual(old.read_bytes(), original)

    def test_memberless_archive_stops_publication_and_rotation(self) -> None:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz"):
            pass
        for name in JOBS:
            with self.subTest(job=name):
                result, calls, published, _ = self.run_job(name, buffer.getvalue())
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("校验", result.stderr)
                self.assertEqual(calls[1:], [["-tzf", calls[0][1]]])
                self.assertIsNone(published)

    def test_cleanup_failure_reaches_the_scheduler(self) -> None:
        for name in JOBS:
            with self.subTest(job=name):
                payload = archive_bytes()
                result, calls, published, _ = self.run_job(name, payload, clean=7)
                self.assertEqual(result.returncode, 7)
                self.assertEqual([call[0] for call in calls], ["-czf", "-tzf", "find"])
                self.assertIn("清理", result.stderr)
                self.assertEqual(published, payload)


if __name__ == "__main__":
    unittest.main()
