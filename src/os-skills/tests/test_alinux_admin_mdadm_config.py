#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the alinux-admin mdadm configuration helper."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "system-admin"
    / "alinux-admin"
    / "scripts"
    / "mdadm-config.sh"
)
REFERENCE = (
    Path(__file__).resolve().parents[1]
    / "system-admin"
    / "alinux-admin"
    / "references"
    / "filesystem-management.md"
)


def write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def read_log(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def run_mdadm_config(
    root: Path,
    bash: str,
    *args: str,
    mdadm_output: str = "ARRAY /dev/md0 metadata=1.2 UUID=abc",
    extra_env: dict[str, str] | None = None,
    uid: int = 0,
    dracut_fail: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[str], list[str], list[str]]:
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    mdadm_log = root / "mdadm.log"
    dracut_log = root / "dracut.log"
    sudo_log = root / "sudo.log"
    mdadm_output_file = root / "mdadm_output.txt"
    for log in (mdadm_log, dracut_log, sudo_log):
        log.unlink(missing_ok=True)
    mdadm_output_file.write_text(mdadm_output, encoding="utf-8", newline="\n")

    write_executable(
        bindir / "mdadm",
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$MDADM_LOG"\n'
        'cat "$MDADM_OUTPUT_FILE"\n',
    )
    write_executable(
        bindir / "dracut",
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$DRACUT_LOG"\n'
        f"exit {1 if dracut_fail else 0}\n",
    )
    write_executable(
        bindir / "sudo",
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$SUDO_LOG"\n'
        'exec "$@"\n',
    )
    write_executable(
        bindir / "id",
        "#!/bin/sh\n"
        f"printf '%s\\n' '{uid}'\n",
    )
    env = {
        "PATH": bindir.as_posix() + os.pathsep + os.environ.get("PATH", ""),
        "HOME": root.as_posix(),
        "MDADM_LOG": mdadm_log.as_posix(),
        "DRACUT_LOG": dracut_log.as_posix(),
        "SUDO_LOG": sudo_log.as_posix(),
        "MDADM_OUTPUT_FILE": mdadm_output_file.as_posix(),
        "LC_ALL": "C",
        "TERM": "dumb",
    }
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [bash, SCRIPT.as_posix(), *args],
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )
    return proc, read_log(mdadm_log), read_log(dracut_log), read_log(sudo_log)


class TestAlinuxAdminMdadmConfig(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest(f"missing script: {SCRIPT}")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_dry_run_prints_alinux_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "etc" / "mdadm.conf"
            proc, mdadm_calls, dracut_calls, sudo_calls = run_mdadm_config(
                root,
                self.bash,
                "--dry-run",
                "--config",
                config.as_posix(),
                uid=1000,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("mdadm --detail --scan", proc.stdout)
        self.assertIn("sudo mkdir -p", proc.stdout)
        self.assertIn("sudo tee ", proc.stdout)
        self.assertIn("sudo mv -f ", proc.stdout)
        self.assertIn("sudo dracut -f", proc.stdout)
        self.assertIn(config.as_posix(), proc.stdout)
        self.assertEqual(mdadm_calls, [])
        self.assertEqual(dracut_calls, [])
        self.assertEqual(sudo_calls, [])
        self.assertFalse(config.exists())

    def test_writes_config_and_rebuilds_initramfs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "etc" / "mdadm.conf"
            proc, mdadm_calls, dracut_calls, sudo_calls = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
            )
            content = config.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(mdadm_calls, ["--detail --scan"])
        self.assertEqual(dracut_calls, ["-f"])
        self.assertEqual(sudo_calls, [])
        self.assertIn("ARRAY /dev/md0", content)

    def test_preserves_existing_entries_and_dedupes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "etc" / "mdadm.conf"
            config.parent.mkdir(parents=True)
            original = (
                "MAILADDR admin@example.com\n"
                "PROGRAM /usr/sbin/mdadm-event\n"
                "ARRAY /dev/md0 metadata=1.2 UUID=abc\n"
                "# keep this comment\n"
            )
            config.write_text(original, encoding="utf-8", newline="\n")
            scan = (
                "ARRAY /dev/md0 metadata=1.2 UUID=abc\n"
                "ARRAY /dev/md1 metadata=1.2 UUID=def\n"
            )
            proc, _, dracut_calls, _ = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
                mdadm_output=scan,
            )
            content = config.read_text(encoding="utf-8")
            backup = config.with_name(config.name + ".bak")
            backup_content = backup.read_text(encoding="utf-8") if backup.exists() else ""
            proc2, _, dracut_calls2, _ = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
                mdadm_output=scan,
            )
            content2 = config.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(dracut_calls, ["-f"])
        self.assertEqual(dracut_calls2, ["-f"])
        self.assertEqual(backup_content, original)
        for expected in (
            "MAILADDR admin@example.com",
            "PROGRAM /usr/sbin/mdadm-event",
            "ARRAY /dev/md0 metadata=1.2 UUID=abc",
            "ARRAY /dev/md1 metadata=1.2 UUID=def",
            "# keep this comment",
        ):
            self.assertIn(expected, content)
            self.assertIn(expected, content2)
        self.assertEqual(content.count("ARRAY /dev/md0 metadata=1.2 UUID=abc"), 1)
        self.assertEqual(content.count("ARRAY /dev/md1 metadata=1.2 UUID=def"), 1)
        self.assertEqual(content2.count("ARRAY /dev/md0 metadata=1.2 UUID=abc"), 1)
        self.assertEqual(content2.count("ARRAY /dev/md1 metadata=1.2 UUID=def"), 1)

    def test_sudo_defaults_and_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "etc" / "mdadm.conf"
            proc, _, dracut_calls, sudo_calls = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
                uid=1000,
            )
            content = config.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(any(call.startswith("mkdir -p ") for call in sudo_calls), sudo_calls)
        self.assertTrue(any(call.startswith("tee ") for call in sudo_calls), sudo_calls)
        self.assertTrue(any(call.startswith("mv -f ") for call in sudo_calls), sudo_calls)
        self.assertIn("dracut -f", sudo_calls)
        self.assertEqual(dracut_calls, ["-f"])
        self.assertIn("ARRAY /dev/md0", content)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "etc" / "mdadm.conf"
            proc, _, dracut_calls, sudo_calls = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
                uid=0,
            )
            content = config.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sudo_calls, [])
        self.assertEqual(dracut_calls, ["-f"])
        self.assertIn("ARRAY /dev/md0", content)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "etc" / "mdadm.conf"
            proc, _, dracut_calls, sudo_calls = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
                uid=1000,
                extra_env={"SUDO": ""},
            )
            content = config.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sudo_calls, [])
        self.assertEqual(dracut_calls, ["-f"])
        self.assertIn("ARRAY /dev/md0", content)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "etc" / "mdadm.conf"
            proc, _, _, sudo_calls = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
                uid=0,
                extra_env={"SUDO": "sudo"},
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("dracut -f", sudo_calls)

    def test_dracut_failure_preserves_config_and_retry_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "etc" / "mdadm.conf"
            config.parent.mkdir(parents=True)
            original = (
                "MAILADDR admin@example.com\n"
                "ARRAY /dev/md0 metadata=1.2 UUID=abc\n"
            )
            config.write_text(original, encoding="utf-8", newline="\n")
            scan = (
                "ARRAY /dev/md0 metadata=1.2 UUID=abc\n"
                "ARRAY /dev/md1 metadata=1.2 UUID=def\n"
            )
            proc, _, dracut_calls, _ = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
                mdadm_output=scan,
                dracut_fail=True,
            )
            after_failure = config.read_text(encoding="utf-8")
            proc2, _, dracut_calls2, _ = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
                mdadm_output=scan,
            )
            after_retry = config.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(dracut_calls, ["-f"])
        self.assertIn("MAILADDR admin@example.com", after_failure)
        self.assertIn("ARRAY /dev/md0 metadata=1.2 UUID=abc", after_failure)
        self.assertIn("ARRAY /dev/md1 metadata=1.2 UUID=def", after_failure)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(dracut_calls2, ["-f"])
        self.assertIn("MAILADDR admin@example.com", after_retry)
        self.assertEqual(after_retry.count("ARRAY /dev/md1 metadata=1.2 UUID=def"), 1)

    def test_initramfs_command_does_not_expand_globs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "cwd-secret-file.txt").write_text("secret", encoding="utf-8")
            config = root / "etc" / "mdadm.conf"
            proc, _, dracut_calls, _ = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
                extra_env={"MDADM_INITRAMFS_CMD": "echo *"},
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "*")
        self.assertNotIn("cwd-secret-file.txt", proc.stdout)
        self.assertEqual(dracut_calls, [])

    def test_help_documents_root_and_merge_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, mdadm_calls, dracut_calls, sudo_calls = run_mdadm_config(
                root, self.bash, "--help"
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("sudo", proc.stdout)
        self.assertIn("root", proc.stdout)
        self.assertIn("preserving existing", proc.stdout)
        self.assertIn("dracut -f", proc.stdout)
        self.assertEqual(mdadm_calls, [])
        self.assertEqual(dracut_calls, [])
        self.assertEqual(sudo_calls, [])

    def test_documented_reference_block_preserves_entries(self) -> None:
        if not REFERENCE.is_file():
            self.skipTest(f"missing reference: {REFERENCE}")
        text = REFERENCE.read_text(encoding="utf-8")
        marker = "**保存 RAID 配置 (Alinux4/RHEL):**"
        start = text.index(marker)
        block_start = text.index("```bash", start) + len("```bash")
        block_end = text.index("```", block_start)
        block = text[block_start:block_end].strip()
        self.assertIn("sudo dracut -f", block)
        self.assertIn("grep -qxF", block)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "etc" / "mdadm.conf"
            config.parent.mkdir(parents=True)
            original = (
                "MAILADDR admin@example.com\n"
                "PROGRAM /usr/sbin/mdadm-event\n"
                "ARRAY /dev/md0 metadata=1.2 UUID=abc\n"
            )
            config.write_text(original, encoding="utf-8", newline="\n")
            bindir = root / "bin"
            bindir.mkdir()
            mdadm_log = root / "mdadm.log"
            dracut_log = root / "dracut.log"
            sudo_log = root / "sudo.log"
            mdadm_output_file = root / "mdadm_output.txt"
            mdadm_output_file.write_text(
                "ARRAY /dev/md0 metadata=1.2 UUID=abc\n"
                "ARRAY /dev/md1 metadata=1.2 UUID=def\n",
                encoding="utf-8",
                newline="\n",
            )
            write_executable(
                bindir / "mdadm",
                "#!/bin/sh\n"
                'printf "%s\\n" "$*" >> "$MDADM_LOG"\n'
                'cat "$MDADM_OUTPUT_FILE"\n',
            )
            write_executable(
                bindir / "dracut",
                "#!/bin/sh\n"
                'printf "%s\\n" "$*" >> "$DRACUT_LOG"\n',
            )
            write_executable(
                bindir / "sudo",
                "#!/bin/sh\n"
                'printf "%s\\n" "$*" >> "$SUDO_LOG"\n'
                'exec "$@"\n',
            )
            script = block.replace("/etc/mdadm.conf", config.as_posix())
            env = {
                "PATH": bindir.as_posix() + os.pathsep + os.environ.get("PATH", ""),
                "HOME": root.as_posix(),
                "MDADM_LOG": mdadm_log.as_posix(),
                "DRACUT_LOG": dracut_log.as_posix(),
                "SUDO_LOG": sudo_log.as_posix(),
                "MDADM_OUTPUT_FILE": mdadm_output_file.as_posix(),
                "LC_ALL": "C",
                "TERM": "dumb",
            }
            proc = subprocess.run(
                [self.bash, "-c", script],
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            content = config.read_text(encoding="utf-8")
            proc2 = subprocess.run(
                [self.bash, "-c", script],
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            content2 = config.read_text(encoding="utf-8")
            dracut_calls = read_log(dracut_log)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(dracut_calls, ["-f", "-f"])
        for expected in (
            "MAILADDR admin@example.com",
            "PROGRAM /usr/sbin/mdadm-event",
            "ARRAY /dev/md0 metadata=1.2 UUID=abc",
            "ARRAY /dev/md1 metadata=1.2 UUID=def",
        ):
            self.assertIn(expected, content)
            self.assertIn(expected, content2)
        self.assertEqual(content.count("ARRAY /dev/md1 metadata=1.2 UUID=def"), 1)
        self.assertEqual(content2.count("ARRAY /dev/md1 metadata=1.2 UUID=def"), 1)

    def test_empty_scan_fails_without_rebuilding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "etc" / "mdadm.conf"
            proc, mdadm_calls, dracut_calls, sudo_calls = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
                mdadm_output="",
            )
            exists = config.exists()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("No mdadm arrays found", proc.stderr)
        self.assertEqual(mdadm_calls, ["--detail --scan"])
        self.assertEqual(dracut_calls, [])
        self.assertEqual(sudo_calls, [])
        self.assertFalse(exists)

    def test_unknown_option_and_missing_config_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, mdadm_calls, dracut_calls, sudo_calls = run_mdadm_config(
                root, self.bash, "--bogus"
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("Unknown option", proc.stderr)
            self.assertEqual(mdadm_calls, [])
            self.assertEqual(dracut_calls, [])
            self.assertEqual(sudo_calls, [])
            proc, mdadm_calls, dracut_calls, sudo_calls = run_mdadm_config(
                root, self.bash, "--config"
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("Missing config path", proc.stderr)
            self.assertEqual(mdadm_calls, [])
            self.assertEqual(dracut_calls, [])
            self.assertEqual(sudo_calls, [])

    def test_environment_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "custom" / "mdadm.conf"
            proc, mdadm_calls, dracut_calls, sudo_calls = run_mdadm_config(
                root,
                self.bash,
                extra_env={
                    "MDADM_CONFIG_FILE": config.as_posix(),
                    "MDADM_INITRAMFS_CMD": "dracut --force",
                },
            )
            content = config.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(mdadm_calls, ["--detail --scan"])
        self.assertEqual(dracut_calls, ["--force"])
        self.assertEqual(sudo_calls, [])
        self.assertIn("ARRAY /dev/md0", content)


if __name__ == "__main__":
    unittest.main()
