#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check the documented reopen hook without contacting the host service manager."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "system-admin/alinux-admin/SKILL.md"
LOGROTATE = shutil.which("logrotate") or shutil.which(
    "logrotate", path="/usr/sbin:/sbin"
)


@unittest.skipUnless(os.name == "posix", "requires a POSIX shell")
class LogrotateDocsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.calls = self.root / "reloads"
        stub = self.root / "systemctl"
        stub.write_text(
            """#!/bin/sh
case "$1:$3" in
    show:ActiveState) echo "$STATE"; exit "$QUERY_RC" ;;
    show:LoadState) echo "$LOAD"; exit "${LOAD_RC:-0}" ;;
    reload:*)
        echo "$2" >> "$CALLS"
        if [ -n "$CURRENT" ]; then test -f "$CURRENT" || exit 13; fi
        if [ "$RELOAD_RC" != 0 ]; then echo 'reload failed' >&2; fi
        exit "$RELOAD_RC" ;;
    *) exit 99 ;;
esac
""",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        self.env = {
            "PATH": str(self.root),
            "CALLS": str(self.calls),
            "STATE": "active",
            "LOAD": "loaded",
            "QUERY_RC": "0",
            "RELOAD_RC": "0",
        }
        text = SKILL.read_text(encoding="utf-8")
        block = text.split("# /etc/logrotate.d/myapp", 1)[1].split("```", 1)[0]
        self.rule = block.split("\n", 1)[1]

    def test_log_inspection_does_not_rotate_or_remove_logs(self) -> None:
        for guide, heading in (
            (SKILL, "管理磁盘空间"),
            (SKILL.parent / "references/filesystem-management.md", "清理磁盘空间"),
        ):
            with self.subTest(guide=guide.name):
                section = guide.read_text(encoding="utf-8").split(
                    f"### {heading}\n", 1
                )[1]
                blocks = re.findall(
                    r"```bash\n(.*?)```", section.split("\n### ", 1)[0], re.DOTALL
                )
                checks = "\n".join(
                    s for s in blocks if "journalctl " in s or "logrotate " in s
                )
                self.assertIn("journalctl --disk-usage", checks)
                self.assertIn("logrotate --debug", checks)
                self.assertNotRegex(
                    checks, r"--vacuum-|\btruncate\b|logrotate\s+(?:-f|--force)\b"
                )

    def test_hook_handles_service_states_and_errors(self) -> None:
        hook = self.rule.split("postrotate\n", 1)[1].split("endscript", 1)[0]
        for options, ok, reload_expected in (
            ({}, True, True),
            ({"RELOAD_RC": "42"}, False, True),
            ({"STATE": "inactive"}, True, False),
            ({"STATE": "inactive", "LOAD_RC": "1"}, False, False),
            ({"STATE": "inactive", "LOAD": "not-found"}, False, False),
            ({"STATE": "failed"}, False, False),
            ({"QUERY_RC": "1"}, False, False),
        ):
            with self.subTest(options=options):
                self.calls.unlink(missing_ok=True)
                result = subprocess.run(
                    ["/bin/sh", "-c", hook],
                    env={**self.env, **options},
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(result.returncode == 0, ok)
                self.assertEqual(self.calls.exists(), reload_expected)

    @unittest.skipUnless(LOGROTATE, "logrotate not available")
    def test_new_files_exist_before_shared_reload_and_errors_are_visible(self) -> None:
        log = self.root / "first.log"
        other = self.root / "second.log"
        log.write_bytes(b"old\n")
        log.chmod(0o600)
        other.write_bytes(b"second\n")
        other.chmod(0o640)
        config = self.root / "config"
        rule = self.rule.replace("/var/log/myapp/*.log", f'"{self.root}/*.log"')
        self.assertNotIn("/var/log/", rule)
        config.write_text(rule, encoding="utf-8")
        cmd = [LOGROTATE, "--state", self.root / "state", "--force", config]
        env = {**self.env, "CURRENT": str(log), "RELOAD_RC": "42"}
        result = subprocess.run(
            cmd, env=env, capture_output=True, text=True, timeout=10, check=False
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reload failed", result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["myapp.service"])
        for item, mode in ((log, 0o600), (other, 0o640)):
            self.assertEqual(item.read_bytes(), b"")
            self.assertEqual(item.stat().st_mode & 0o777, mode)
        self.assertEqual((self.root / "first.log.1").read_bytes(), b"old\n")
        self.assertEqual((self.root / "second.log.1").read_bytes(), b"second\n")


if __name__ == "__main__":
    unittest.main()
