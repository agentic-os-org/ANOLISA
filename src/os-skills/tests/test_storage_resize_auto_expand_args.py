# SPDX-License-Identifier: Apache-2.0
"""Regression tests for auto-expand-disk.sh argument handling in storage-resize."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import List, Sequence, Tuple

SKILL_MD = (
    Path(__file__).resolve().parents[1]
    / "system-admin"
    / "storage-resize"
    / "SKILL.md"
)
BASH = shutil.which("bash")


def extract_auto_expand_script() -> str:
    text = SKILL_MD.read_text(encoding="utf-8")
    section = text.split("### 3. 自动化脚本\n", 1)[1]
    script = section.split("```bash\n", 1)[1].split("```", 1)[0]
    if "# auto-expand-disk.sh" not in script:
        raise AssertionError("auto-expand-disk.sh block not found under '### 3. 自动化脚本'")
    return script


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _logger_snippet(tool: str) -> str:
    return (
        "#!/bin/bash\n"
        "{\n"
        f"    printf '%s' '{tool}'\n"
        '    for arg in "$@"; do\n'
        "        printf '\\037%s' \"$arg\"\n"
        "    done\n"
        "    printf '\\036'\n"
        '} >> "$STUB_LOG"\n'
    )


@unittest.skipUnless(BASH, "requires bash")
class AutoExpandDiskArgsTests(unittest.TestCase):
    def run_auto_expand(
        self,
        args: Sequence[str],
        *,
        fstype: str = "xfs",
        mountpoint: str = "/",
    ) -> Tuple[subprocess.CompletedProcess, List[List[str]]]:
        script_text = extract_auto_expand_script()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            script_path = tmp_path / "auto-expand-disk.sh"
            _write_executable(script_path, script_text)

            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            log_path = tmp_path / "calls.log"
            log_path.write_text("", encoding="utf-8")

            _write_executable(
                bin_dir / "lsblk",
                _logger_snippet("lsblk")
                + 'for arg in "$@"; do\n'
                '    if [ "$arg" = "FSTYPE" ]; then\n'
                '        printf "%s\\n" "$STUB_FSTYPE"\n'
                "        exit 0\n"
                "    fi\n"
                "done\n"
                'printf "NAME FSTYPE\\n"\n',
            )
            _write_executable(
                bin_dir / "findmnt",
                _logger_snippet("findmnt")
                + 'for arg in "$@"; do\n'
                '    if [ "$arg" = "--mountpoint" ]; then\n'
                '        printf "%s\\n" "$STUB_FSTYPE"\n'
                "        exit 0\n"
                "    fi\n"
                "done\n"
                'printf "%s\\n" "$STUB_MOUNTPOINT"\n',
            )
            for tool in ("growpart", "xfs_growfs", "resize2fs"):
                _write_executable(bin_dir / tool, _logger_snippet(tool))

            env = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "STUB_LOG": str(log_path),
                "STUB_FSTYPE": fstype,
                "STUB_MOUNTPOINT": mountpoint,
            }
            result = subprocess.run(
                [BASH, str(script_path), *args],
                env=env,
                text=True,
                capture_output=True,
                timeout=5,
            )
            raw_log = log_path.read_text(encoding="utf-8")
            calls = [rec.split("\x1f") for rec in raw_log.split("\x1e") if rec]
            return result, calls

    def test_extracted_script_passes_bash_syntax_check(self) -> None:
        script_text = extract_auto_expand_script()
        with tempfile.TemporaryDirectory() as tmp:
            script_path = Path(tmp) / "auto-expand-disk.sh"
            script_path.write_text(script_text, encoding="utf-8")
            result = subprocess.run(
                [BASH, "-n", str(script_path)],
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_script_drops_dead_new_size_third_arg(self) -> None:
        script_text = extract_auto_expand_script()
        self.assertNotIn("NEW_SIZE", script_text)
        self.assertNotIn("$3", script_text)

    def test_two_arg_bare_devices_succeed_without_third_arg(self) -> None:
        cases = (
            ("nvme0n1", "3", "xfs", "/", "/dev/nvme0n1", "/dev/nvme0n1p3"),
            ("vda", "1", "ext4", "/data", "/dev/vda", "/dev/vda1"),
            ("mmcblk0", "2", "xfs", "/mnt/sd", "/dev/mmcblk0", "/dev/mmcblk0p2"),
        )
        for device, part, fstype, mountpoint, expected_disk, expected_part in cases:
            with self.subTest(device=device, part=part, fstype=fstype):
                result, calls = self.run_auto_expand(
                    [device, part], fstype=fstype, mountpoint=mountpoint
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("unbound variable", result.stderr)
                self.assertIn(
                    ["lsblk", "-f", expected_part, "--noheadings", "--output", "FSTYPE"],
                    calls,
                )
                self.assertIn(
                    [
                        "findmnt",
                        "--list",
                        "--noheadings",
                        "--output",
                        "TARGET",
                        "--source",
                        expected_part,
                        "--types",
                        fstype,
                        "--options",
                        "rw",
                    ],
                    calls,
                )
                self.assertIn(["growpart", expected_disk, part], calls)
                if fstype == "xfs":
                    self.assertIn(["xfs_growfs", mountpoint], calls)
                else:
                    self.assertIn(["resize2fs", expected_part], calls)
                self.assertIn(["lsblk", "-f", expected_part], calls)

    def test_dev_prefixed_devices_normalize_cleanly(self) -> None:
        cases = (
            (["/dev/nvme0n1", "3"], "xfs", "/", "/dev/nvme0n1", "3", "/dev/nvme0n1p3"),
            (["/dev/vda", "1"], "ext4", "/data", "/dev/vda", "1", "/dev/vda1"),
            (["/dev/mmcblk0", "2"], "xfs", "/mnt/sd", "/dev/mmcblk0", "2", "/dev/mmcblk0p2"),
            # Legacy 3-arg invocations must also normalize /dev/ cleanly.
            (["/dev/nvme0n1", "3", "200"], "xfs", "/", "/dev/nvme0n1", "3", "/dev/nvme0n1p3"),
            (["/dev/vda", "1", "200"], "ext4", "/data", "/dev/vda", "1", "/dev/vda1"),
        )
        for args, fstype, mountpoint, expected_disk, part, expected_part in cases:
            with self.subTest(args=args):
                result, calls = self.run_auto_expand(
                    args, fstype=fstype, mountpoint=mountpoint
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                for call in calls:
                    for token in call:
                        self.assertNotIn("/dev//dev/", token)
                self.assertIn(["growpart", expected_disk, part], calls)
                self.assertIn(
                    ["lsblk", "-f", expected_part, "--noheadings", "--output", "FSTYPE"],
                    calls,
                )
                if fstype == "xfs":
                    self.assertIn(["xfs_growfs", mountpoint], calls)
                else:
                    self.assertIn(["resize2fs", expected_part], calls)

    def test_missing_arguments_fail_with_usage_before_growpart(self) -> None:
        for args in ([], ["nvme0n1"]):
            with self.subTest(args=args):
                result, calls = self.run_auto_expand(args)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("unbound variable", result.stderr)
                self.assertTrue(
                    "用法" in result.stderr or "usage" in result.stderr.lower(),
                    f"expected usage message in stderr, got: {result.stderr!r}",
                )
                self.assertEqual(calls, [])

    def test_invalid_device_or_partition_fails_before_growpart(self) -> None:
        invalid_cases = (
            ["nvme0n1", ""],
            ["nvme0n1", "0"],
            ["nvme0n1", "abc"],
            ["nvme0n1", "p3"],
            ["nvme0n1", "-1"],
            ["vda", "1a"],
            ["nvme0n1", "abc", "200"],
            ["", "1"],
            ["/dev/", "1"],
            ["/dev//nvme0n1", "3"],
            ["/dev//nvme0n1", "3", "200"],
            ["/tmp/vda", "1"],
            ["../vda", "1"],
            ["-v", "1"],
        )
        for args in invalid_cases:
            with self.subTest(args=args):
                result, calls = self.run_auto_expand(args)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("unbound variable", result.stderr)
                self.assertTrue(
                    "用法" in result.stderr or "usage" in result.stderr.lower(),
                    f"expected usage message in stderr, got: {result.stderr!r}",
                )
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
