#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the alinux-admin mdadm configuration helper."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import time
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


def write_text_lf(path: Path, content: str) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


def write_executable(path: Path, content: str) -> None:
    write_text_lf(path, content)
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
    custom_stubs: dict[str, str] | None = None,
    reference: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str], list[str], list[str]]:
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    mdadm_log = root / "mdadm.log"
    dracut_log = root / "dracut.log"
    sudo_log = root / "sudo.log"
    mdadm_output_file = root / "mdadm_output.txt"
    for log in (mdadm_log, dracut_log, sudo_log):
        log.unlink(missing_ok=True)
    write_text_lf(mdadm_output_file, mdadm_output)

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
    if custom_stubs:
        for name, content in custom_stubs.items():
            write_executable(bindir / name, content)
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
    command = [bash, SCRIPT.as_posix(), *args]
    if reference is not None:
        command = [bash, "-c", reference.replace("/etc/mdadm.conf", env["MDADM_CONFIG_FILE"])]
    proc = subprocess.run(
        command,
        cwd=SCRIPT.parents[1] if reference is not None else root,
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
            write_text_lf(config, original)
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

    def test_rejects_conflicting_array_names_before_publishing(self) -> None:
        current = "ARRAY /dev/md0 UUID=11111111:22222222:33333333:44444444"
        scanned = "ARRAY /dev/md0 metadata=1.2 UUID=aaaaaaaa:bbbbbbbb:cccccccc:dddddddd"
        for existing, scan in (
            (current, scanned),
            (current, "ARRAY /dev/md1 UUID=new\n" + scanned),
            ('arr "/dev/md0"\n    UUID=old', scanned),
            ("# no arrays yet", current + "\n" + scanned),
            (current + "\n" + scanned, scanned),
            ("ARRAY UUID=old\n    /dev/md0 # continued", scanned),
        ):
            with self.subTest(existing=existing, scan=scan), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                config = root / "mdadm.conf"
                backup = root / "mdadm.conf.bak"
                original = (existing + "\n").encode()
                config.write_bytes(original)
                backup.write_bytes(b"previous backup\n")

                proc, _, rebuilds, _ = run_mdadm_config(
                    root, self.bash, "--config", str(config), mdadm_output=scan, uid=1000
                )

                self.assertNotEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("/dev/md0", proc.stderr)
                self.assertEqual(config.read_bytes(), original)
                self.assertEqual(backup.read_bytes(), b"previous backup\n")
                self.assertEqual(rebuilds, [])
                self.assertFalse(list(root.glob(".mdadm.conf.tmp.*")))

    def test_ignored_unnamed_and_commented_arrays_do_not_reserve_a_device(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "mdadm.conf"
            original = (
                "# ARRAY /dev/md0 UUID=old\n"
                "ARRAY <ignore> UUID=first\n"
                "ARRAY <ignore> UUID=second\n"
                "ARRAY UUID=third # /dev/md0\n"
                'ARRAY name="local:old name" UUID=fourth\n'
                "ARRAY /dev/md01 UUID=other\n"
            )
            write_text_lf(config, original)
            scan = "ARRAY /dev/md0 UUID=new"

            proc, _, rebuilds, _ = run_mdadm_config(
                root, self.bash, "--config", str(config), mdadm_output=scan
            )

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(config.read_bytes(), (original + scan + "\n").encode())
            self.assertEqual((root / "mdadm.conf.bak").read_bytes(), original.encode())
            self.assertEqual(rebuilds, ["-f"])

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
            write_text_lf(config, original)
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
            self.assertEqual((config.parent / "mdadm.conf.bak").read_text(), original)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(dracut_calls, ["-f"])
        self.assertIn("MAILADDR admin@example.com", after_failure)
        self.assertIn("ARRAY /dev/md0 metadata=1.2 UUID=abc", after_failure)
        self.assertIn("ARRAY /dev/md1 metadata=1.2 UUID=def", after_failure)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(dracut_calls2, ["-f"])
        self.assertIn("MAILADDR admin@example.com", after_retry)
        self.assertEqual(after_retry.count("ARRAY /dev/md1 metadata=1.2 UUID=def"), 1)

    def test_directory_destinations_stop_before_staging_or_rebuilding(self) -> None:
        for name in ("mdadm.conf", "mdadm.conf.bak"):
            with self.subTest(destination=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                config = root / "mdadm.conf"
                target = root / name
                target.mkdir()
                saved = target / config.name
                write_text_lf(saved, "# previous backup\n")
                original = "MAILADDR ops@example.com\n"
                if target != config:
                    write_text_lf(config, original)
                scratch = root / "tmp"
                scratch.mkdir()

                proc, _, dracut, calls = run_mdadm_config(
                    root,
                    self.bash,
                    "--config",
                    str(config),
                    uid=1000,
                    extra_env={"TMPDIR": str(scratch)},
                )

                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(str(target), proc.stderr)
                self.assertIn("directory", proc.stderr)
                self.assertIn(f"test -d {target}", calls)
                self.assertFalse(
                    any(c.startswith(("tee ", "cp ", "mv ")) for c in calls)
                )
                self.assertEqual(dracut, [])
                self.assertEqual(list(scratch.iterdir()), [])
                self.assertEqual(list(target.iterdir()), [saved])
                self.assertEqual(saved.read_text(), "# previous backup\n")
                if target != config:
                    self.assertEqual(config.read_text(), original)

    def test_partial_copy_never_publishes_a_backup(self) -> None:
        failing_cp = '#!/bin/sh\nfor dest do :; done\nprintf partial > "$dest"\nexit 42\n'
        for existing in (False, True):
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                config = root / "etc" / "mdadm.conf"
                config.parent.mkdir()
                config.write_bytes(b"# current\n")
                backup = config.with_name("mdadm.conf.bak")
                if existing:
                    backup.write_bytes(b"# previous\n")
                expected = {p.name: p.read_bytes() for p in config.parent.iterdir()}

                proc, _, dracut, _ = run_mdadm_config(
                    root,
                    self.bash,
                    "--config",
                    str(config),
                    uid=1000,
                    custom_stubs={"cp": failing_cp},
                )

                self.assertEqual(proc.returncode, 42, proc.stderr)
                self.assertEqual(dracut, [])
                self.assertEqual(
                    {p.name: p.read_bytes() for p in config.parent.iterdir()}, expected
                )

    @unittest.skipUnless(os.name == "posix", "requires symlinks")
    def test_required_backup_link_is_not_replaced_or_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config, backup = root / "mdadm.conf", root / "mdadm.conf.bak"
            saved = root / "saved"
            config.write_bytes(b"# current\n")
            saved.write_bytes(b"# previous\n")
            backup.symlink_to(saved)

            proc, _, dracut, _ = run_mdadm_config(root, self.bash, "--config", str(config))

            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(str(backup), proc.stderr)
            self.assertTrue(backup.is_symlink())
            self.assertEqual(saved.read_bytes(), b"# previous\n")
            self.assertEqual(config.read_bytes(), b"# current\n")
            self.assertEqual(dracut, [])

    def test_unused_backup_directory_allows_first_write_and_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "mdadm.conf"
            backup = root / "mdadm.conf.bak"
            backup.mkdir()
            for attempt in ("create", "unchanged"):
                with self.subTest(attempt=attempt):
                    proc, _, dracut, _ = run_mdadm_config(
                        root, self.bash, "--config", str(config)
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn("ARRAY /dev/md0", config.read_text())
                    self.assertEqual(list(backup.iterdir()), [])
                    self.assertEqual(dracut, ["-f"])

    def test_unchanged_scan_only_rebuilds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "mdadm.conf"
            scan = "ARRAY /dev/md0 metadata=1.2 UUID=abc"
            write_text_lf(config, scan)
            tmpdir = root / "tmp"
            tmpdir.mkdir()
            proc, _, dracut, calls = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
                uid=1000,
                mdadm_output=scan,
                extra_env={"TMPDIR": tmpdir.as_posix()},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(list(tmpdir.iterdir()), [])
            self.assertEqual(config.read_text(), scan)
            self.assertFalse((root / "mdadm.conf.bak").exists())
            self.assertFalse(any(call.startswith(("cp ", "tee ", "mv ")) for call in calls))
            self.assertEqual(dracut, ["-f"])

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

    def test_blank_initramfs_command_fails_before_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "etc" / "mdadm.conf"
            proc, mdadm_calls, dracut_calls, sudo_calls = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
                extra_env={"MDADM_INITRAMFS_CMD": " \t  "},
            )
            self.assertFalse(config.exists())
            self.assertFalse((root / "etc").exists())
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Empty initramfs command", proc.stderr)
        self.assertEqual(mdadm_calls, [])
        self.assertEqual(dracut_calls, [])
        self.assertEqual(sudo_calls, [])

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
        self.assertIn("HUP/INT/TERM", proc.stdout)
        self.assertEqual(mdadm_calls, [])
        self.assertEqual(dracut_calls, [])
        self.assertEqual(sudo_calls, [])

    def reference_block(self) -> str:
        if not REFERENCE.is_file():
            self.skipTest(f"missing reference: {REFERENCE}")
        text = REFERENCE.read_text(encoding="utf-8")
        marker = "**保存 RAID 配置 (Alinux4/RHEL):**"
        start = text.index(marker)
        block_start = text.index("```bash", start) + len("```bash")
        block_end = text.index("```", block_start)
        block = text[block_start:block_end].strip()
        return block

    def test_documented_reference_block_preserves_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "mdadm.conf"
            original = (
                "MAILADDR admin@example.com\n"
                "PROGRAM /usr/sbin/mdadm-event\n"
                "ARRAY /dev/md0 metadata=1.2 UUID=abc\n"
                "# keep this comment"
            )
            write_text_lf(config, original)
            added = "ARRAY /dev/md1 metadata=1.2 UUID=def"
            scan = "ARRAY /dev/md0 metadata=1.2 UUID=abc\n" + added + "\n"
            for _ in range(2):
                proc, mdadm, dracut, sudo = run_mdadm_config(
                    root, self.bash, mdadm_output=scan, reference=self.reference_block(),
                    extra_env={"MDADM_CONFIG_FILE": config.as_posix()},
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(mdadm, ["--detail --scan"])
                self.assertEqual(dracut, ["-f"])
                self.assertEqual(config.read_text(), original + "\n" + added + "\n")
                self.assertIn("bash scripts/mdadm-config.sh", sudo)
                self.assertEqual((root / "mdadm.conf.bak").read_text(), original)

    def test_failed_scan_in_reference_cannot_publish_partial_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "mdadm.conf"
            write_text_lf(config, "# existing\n")
            proc, _, dracut, _ = run_mdadm_config(
                root, self.bash, reference=self.reference_block(),
                extra_env={"MDADM_CONFIG_FILE": config.as_posix()},
                custom_stubs={"mdadm": "#!/bin/sh\necho 'ARRAY /dev/md9 UUID=partial'\nexit 17\n"},
            )
            self.assertEqual(proc.returncode, 17, proc.stderr)
            self.assertEqual(dracut, [])
            self.assertEqual(config.read_text(), "# existing\n")
            self.assertFalse((root / "mdadm.conf.bak").exists())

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

    def test_config_does_not_consume_an_option_as_a_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for option in ("--dry-run", "--help", "-h", "--config"):
                with self.subTest(option=option):
                    proc, mdadm, dracut, sudo = run_mdadm_config(
                        root, self.bash, "--config", option, uid=1000
                    )
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertEqual(proc.stderr, "Missing config path\n")
                    self.assertEqual(proc.stdout, "")
                    self.assertEqual((mdadm, dracut, sudo), ([], [], []))
                    self.assertFalse((root / option).exists())

    def test_explicit_path_can_name_an_option(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, mdadm, dracut, sudo = run_mdadm_config(
                root, self.bash, "--config", "./--dry-run"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("ARRAY /dev/md0", (root / "--dry-run").read_text())
            self.assertEqual(mdadm, ["--detail --scan"])
            self.assertEqual(dracut, ["-f"])
            self.assertEqual(sudo, [])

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

    def test_dry_run_prefixes_mdadm_scan_for_non_root_without_running_sudo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "etc" / "mdadm.conf"
            proc, mdadm_calls, dracut_calls, sudo_calls = run_mdadm_config(
                root, self.bash, "--dry-run", "--config", config.as_posix(), uid=1000
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("sudo mdadm --detail --scan", proc.stdout.splitlines())
            self.assertEqual((mdadm_calls, dracut_calls, sudo_calls), ([], [], []))

            for uid, extra_env in ((0, None), (1000, {"SUDO": ""})):
                proc_plain, _, _, sudo_plain = run_mdadm_config(
                    root,
                    self.bash,
                    "--dry-run",
                    "--config",
                    config.as_posix(),
                    uid=uid,
                    extra_env=extra_env,
                )
                self.assertEqual(proc_plain.returncode, 0, proc_plain.stderr)
                self.assertIn("mdadm --detail --scan", proc_plain.stdout.splitlines())
                self.assertEqual(sudo_plain, [])

    def test_non_root_elevates_mdadm_scan_via_sudo(self) -> None:
        elevating_stubs = {
            "sudo": (
                "#!/bin/sh\n"
                'printf "%s\\n" "$*" >> "$SUDO_LOG"\n'
                'MDADM_ELEVATED=1 exec "$@"\n'
            ),
            "mdadm": (
                "#!/bin/sh\n"
                'printf "%s\\n" "$*" >> "$MDADM_LOG"\n'
                'if [ "${MDADM_REQUIRE_SUDO:-0}" = "1" ] && [ "${MDADM_ELEVATED:-0}" != "1" ]; then\n'
                '  echo "mdadm: cannot open /dev/md0: Permission denied" >&2\n'
                "  exit 1\n"
                "fi\n"
                'cat "$MDADM_OUTPUT_FILE"\n'
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "etc" / "mdadm.conf"
            proc, mdadm_calls, dracut_calls, sudo_calls = run_mdadm_config(
                root,
                self.bash,
                "--config",
                config.as_posix(),
                uid=1000,
                extra_env={"MDADM_REQUIRE_SUDO": "1"},
                custom_stubs=elevating_stubs,
            )
            content = config.read_text(encoding="utf-8") if config.exists() else ""
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("mdadm --detail --scan", sudo_calls)
        self.assertEqual(mdadm_calls, ["--detail --scan"])
        self.assertEqual(dracut_calls, ["-f"])
        self.assertIn("ARRAY /dev/md0", content)
        self.assertFalse(any(call.startswith("rm ") for call in sudo_calls), sudo_calls)

        for uid, extra_env in ((0, None), (1000, {"SUDO": ""})):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                config = root / "etc" / "mdadm.conf"
                proc, mdadm_calls, _, sudo_calls = run_mdadm_config(
                    root,
                    self.bash,
                    "--config",
                    config.as_posix(),
                    uid=uid,
                    extra_env=extra_env,
                    custom_stubs=elevating_stubs,
                )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(mdadm_calls, ["--detail --scan"])
            self.assertEqual(sudo_calls, [])

    def test_config_path_starting_with_dash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "-mdadm.conf"
            proc, mdadm_calls, dracut_calls, sudo_calls = run_mdadm_config(
                root,
                self.bash,
                "--config",
                "-mdadm.conf",
            )
            exists = config.exists()
            content = config.read_text(encoding="utf-8") if exists else ""
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(exists)
        self.assertEqual(mdadm_calls, ["--detail --scan"])
        self.assertEqual(dracut_calls, ["-f"])
        self.assertEqual(sudo_calls, [])
        self.assertIn("ARRAY /dev/md0", content)

    def test_write_config_checks_existing_config_via_sudo(self) -> None:
        # Simulate a root-only (0700) config dir: unprivileged [ -f ] sees no
        # file under restricted/, while sudo maps accesses to real_etc/.
        sudo_mapper = (
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$SUDO_LOG"\n'
            "i=0; count=$#\n"
            'while [ "$i" -lt "$count" ]; do\n'
            '  arg="$1"; shift\n'
            '  case "$arg" in "$PUBLIC_DIR"*) arg="$REAL_DIR${arg#"$PUBLIC_DIR"}" ;; esac\n'
            '  set -- "$@" "$arg"\n'
            "  i=$((i + 1))\n"
            "done\n"
            'exec "$@"\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            public_dir, real_dir = root / "restricted", root / "real_etc"
            real_dir.mkdir(parents=True)
            real_config = real_dir / "mdadm.conf"
            original = (
                "MAILADDR ops@example.com\n"
                "# keep privileged comment\n"
                "ARRAY /dev/md0 metadata=1.2 UUID=abc\n"
            )
            write_text_lf(real_config, original)
            public_config = public_dir / "mdadm.conf"
            proc, _, dracut_calls, sudo_calls = run_mdadm_config(
                root,
                self.bash,
                "--config",
                public_config.as_posix(),
                mdadm_output="ARRAY /dev/md1 metadata=1.2 UUID=def\n",
                uid=1000,
                extra_env={"PUBLIC_DIR": public_dir.as_posix(), "REAL_DIR": real_dir.as_posix()},
                custom_stubs={"sudo": sudo_mapper},
            )
            merged = real_config.read_text(encoding="utf-8")
            backup = real_config.with_name(real_config.name + ".bak")
            backup_text = backup.read_text(encoding="utf-8") if backup.exists() else ""
            saved_files = set(real_dir.iterdir())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"test -f {public_config.as_posix()}", sudo_calls)
        self.assertIn(f"cat {public_config.as_posix()}", sudo_calls)
        prefix = f"cp -p {public_config.as_posix()} "
        copies = [cmd[len(prefix) :] for cmd in sudo_calls if cmd.startswith(prefix)]
        self.assertEqual(len(copies), 1, sudo_calls)
        self.assertEqual(Path(copies[0]).parent, real_dir)
        self.assertIn(f"mv -fT -- {copies[0]} {public_config.as_posix()}.bak", sudo_calls)
        self.assertEqual(saved_files, {real_config, backup})
        self.assertEqual(dracut_calls, ["-f"])
        self.assertEqual(backup_text, original)
        for expected in (
            "MAILADDR ops@example.com",
            "# keep privileged comment",
            "ARRAY /dev/md0 metadata=1.2 UUID=abc",
            "ARRAY /dev/md1 metadata=1.2 UUID=def",
        ):
            self.assertIn(expected, merged)

    def test_write_failure_cleans_up_temp_files_and_preserves_exit_status(self) -> None:
        for failing_cmd, exit_code, uid, expect_sudo_rm in (("cp", 42, 1000, True), ("mv", 37, 0, False)):
            with self.subTest(failing_cmd=failing_cmd, uid=uid):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp).resolve()
                    tmpdir = root / "tmp"
                    tmpdir.mkdir()
                    config = root / "etc" / "mdadm.conf"
                    config.parent.mkdir(parents=True)
                    original = "MAILADDR ops@example.com\nARRAY /dev/md0 metadata=1.2 UUID=abc\n"
                    write_text_lf(config, original)
                    proc, _, dracut_calls, sudo_calls = run_mdadm_config(
                        root,
                        self.bash,
                        "--config",
                        config.as_posix(),
                        mdadm_output="ARRAY /dev/md1 metadata=1.2 UUID=def\n",
                        uid=uid,
                        extra_env={"TMPDIR": tmpdir.as_posix()},
                        custom_stubs={failing_cmd: f"#!/bin/sh\nexit {exit_code}\n"},
                    )
                    leftover_tmp = [p.name for p in tmpdir.iterdir()]
                    leftover_stage = [p.name for p in config.parent.glob(".mdadm.conf.tmp.*")]
                    final_content = config.read_text(encoding="utf-8")
                self.assertEqual(proc.returncode, exit_code)
                self.assertEqual(leftover_tmp, [])
                self.assertEqual(leftover_stage, [])
                self.assertEqual(final_content, original)
                self.assertEqual(dracut_calls, [])
                if expect_sudo_rm:
                    self.assertTrue(any(call.startswith("rm -f ") for call in sudo_calls), sudo_calls)
                else:
                    self.assertEqual(sudo_calls, [])


    @unittest.skipUnless(os.name == "posix", "requires POSIX signals")
    def test_documented_reference_sigterm_cleans_up_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindir, tmpdir, etc = root / "bin", root / "tmp", root / "etc"
            for d in (bindir, tmpdir, etc):
                d.mkdir()
            config, ready = etc / "mdadm.conf", root / "tee_ready"
            original = "MAILADDR ops@example.com\nARRAY /dev/md0 metadata=1.2 UUID=abc\n"
            write_text_lf(config, original)
            write_executable(bindir / "sudo", '#!/bin/sh\nexec "$@"\n')
            write_executable(bindir / "id", "#!/bin/sh\necho 0\n")
            write_executable(bindir / "mdadm", "#!/bin/sh\necho 'ARRAY /dev/md1 metadata=1.2 UUID=def'\n")
            write_executable(bindir / "dracut", "#!/bin/sh\nexit 0\n")
            write_executable(
                bindir / "tee",
                '#!/bin/sh\nprintf partial > "$1"\nprintf "%s\\n" "$PPID" > "$READY.tmp"\n'
                'mv "$READY.tmp" "$READY"\nsleep 30 >/dev/null 2>&1 &\nsp=$!\n'
                'trap \'kill "$sp" 2>/dev/null || true; exit 143\' TERM\nwait "$sp"\n',
            )
            env = {
                "PATH": bindir.as_posix() + os.pathsep + os.environ.get("PATH", ""),
                "HOME": root.as_posix(), "TMPDIR": tmpdir.as_posix(),
                "MDADM_CONFIG_FILE": config.as_posix(), "READY": ready.as_posix(),
                "LC_ALL": "C", "TERM": "dumb",
            }
            proc = subprocess.Popen(
                [self.bash, "-c", self.reference_block()], cwd=SCRIPT.parents[1], env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.monotonic() + 10.0
                while not ready.exists() and time.monotonic() < deadline and proc.poll() is None:
                    time.sleep(0.02)
                self.assertTrue(ready.exists(), "tee stub did not start")
                os.kill(int(ready.read_text(encoding="utf-8").strip()), signal.SIGTERM)
                stdout, stderr = proc.communicate(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 143, stdout + stderr)
            self.assertEqual(list(tmpdir.iterdir()), [])
            self.assertEqual(list(etc.glob(".mdadm.conf.tmp.*")), [])
            self.assertEqual(config.read_text(encoding="utf-8"), original)
            self.assertFalse((etc / "mdadm.conf.bak").exists())


if __name__ == "__main__":
    unittest.main()
