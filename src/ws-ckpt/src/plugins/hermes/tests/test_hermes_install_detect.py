"""Regression tests for Hermes install-hermes.sh and detect-hermes.sh."""

import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest


SCRIPTS = Path(__file__).resolve().parents[4] / "scripts" / "hermes"


class TestHermesInstallAndDetect(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ws-ckpt-hermes-lifecycle-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "hermes home"
        self.home.mkdir(parents=True)

        self.payload = self.root / "payload"
        self.plugin_src = self.payload / "share/anolisa/plugins/ws-ckpt/hermes"
        self.plugin_src.mkdir(parents=True)
        (self.plugin_src / "plugin.yaml").write_text("name: ws-ckpt\n", encoding="utf-8")
        (self.plugin_src / "__init__.py").write_text("# plugin entry\n", encoding="utf-8")

        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.hermes_bin = self.bin_dir / "hermes"
        self.hermes_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.hermes_bin.chmod(0o755)
        self.ws_ckpt_bin = self.bin_dir / "ws-ckpt"
        self.ws_ckpt_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.ws_ckpt_bin.chmod(0o755)

        self.plugin_dst = self.home / "plugins/ws-ckpt"
        self.backup_root = self.home / "plugins-backups"
        self.skill_dst = self.home / "skills/ws-ckpt"

    def _base_env(self, *, include_hermes_bin: bool = True, extra=None, prepend_bin=None):
        # Keep a minimal deterministic PATH so host tools like a real `hermes`
        # binary cannot interfere with the test fixture.
        path_entries = [str(self.bin_dir), "/usr/bin", "/bin"]
        if not include_hermes_bin:
            ws_only_bin = self.root / "ws-only-bin"
            ws_only_bin.mkdir(exist_ok=True)
            link = ws_only_bin / "ws-ckpt"
            if not link.exists():
                link.symlink_to(self.ws_ckpt_bin)
            path_entries = [str(ws_only_bin), "/usr/bin", "/bin"]
        if prepend_bin is not None:
            path_entries = [str(prepend_bin)] + path_entries
        env = {
            "HOME": str(self.root / "empty-user-home"),
            "PATH": os.pathsep.join(path_entries),
            "HERMES_HOME": str(self.home) + "/",
            "HERMES_BIN": str(self.hermes_bin) if include_hermes_bin else "",
            "HERMES_SKILLS_DIR": str(self.home / "skills"),
            "ANOLISA_TARGET_DIR": str(self.payload),
            "ANOLISA_PROJECT_ROOT": "",
            "ANOLISA_DRY_RUN": "0",
        }
        if extra:
            env.update(extra)
        return env

    def run_install(self, *, dry_run: bool = False, extra_env=None, prepend_bin=None, cwd=None):
        env = self._base_env(
            include_hermes_bin=False,
            extra=extra_env,
            prepend_bin=prepend_bin,
        )
        env["ANOLISA_DRY_RUN"] = "1" if dry_run else "0"
        return subprocess.run(
            ["bash", str(SCRIPTS / "install-hermes.sh")],
            env=env,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def _extract_prefixed_line(self, text: str, prefix: str) -> str:
        for line in text.splitlines():
            if line.startswith(prefix):
                return line[len(prefix):]
        self.fail(f"expected line starting with {prefix!r} in output:\n{text}")

    def run_detect(self, *, include_hermes_bin: bool = True, extra_env=None, prepend_bin=None):
        env = self._base_env(
            include_hermes_bin=include_hermes_bin,
            extra=extra_env,
            prepend_bin=prepend_bin,
        )
        return subprocess.run(
            ["bash", str(SCRIPTS / "detect-hermes.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    # ------------------------------------------------------------------
    # install-hermes.sh
    # ------------------------------------------------------------------

    def test_install_fresh_creates_symlink(self):
        proc = self.run_install()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.plugin_dst.is_symlink())
        self.assertEqual(self.plugin_dst.resolve(), self.plugin_src.resolve())
        self.assertFalse(self.backup_root.exists())

    def test_install_replaces_existing_real_directory_and_preserves_backup(self):
        # Simulate a manual or incomplete plugin directory with custom user files.
        self.plugin_dst.mkdir(parents=True)
        (self.plugin_dst / "stale.py").write_text("# stale copy\n", encoding="utf-8")
        (self.plugin_dst / "local-settings.json").write_text(
            '{"retention": 14, "custom": true}\n', encoding="utf-8"
        )
        (self.plugin_dst / "nested").mkdir()
        (self.plugin_dst / "nested/note.txt").write_text("keep me\n", encoding="utf-8")

        proc = self.run_install()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(
            self.plugin_dst.is_symlink(),
            f"expected {self.plugin_dst} to be replaced by a symlink, not kept as a directory",
        )
        self.assertEqual(self.plugin_dst.resolve(), self.plugin_src.resolve())
        self.assertFalse((self.plugin_dst / "hermes").exists())
        # Backup must stay outside plugins/ so Hermes does not scan it as a duplicate plugin.
        self.assertEqual(list((self.home / "plugins").iterdir()), [self.plugin_dst])
        self.assertNotIn("To restore it:", proc.stdout)

        backup_path = Path(
            self._extract_prefixed_line(proc.stdout, "Preserved existing ws-ckpt path at: ")
        )
        self.assertTrue(backup_path.is_dir())
        self.assertFalse(backup_path.is_symlink())
        self.assertEqual(
            (backup_path / "local-settings.json").read_text(encoding="utf-8"),
            '{"retention": 14, "custom": true}\n',
        )
        self.assertEqual(
            (backup_path / "stale.py").read_text(encoding="utf-8"),
            "# stale copy\n",
        )
        self.assertEqual(
            (backup_path / "nested/note.txt").read_text(encoding="utf-8"),
            "keep me\n",
        )
        self.assertTrue((self.plugin_src / "plugin.yaml").is_file())
        self.assertTrue((self.plugin_src / "__init__.py").is_file())

    def test_install_backup_uses_unique_slot_without_overwriting_existing_entries(self):
        stub_bin = self.root / "date-stub-bin"
        stub_bin.mkdir()
        date_stub = stub_bin / "date"
        date_stub.write_text("#!/bin/sh\necho 20261213-054500\n", encoding="utf-8")
        date_stub.chmod(0o755)

        # Pre-populate colliding directory, regular file, and dangling symlink slots.
        slot0 = self.backup_root / "ws-ckpt.backup.20261213-054500"
        slot0.mkdir(parents=True)
        (slot0 / "sentinel.txt").write_text("do not overwrite\n", encoding="utf-8")
        slot1 = self.backup_root / "ws-ckpt.backup.20261213-054500.1"
        slot1.write_text("existing file\n", encoding="utf-8")
        slot2 = self.backup_root / "ws-ckpt.backup.20261213-054500.2"
        slot2.symlink_to(self.root / "missing-target")

        self.plugin_dst.mkdir(parents=True)
        (self.plugin_dst / "local-settings.json").write_text('{"v": 2}\n', encoding="utf-8")

        proc = self.run_install(prepend_bin=stub_bin)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.plugin_dst.is_symlink())
        self.assertEqual(self.plugin_dst.resolve(), self.plugin_src.resolve())

        expected_backup = self.backup_root / "ws-ckpt.backup.20261213-054500.3" / "ws-ckpt"
        reported_backup = Path(
            self._extract_prefixed_line(proc.stdout, "Preserved existing ws-ckpt path at: ")
        )
        self.assertEqual(reported_backup, expected_backup)
        self.assertEqual(
            (expected_backup / "local-settings.json").read_text(encoding="utf-8"),
            '{"v": 2}\n',
        )
        self.assertEqual((slot0 / "sentinel.txt").read_text(encoding="utf-8"), "do not overwrite\n")
        self.assertEqual(slot1.read_text(encoding="utf-8"), "existing file\n")
        self.assertTrue(slot2.is_symlink())

    def test_install_restores_existing_real_directory_when_ln_fails(self):
        self.plugin_dst.mkdir(parents=True)
        (self.plugin_dst / "local-settings.json").write_text(
            '{"keep": "on-failure"}\n', encoding="utf-8"
        )
        (self.plugin_dst / "plugin.yaml").write_text("name: custom\n", encoding="utf-8")

        fail_bin = self.root / "fail-ln-bin"
        fail_bin.mkdir()
        ln_stub = fail_bin / "ln"
        ln_stub.write_text("#!/bin/sh\nexit 73\n", encoding="utf-8")
        ln_stub.chmod(0o755)

        proc = self.run_install(prepend_bin=fail_bin)
        self.assertEqual(proc.returncode, 73, proc.stdout + proc.stderr)
        self.assertIn("restored", proc.stderr)
        self.assertTrue(self.plugin_dst.is_dir())
        self.assertFalse(self.plugin_dst.is_symlink())
        self.assertEqual(
            (self.plugin_dst / "local-settings.json").read_text(encoding="utf-8"),
            '{"keep": "on-failure"}\n',
        )
        self.assertEqual(
            (self.plugin_dst / "plugin.yaml").read_text(encoding="utf-8"),
            "name: custom\n",
        )
        self.assertFalse(self.backup_root.exists())

    def test_install_restores_real_directory_when_ln_leaves_partial_symlink_and_fails(self):
        self.plugin_dst.mkdir(parents=True)
        (self.plugin_dst / "local-settings.json").write_text('{"partial": true}\n', encoding="utf-8")
        # Pre-existing older backup in plugins-backups must also survive rollback cleanup.
        older_backup = self.backup_root / "ws-ckpt.backup.20260101-000000" / "ws-ckpt"
        older_backup.mkdir(parents=True)
        (older_backup / "older.txt").write_text("older backup\n", encoding="utf-8")

        real_ln = shutil.which("ln")
        self.assertIsNotNone(real_ln)
        fail_bin = self.root / "partial-ln-bin"
        fail_bin.mkdir()
        ln_stub = fail_bin / "ln"
        ln_stub.write_text(
            f'#!/bin/sh\n"{real_ln}" -s /nonexistent-partial-target "$3"\nexit 73\n',
            encoding="utf-8",
        )
        ln_stub.chmod(0o755)

        proc = self.run_install(prepend_bin=fail_bin)
        self.assertEqual(proc.returncode, 73, proc.stdout + proc.stderr)
        self.assertTrue(self.plugin_dst.is_dir())
        self.assertFalse(self.plugin_dst.is_symlink())
        self.assertEqual(
            (self.plugin_dst / "local-settings.json").read_text(encoding="utf-8"),
            '{"partial": true}\n',
        )
        self.assertEqual(
            [p.name for p in self.backup_root.iterdir()],
            ["ws-ckpt.backup.20260101-000000"],
        )
        self.assertEqual((older_backup / "older.txt").read_text(encoding="utf-8"), "older backup\n")

    def test_install_preserves_and_rolls_back_existing_regular_file_at_dst(self):
        self.plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        self.plugin_dst.write_text("custom file content\n", encoding="utf-8")

        fail_bin = self.root / "fail-ln-file-bin"
        fail_bin.mkdir()
        ln_stub = fail_bin / "ln"
        ln_stub.write_text("#!/bin/sh\nexit 73\n", encoding="utf-8")
        ln_stub.chmod(0o755)

        failed = self.run_install(prepend_bin=fail_bin)
        self.assertEqual(failed.returncode, 73, failed.stdout + failed.stderr)
        self.assertTrue(self.plugin_dst.is_file())
        self.assertFalse(self.plugin_dst.is_symlink())
        self.assertEqual(self.plugin_dst.read_text(encoding="utf-8"), "custom file content\n")
        self.assertFalse(self.backup_root.exists())

        succeeded = self.run_install()
        self.assertEqual(succeeded.returncode, 0, succeeded.stderr)
        self.assertTrue(self.plugin_dst.is_symlink())
        self.assertEqual(self.plugin_dst.resolve(), self.plugin_src.resolve())
        backup_path = Path(
            self._extract_prefixed_line(succeeded.stdout, "Preserved existing ws-ckpt path at: ")
        )
        self.assertTrue(backup_path.is_file())
        self.assertEqual(backup_path.read_text(encoding="utf-8"), "custom file content\n")

    def test_install_reports_backup_path_before_ln_on_sigterm(self):
        self.plugin_dst.mkdir(parents=True)
        (self.plugin_dst / "local-settings.json").write_text(
            '{"sigterm": true}\n', encoding="utf-8"
        )

        marker = self.root / "ln-started"
        slow_bin = self.root / "slow-ln-bin"
        slow_bin.mkdir()
        ln_stub = slow_bin / "ln"
        ln_stub.write_text(
            f'#!/bin/sh\nexec >/dev/null 2>&1\ntouch "{marker}"\nexec sleep 30\n',
            encoding="utf-8",
        )
        ln_stub.chmod(0o755)

        env = self._base_env(include_hermes_bin=False, prepend_bin=slow_bin)
        proc = subprocess.Popen(
            ["bash", str(SCRIPTS / "install-hermes.sh")],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists(), "ln stub never started")
            proc.send_signal(signal.SIGTERM)
            stdout, _ = proc.communicate(timeout=10)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        self.assertNotEqual(proc.returncode, 0)
        backup_path = Path(
            self._extract_prefixed_line(stdout, "Preserved existing ws-ckpt path at: ")
        )
        self.assertNotIn("To restore it:", stdout)
        self.assertTrue(backup_path.is_dir())
        self.assertEqual(
            (backup_path / "local-settings.json").read_text(encoding="utf-8"),
            '{"sigterm": true}\n',
        )

    def test_install_prints_backup_path_before_mv_for_immediate_sigterm(self):
        self.plugin_dst.mkdir(parents=True)
        (self.plugin_dst / "local-settings.json").write_text(
            '{"mv_sigterm": true}\n', encoding="utf-8"
        )

        real_mv = shutil.which("mv")
        self.assertIsNotNone(real_mv)
        stub_bin = self.root / "mv-sigterm-bin"
        stub_bin.mkdir()
        mv_stub = stub_bin / "mv"
        mv_stub.write_text(
            f'#!/bin/sh\n"{real_mv}" "$@" || exit $?\nkill -TERM "$PPID"\nexit 0\n',
            encoding="utf-8",
        )
        mv_stub.chmod(0o755)

        proc = self.run_install(prepend_bin=stub_bin)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(self.plugin_dst.exists())
        backup_path = Path(
            self._extract_prefixed_line(proc.stdout, "Backing up existing ws-ckpt path to: ")
        )
        self.assertTrue(backup_path.is_dir())
        self.assertEqual(
            (backup_path / "local-settings.json").read_text(encoding="utf-8"),
            '{"mv_sigterm": true}\n',
        )

    def test_install_cleans_up_new_backup_root_when_backup_slot_reservation_fails(self):
        self.plugin_dst.mkdir(parents=True)
        (self.plugin_dst / "local-settings.json").write_text('{"enospc": true}\n', encoding="utf-8")

        real_mkdir = shutil.which("mkdir")
        self.assertIsNotNone(real_mkdir)
        stub_bin = self.root / "enospc-mkdir-bin"
        stub_bin.mkdir()
        mkdir_stub = stub_bin / "mkdir"
        mkdir_stub.write_text(
            f'#!/bin/sh\n'
            f'for arg in "$@"; do\n'
            f'    case "$arg" in\n'
            f'        *ws-ckpt.backup.*)\n'
            f'            echo "mkdir: cannot create directory: No space left on device" >&2\n'
            f'            exit 28\n'
            f'            ;;\n'
            f'    esac\n'
            f'done\n'
            f'exec "{real_mkdir}" "$@"\n',
            encoding="utf-8",
        )
        mkdir_stub.chmod(0o755)

        # 1. Newly created empty plugins-backups is removed on slot failure.
        proc = self.run_install(prepend_bin=stub_bin)
        self.assertEqual(proc.returncode, 28, proc.stdout + proc.stderr)
        self.assertFalse(self.backup_root.exists())
        self.assertTrue(self.plugin_dst.is_dir())
        self.assertEqual(
            (self.plugin_dst / "local-settings.json").read_text(encoding="utf-8"),
            '{"enospc": true}\n',
        )

        # 2. Pre-existing plugins-backups directory is preserved on slot failure.
        self.backup_root.mkdir(parents=True)
        proc2 = self.run_install(prepend_bin=stub_bin)
        self.assertEqual(proc2.returncode, 28, proc2.stdout + proc2.stderr)
        self.assertTrue(self.backup_root.is_dir())
        self.assertTrue(self.plugin_dst.is_dir())

    def test_install_backs_up_existing_symlink_to_different_target_and_rolls_back(self):
        custom_plugin = self.root / "custom-plugin"
        custom_plugin.mkdir()
        (custom_plugin / "marker.txt").write_text("custom target\n", encoding="utf-8")
        self.plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        self.plugin_dst.symlink_to(custom_plugin, target_is_directory=True)

        # Dry-run previews moving the existing symlink without mutating.
        dry = self.run_install(dry_run=True)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn(f"DRY-RUN: mv {self.plugin_dst} ", dry.stdout)
        self.assertEqual(Path(os.readlink(self.plugin_dst)), custom_plugin)
        self.assertFalse(self.backup_root.exists())

        # Rollback on ln failure restores the original symlink target intact.
        fail_bin = self.root / "fail-ln-symlink-bin"
        fail_bin.mkdir()
        ln_stub = fail_bin / "ln"
        ln_stub.write_text("#!/bin/sh\nexit 73\n", encoding="utf-8")
        ln_stub.chmod(0o755)
        failed = self.run_install(prepend_bin=fail_bin)
        self.assertEqual(failed.returncode, 73, failed.stdout + failed.stderr)
        self.assertTrue(self.plugin_dst.is_symlink())
        self.assertEqual(Path(os.readlink(self.plugin_dst)), custom_plugin)
        self.assertFalse(self.backup_root.exists())

        # Successful install preserves the old symlink itself in backup without moving its target.
        proc = self.run_install()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.plugin_dst.is_symlink())
        self.assertEqual(self.plugin_dst.resolve(), self.plugin_src.resolve())
        backup_path = Path(
            self._extract_prefixed_line(proc.stdout, "Preserved existing ws-ckpt path at: ")
        )
        self.assertTrue(backup_path.is_symlink())
        self.assertEqual(Path(os.readlink(backup_path)), custom_plugin)
        self.assertEqual((custom_plugin / "marker.txt").read_text(encoding="utf-8"), "custom target\n")

    def test_install_reuses_existing_symlink_pointing_to_same_source_without_backup(self):
        first = self.run_install()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue(self.plugin_dst.is_symlink())
        self.assertEqual(self.plugin_dst.resolve(), self.plugin_src.resolve())

        dry = self.run_install(dry_run=True)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertNotIn("DRY-RUN: mv ", dry.stdout)
        self.assertNotIn("DRY-RUN: ln ", dry.stdout)
        self.assertFalse(self.backup_root.exists())

        second = self.run_install()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("already in place", second.stdout)
        self.assertTrue(self.plugin_dst.is_symlink())
        self.assertEqual(self.plugin_dst.resolve(), self.plugin_src.resolve())
        self.assertFalse(self.backup_root.exists())

    def test_install_resolves_relative_plugin_source_to_absolute_symlink(self):
        # 1. Relative ANOLISA_TARGET_DIR
        with self.subTest(source="ANOLISA_TARGET_DIR"):
            proc = self.run_install(
                cwd=self.root,
                extra_env={"ANOLISA_TARGET_DIR": "payload", "ANOLISA_PROJECT_ROOT": ""},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(self.plugin_dst.is_symlink())
            self.assertTrue(Path(os.readlink(self.plugin_dst)).is_absolute())
            self.assertTrue((self.plugin_dst / "plugin.yaml").is_file())
            self.assertEqual(self.plugin_dst.resolve(), self.plugin_src.resolve())
            detect = self.run_detect()
            self.assertEqual(detect.returncode, 0, detect.stdout + detect.stderr)

        # 2. Relative ANOLISA_PROJECT_ROOT
        with self.subTest(source="ANOLISA_PROJECT_ROOT"):
            self.plugin_dst.unlink()
            project_root = self.root / "project"
            project_plugin = project_root / "src/ws-ckpt/src/plugins/hermes"
            project_plugin.mkdir(parents=True)
            (project_plugin / "plugin.yaml").write_text("name: ws-ckpt\n", encoding="utf-8")
            (project_plugin / "__init__.py").write_text("# project plugin\n", encoding="utf-8")

            proc = self.run_install(
                cwd=self.root,
                extra_env={"ANOLISA_TARGET_DIR": "", "ANOLISA_PROJECT_ROOT": "project"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(self.plugin_dst.is_symlink())
            self.assertTrue(Path(os.readlink(self.plugin_dst)).is_absolute())
            self.assertTrue((self.plugin_dst / "plugin.yaml").is_file())
            self.assertEqual(self.plugin_dst.resolve(), project_plugin.resolve())
            detect = self.run_detect(
                extra_env={"ANOLISA_TARGET_DIR": "", "ANOLISA_PROJECT_ROOT": str(project_root)}
            )
            self.assertEqual(detect.returncode, 0, detect.stdout + detect.stderr)

    def test_install_preserves_logical_symlink_alias_across_release_switch(self):
        for mode in ("absolute", "relative_with_cdpath"):
            with self.subTest(mode=mode):
                if self.plugin_dst.is_symlink() or self.plugin_dst.is_file():
                    self.plugin_dst.unlink()
                releases = self.root / f"releases-{mode}"
                v1_root = releases / "v1"
                v2_root = releases / "v2"
                for root_dir, ver in ((v1_root, "1.0.0"), (v2_root, "2.0.0")):
                    p = root_dir / "share/anolisa/plugins/ws-ckpt/hermes"
                    p.mkdir(parents=True)
                    (p / "plugin.yaml").write_text(
                        f"name: ws-ckpt\nversion: {ver}\n", encoding="utf-8"
                    )
                    (p / "__init__.py").write_text(f"# v{ver}\n", encoding="utf-8")

                current = releases / "current"
                current.symlink_to(v1_root, target_is_directory=True)
                expected_link = current / "share/anolisa/plugins/ws-ckpt/hermes"

                decoy_root = self.root / f"cdpath-decoy-{mode}"
                decoy_plugin = decoy_root / "current/share/anolisa/plugins/ws-ckpt/hermes"
                decoy_plugin.mkdir(parents=True)
                (decoy_plugin / "plugin.yaml").write_text(
                    "name: ws-ckpt\nversion: decoy\n", encoding="utf-8"
                )
                (decoy_plugin / "__init__.py").write_text("# decoy\n", encoding="utf-8")

                if mode == "absolute":
                    install_kwargs = {
                        "extra_env": {
                            "ANOLISA_TARGET_DIR": str(current),
                            "ANOLISA_PROJECT_ROOT": "",
                            "CDPATH": str(decoy_root),
                        }
                    }
                else:
                    install_kwargs = {
                        "cwd": releases,
                        "extra_env": {
                            "ANOLISA_TARGET_DIR": "current",
                            "ANOLISA_PROJECT_ROOT": "",
                            "CDPATH": str(decoy_root),
                        },
                    }

                dry = self.run_install(dry_run=True, **install_kwargs)
                self.assertEqual(dry.returncode, 0, dry.stderr)
                self.assertIn(
                    f"DRY-RUN: ln -sfn {expected_link} {self.plugin_dst}",
                    dry.stdout,
                )

                proc = self.run_install(**install_kwargs)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue(self.plugin_dst.is_symlink())
                self.assertEqual(Path(os.readlink(self.plugin_dst)), expected_link)
                self.assertIn(
                    "version: 1.0.0",
                    (self.plugin_dst / "plugin.yaml").read_text(encoding="utf-8"),
                )

                # Flip `current` from v1 to v2 and delete v1: plugin must follow v2 and stay ready.
                current.unlink()
                current.symlink_to(v2_root, target_is_directory=True)
                shutil.rmtree(v1_root)
                self.assertIn(
                    "version: 2.0.0",
                    (self.plugin_dst / "plugin.yaml").read_text(encoding="utf-8"),
                )
                detect = self.run_detect(
                    extra_env={"ANOLISA_TARGET_DIR": str(current), "ANOLISA_PROJECT_ROOT": ""}
                )
                self.assertEqual(detect.returncode, 0, detect.stdout + detect.stderr)
                self.assertIn("hermes: ready", detect.stdout)

                # Re-installing via `current` reuses the symlink cleanly without creating a backup.
                reinstall = self.run_install(**install_kwargs)
                self.assertEqual(reinstall.returncode, 0, reinstall.stderr)
                self.assertIn("already in place", reinstall.stdout)
                self.assertFalse(self.backup_root.exists())

    def test_install_dry_run_reports_backup_plan_without_mutating(self):
        self.plugin_dst.mkdir(parents=True)
        settings_file = self.plugin_dst / "local-settings.json"
        settings_file.write_text('{"dry": true}\n', encoding="utf-8")

        stub_bin = self.root / "dry-run-date-bin"
        stub_bin.mkdir()
        date_stub = stub_bin / "date"
        date_stub.write_text("#!/bin/sh\necho 20261213-054500\n", encoding="utf-8")
        date_stub.chmod(0o755)

        proc = self.run_install(dry_run=True, prepend_bin=stub_bin)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        expected_slot = self.backup_root / "ws-ckpt.backup.20261213-054500"
        expected_backup = expected_slot / "ws-ckpt"
        self.assertNotIn("rm -rf", proc.stdout)
        self.assertNotIn("To restore it:", proc.stdout)
        self.assertIn(f"DRY-RUN: mkdir -p {expected_slot}", proc.stdout)
        self.assertIn(f"DRY-RUN: mv {self.plugin_dst} {expected_backup}", proc.stdout)
        self.assertIn(f"DRY-RUN: ln -sfn {self.plugin_src} {self.plugin_dst}", proc.stdout)
        self.assertIn(
            f"DRY-RUN: preserve existing ws-ckpt path at {expected_backup}",
            proc.stdout,
        )
        self.assertFalse(self.plugin_dst.is_symlink())
        self.assertTrue(settings_file.is_file())
        self.assertEqual(settings_file.read_text(encoding="utf-8"), '{"dry": true}\n')
        self.assertFalse(self.backup_root.exists())

        # If the first timestamped slot already exists, dry-run reports the next free slot.
        expected_slot.mkdir(parents=True)
        proc2 = self.run_install(dry_run=True, prepend_bin=stub_bin)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        next_slot = self.backup_root / "ws-ckpt.backup.20261213-054500.1"
        self.assertIn(f"DRY-RUN: mv {self.plugin_dst} {next_slot / 'ws-ckpt'}", proc2.stdout)
        self.assertFalse(next_slot.exists())

    def test_install_replaces_existing_dangling_symlink(self):
        broken_target = self.root / "removed-target"
        self.plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        self.plugin_dst.symlink_to(broken_target)

        proc = self.run_install()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.plugin_dst.is_symlink())
        self.assertEqual(self.plugin_dst.resolve(), self.plugin_src.resolve())
        backup_path = Path(
            self._extract_prefixed_line(proc.stdout, "Preserved existing ws-ckpt path at: ")
        )
        self.assertTrue(backup_path.is_symlink())
        self.assertEqual(Path(os.readlink(backup_path)), broken_target)

    def test_install_preserves_source_when_dst_is_same_physical_directory(self):
        self.plugin_dst.mkdir(parents=True)
        (self.plugin_dst / "plugin.yaml").write_text("name: ws-ckpt\n", encoding="utf-8")
        (self.plugin_dst / "__init__.py").write_text("# in-place\n", encoding="utf-8")
        alias_payload = self.root / "alias-payload"
        alias_src = alias_payload / "share/anolisa/plugins/ws-ckpt/hermes"
        alias_src.parent.mkdir(parents=True)
        alias_src.symlink_to(self.plugin_dst, target_is_directory=True)

        dry = self.run_install(dry_run=True, extra_env={"ANOLISA_TARGET_DIR": str(alias_payload)})
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertNotIn("DRY-RUN: mv ", dry.stdout)
        self.assertNotIn("DRY-RUN: ln ", dry.stdout)
        self.assertFalse(self.backup_root.exists())

        proc = self.run_install(extra_env={"ANOLISA_TARGET_DIR": str(alias_payload)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.plugin_dst / "plugin.yaml").is_file())
        self.assertTrue((self.plugin_dst / "__init__.py").is_file())
        self.assertFalse((self.plugin_dst / "hermes").exists())
        self.assertFalse(self.backup_root.exists())

    def test_install_refuses_when_plugin_src_is_inside_plugin_dst(self):
        nested_payload = self.plugin_dst / "nested-payload"
        nested_src = nested_payload / "share/anolisa/plugins/ws-ckpt/hermes"
        nested_src.mkdir(parents=True)
        (nested_src / "plugin.yaml").write_text("name: ws-ckpt\n", encoding="utf-8")
        (nested_src / "__init__.py").write_text("# nested\n", encoding="utf-8")

        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                proc = self.run_install(
                    dry_run=dry_run,
                    extra_env={"ANOLISA_TARGET_DIR": str(nested_payload)},
                )
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertIn("inside", proc.stderr)
                self.assertTrue((nested_src / "plugin.yaml").is_file())
                self.assertTrue((nested_src / "__init__.py").is_file())
                self.assertFalse(self.backup_root.exists())

    # ------------------------------------------------------------------
    # detect-hermes.sh
    # ------------------------------------------------------------------

    def test_detect_rejects_dangling_plugin_symlink(self):
        self.plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        self.plugin_dst.symlink_to(self.root / "deleted-plugin-target")

        proc = self.run_detect()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("broken symlink", proc.stdout)
        self.assertNotIn("hermes: ready", proc.stdout)

    def test_detect_rejects_empty_and_incomplete_plugin_directories(self):
        cases = {
            "empty": [],
            "missing_init": ["plugin.yaml"],
            "missing_manifest": ["__init__.py"],
            "nested_symlink_bug": ["nested"],
        }
        for name, contents in cases.items():
            with self.subTest(case=name):
                if self.plugin_dst.is_symlink() or self.plugin_dst.is_file():
                    self.plugin_dst.unlink()
                elif self.plugin_dst.is_dir():
                    for p in sorted(self.plugin_dst.rglob("*"), reverse=True):
                        if p.is_symlink() or p.is_file():
                            p.unlink()
                        else:
                            p.rmdir()
                    self.plugin_dst.rmdir()
                self.plugin_dst.mkdir(parents=True)
                for item in contents:
                    if item == "nested":
                        (self.plugin_dst / "hermes").symlink_to(
                            self.plugin_src, target_is_directory=True
                        )
                    else:
                        (self.plugin_dst / item).write_text("stub\n", encoding="utf-8")

                proc = self.run_detect()
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("incomplete", proc.stdout)
                self.assertNotIn("hermes: ready", proc.stdout)

    def test_detect_rejects_symlink_to_regular_file(self):
        regular = self.root / "not-a-directory"
        regular.write_text("file\n", encoding="utf-8")
        self.plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        self.plugin_dst.symlink_to(regular)

        proc = self.run_detect()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("incomplete", proc.stdout)
        self.assertNotIn("hermes: ready", proc.stdout)

    def test_detect_accepts_valid_plugin_symlink_and_directory(self):
        # 1. Valid symlink to valid plugin directory
        self.plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        self.plugin_dst.symlink_to(self.plugin_src, target_is_directory=True)
        proc = self.run_detect()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("installed", proc.stdout)
        self.assertIn("hermes: ready", proc.stdout)

        # 2. Valid copied real directory containing both required plugin files
        self.plugin_dst.unlink()
        self.plugin_dst.mkdir(parents=True)
        (self.plugin_dst / "plugin.yaml").write_text("name: ws-ckpt\n", encoding="utf-8")
        (self.plugin_dst / "__init__.py").write_text("# entry\n", encoding="utf-8")
        proc = self.run_detect()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("installed", proc.stdout)
        self.assertIn("hermes: ready", proc.stdout)

    def test_detect_and_install_reject_directory_as_hermes_cli(self):
        hermes_dir = self.root / "hermes-is-a-directory"
        hermes_dir.mkdir()
        hermes_dir.chmod(0o755)

        # 1. Explicit HERMES_BIN pointing to an executable directory
        detect_env = self.run_detect(extra_env={"HERMES_BIN": str(hermes_dir)})
        self.assertEqual(detect_env.returncode, 2, detect_env.stdout + detect_env.stderr)
        self.assertIn("hermes CLI", detect_env.stdout)
        self.assertIn("missing", detect_env.stdout)
        self.assertNotIn(f"present ({hermes_dir})", detect_env.stdout)

        install_dry = self.run_install(dry_run=True, extra_env={"HERMES_BIN": str(hermes_dir)})
        self.assertEqual(install_dry.returncode, 0, install_dry.stderr)
        self.assertIn("hermes CLI not found", install_dry.stdout)
        self.assertNotIn("plugins enable ws-ckpt", install_dry.stdout)

        install_live = self.run_install(extra_env={"HERMES_BIN": str(hermes_dir)})
        self.assertEqual(install_live.returncode, 0, install_live.stderr)
        self.assertIn("hermes CLI not found", install_live.stdout)

        # 2. Directory named `hermes` in a higher-priority PATH entry must be skipped
        #    in favor of a controlled lower-priority executable stub (both ahead of
        #    /usr/local/bin so host-installed CLIs cannot affect this test).
        home_local_dir = self.root / "empty-user-home/.local/bin/hermes"
        home_local_dir.mkdir(parents=True)
        home_local_dir.chmod(0o755)
        hermes_home_bin = self.home / "bin/hermes"
        hermes_home_bin.parent.mkdir(parents=True, exist_ok=True)
        hermes_home_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        hermes_home_bin.chmod(0o755)

        detect_path = self.run_detect(include_hermes_bin=False)
        self.assertNotEqual(detect_path.returncode, 2, detect_path.stdout + detect_path.stderr)
        self.assertIn(f"present ({hermes_home_bin})", detect_path.stdout)
        self.assertNotIn(f"present ({home_local_dir})", detect_path.stdout)

        fake_path_dir = self.root / "dir-on-path-bin"
        (fake_path_dir / "hermes").mkdir(parents=True)
        (fake_path_dir / "hermes").chmod(0o755)
        controlled_path = os.pathsep.join(
            [str(fake_path_dir), str(hermes_home_bin.parent), "/usr/bin", "/bin"]
        )
        install_path = self.run_install(
            dry_run=True,
            extra_env={"HERMES_BIN": "", "PATH": controlled_path},
        )
        self.assertEqual(install_path.returncode, 0, install_path.stderr)
        self.assertIn(f"{hermes_home_bin} plugins enable ws-ckpt", install_path.stdout)
        self.assertNotIn(f"{fake_path_dir / 'hermes'} plugins enable", install_path.stdout)

    def test_detect_requires_plugin_despite_skill_fallback_when_plugin_resource_present(self):
        self.skill_dst.mkdir(parents=True)
        (self.skill_dst / "SKILL.md").write_text("# skill\n", encoding="utf-8")

        # 1. Plugin missing while plugin resource is available -> not installed (exit 1)
        with self.subTest(plugin_state="missing"):
            proc = self.run_detect()
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("missing", proc.stdout)
            self.assertIn("skill fallback", proc.stdout)
            self.assertNotIn("hermes: ready", proc.stdout)

        # 2. Broken plugin symlink while plugin resource is available -> not installed (exit 1)
        with self.subTest(plugin_state="broken_symlink"):
            self.plugin_dst.parent.mkdir(parents=True, exist_ok=True)
            self.plugin_dst.symlink_to(self.root / "deleted-plugin-target")
            proc = self.run_detect()
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("broken symlink", proc.stdout)
            self.assertIn("skill fallback", proc.stdout)
            self.assertNotIn("hermes: ready", proc.stdout)

        # 3. Incomplete plugin directory while plugin resource is available -> not installed (exit 1)
        with self.subTest(plugin_state="incomplete"):
            self.plugin_dst.unlink()
            self.plugin_dst.mkdir(parents=True)
            proc = self.run_detect()
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("incomplete", proc.stdout)
            self.assertNotIn("hermes: ready", proc.stdout)

        # Re-running install repairs the plugin so detect reports ready.
        repaired = self.run_install()
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        after = self.run_detect()
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        self.assertIn("hermes: ready", after.stdout)

    def test_detect_allows_skill_fallback_when_only_skill_resource_is_available(self):
        system_plugin_paths = (
            Path("/usr/share/anolisa/plugins/ws-ckpt/hermes"),
            Path("/usr/local/share/anolisa/plugins/ws-ckpt/hermes"),
            Path("/usr/local/libexec/ws-ckpt/plugins/hermes"),
            Path("/usr/libexec/ws-ckpt/plugins/hermes"),
        )
        if any(
            (p / "plugin.yaml").is_file() and (p / "__init__.py").is_file()
            for p in system_plugin_paths
        ):
            self.skipTest("host has system-installed Hermes plugin resources")

        skill_only_payload = self.root / "skill-only-payload"
        skill_src = skill_only_payload / "share/anolisa/skills/ws-ckpt"
        skill_src.mkdir(parents=True)
        (skill_src / "SKILL.md").write_text("# skill resource\n", encoding="utf-8")

        self.skill_dst.mkdir(parents=True)
        (self.skill_dst / "SKILL.md").write_text("# installed skill\n", encoding="utf-8")

        extra = {"ANOLISA_TARGET_DIR": str(skill_only_payload), "ANOLISA_PROJECT_ROOT": ""}
        with self.subTest(plugin_state="missing"):
            proc = self.run_detect(extra_env=extra)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("skill fallback", proc.stdout)
            self.assertIn("hermes: ready", proc.stdout)

        with self.subTest(plugin_state="broken_symlink"):
            self.plugin_dst.parent.mkdir(parents=True, exist_ok=True)
            self.plugin_dst.symlink_to(self.root / "deleted-plugin-target")
            proc = self.run_detect(extra_env=extra)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("broken symlink", proc.stdout)
            self.assertIn("skill fallback", proc.stdout)
            self.assertIn("hermes: ready", proc.stdout)

    def test_install_recovers_stale_directory_so_detect_passes(self):
        self.plugin_dst.mkdir(parents=True)
        (self.plugin_dst / "old.txt").write_text("stale\n", encoding="utf-8")

        before = self.run_detect()
        self.assertEqual(before.returncode, 1, before.stdout + before.stderr)

        install = self.run_install()
        self.assertEqual(install.returncode, 0, install.stderr)
        backup_path = Path(
            self._extract_prefixed_line(install.stdout, "Preserved existing ws-ckpt path at: ")
        )
        self.assertEqual((backup_path / "old.txt").read_text(encoding="utf-8"), "stale\n")

        after = self.run_detect()
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        self.assertIn("hermes: ready", after.stdout)


if __name__ == "__main__":
    unittest.main()
