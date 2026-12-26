import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

EXAMPLES_DIR = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "examples"
)
MODULES = ("hello_module", "param_module", "proc_module", "char_device")


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _run_make_target(module: str, target: str, dmesg_lines: list[str], tmp: Path) -> subprocess.CompletedProcess:
    fake_bin = tmp / "bin"
    fake_bin.mkdir(exist_ok=True)
    dmesg_log = tmp / "dmesg.txt"
    dmesg_log.write_text("\n".join(dmesg_lines) + "\n", encoding="utf-8")
    _write_exec(fake_bin / "dmesg", f'#!/bin/sh\ncat "{dmesg_log}"\n')
    _write_exec(fake_bin / "lsmod", f'#!/bin/sh\necho "{module} 16384 0"\n')
    fake_kdir = tmp / "kbuild"
    fake_kdir.mkdir(exist_ok=True)
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "LC_ALL": "C",
    }
    return subprocess.run(
        [
            "make",
            "-C",
            str(EXAMPLES_DIR / module),
            f"KERNEL_DIR={fake_kdir}",
            target,
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


class KernelDevExampleMakefileDmesgTests(unittest.TestCase):
    def test_status_and_log_keep_module_entries_behind_unrelated_bursts(self) -> None:
        for mod in MODULES:
            with self.subTest(module=mod), tempfile.TemporaryDirectory() as td:
                lines = [
                    f"[  10.0] {mod}: initialized cleanly",
                    f"[  11.0] {mod.upper()}: second diagnostic line",
                    *[f"[  {20 + i}.0] eth0: unrelated burst {i}" for i in range(25)],
                ]
                res_status = _run_make_target(mod, "status", lines, Path(td))
                self.assertEqual(res_status.returncode, 0, res_status.stderr)
                self.assertIn("initialized cleanly", res_status.stdout)
                self.assertIn("second diagnostic line", res_status.stdout)
                self.assertNotIn("No recent logs found", res_status.stdout)

                res_log = _run_make_target(mod, "log", lines, Path(td))
                self.assertEqual(res_log.returncode, 0, res_log.stderr)
                self.assertIn("initialized cleanly", res_log.stdout)
                self.assertNotIn("No logs found", res_log.stdout)

    def test_status_and_log_reject_prefix_and_suffix_similar_module_names(self) -> None:
        for mod in MODULES:
            with self.subTest(module=mod), tempfile.TemporaryDirectory() as td:
                noise = [
                    f"[  30.0] {mod}2: sibling suffix noise",
                    f"[  31.0] {mod}-extra: hyphenated noise",
                    f"[  32.0] {mod}_v2: underscore suffix noise",
                    f"[  33.0] other-{mod}: prefixed noise",
                ]
                res_status = _run_make_target(mod, "status", noise, Path(td))
                self.assertEqual(res_status.returncode, 0, res_status.stderr)
                self.assertIn("No recent logs found", res_status.stdout)
                self.assertNotIn("sibling suffix noise", res_status.stdout)
                self.assertNotIn("prefixed noise", res_status.stdout)

                res_log = _run_make_target(mod, "log", noise, Path(td))
                self.assertEqual(res_log.returncode, 0, res_log.stderr)
                self.assertIn("No logs found", res_log.stdout)
                self.assertNotIn("hyphenated noise", res_log.stdout)

    def test_status_caps_at_ten_and_log_caps_at_twenty_matching_lines(self) -> None:
        mod = "hello_module"
        with tempfile.TemporaryDirectory() as td:
            lines = [f"[  {i}.0] {mod}: entry-{i:02d}" for i in range(1, 26)]
            res_status = _run_make_target(mod, "status", lines, Path(td))
            self.assertEqual(res_status.returncode, 0, res_status.stderr)
            self.assertNotIn("entry-15", res_status.stdout)
            self.assertIn("entry-16", res_status.stdout)
            self.assertIn("entry-25", res_status.stdout)

            res_log = _run_make_target(mod, "log", lines, Path(td))
            self.assertEqual(res_log.returncode, 0, res_log.stderr)
            self.assertNotIn("entry-05", res_log.stdout)
            self.assertIn("entry-06", res_log.stdout)
            self.assertIn("entry-25", res_log.stdout)


if __name__ == "__main__":
    unittest.main()
