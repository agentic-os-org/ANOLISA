#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Reject an initramfs command that has no executable words."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_alinux_admin_mdadm_config import run_mdadm_config  # noqa: E402

REFERENCE = (
    Path(__file__).resolve().parents[1]
    / "system-admin"
    / "alinux-admin"
    / "references"
    / "mdadm-initramfs-command.md"
)


class MdadmInitramfsCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash") or "bash"

    def test_dry_run_rejects_blank_initramfs_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for value in ("   ", "\t", " \t \n "):
                with self.subTest(value=value):
                    proc, mdadm_calls, dracut_calls, sudo_calls = run_mdadm_config(
                        root,
                        self.bash,
                        "--dry-run",
                        extra_env={"MDADM_INITRAMFS_CMD": value},
                    )
                    self.assertEqual(proc.returncode, 1)
                    self.assertIn("Empty initramfs command", proc.stderr)
                    self.assertEqual(proc.stdout, "")
                    self.assertEqual(mdadm_calls, [])
                    self.assertEqual(dracut_calls, [])
                    self.assertEqual(sudo_calls, [])

    def test_dry_run_prints_the_default_initramfs_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, _, _, _ = run_mdadm_config(root, self.bash, "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("dracut -f", proc.stdout)

    def test_reference_documents_the_validation(self) -> None:
        if not REFERENCE.is_file():
            self.skipTest(f"missing reference: {REFERENCE}")
        text = REFERENCE.read_text(encoding="utf-8")
        self.assertIn("MDADM_INITRAMFS_CMD", text)
        self.assertIn("Empty initramfs command", text)


if __name__ == "__main__":
    unittest.main()
