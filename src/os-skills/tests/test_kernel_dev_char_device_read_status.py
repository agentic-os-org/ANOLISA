"""char_device make test must fail when either device read fails."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "devops/kernel-dev/examples"


@unittest.skipUnless(os.name == "posix", "POSIX shell is required")
class CharDeviceReadStatusTest(unittest.TestCase):
    def run_test_target(self, fail_cat):
        make_bin = shutil.which("make")
        if make_bin is None:
            self.skipTest("make is not available")
        makefile = EXAMPLES_DIR / "char_device" / "Makefile"
        with tempfile.TemporaryDirectory(prefix="char-device-test-") as directory:
            root = Path(directory)
            kdir = root / "kdir"
            kdir.mkdir()
            (kdir / "Makefile").write_text(
                ".PHONY: modules clean\n"
                "modules:\n\t@:\n"
                "clean:\n\t@:\n",
                encoding="utf-8",
            )
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cat_count = root / "cat_count"
            sudo = bin_dir / "sudo"
            sudo.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "cat" ]; then\n'
                f'  count=0; [ -f "{cat_count}" ] && count=$(cat "{cat_count}")\n'
                "  count=$((count + 1))\n"
                f'  printf "%s\\n" "$count" > "{cat_count}"\n'
                '  if [ "$FAIL_CAT" = "$count" ]; then exit 1; fi\n'
                "  printf 'device data\\n'\n"
                "  exit 0\n"
                'elif [ "$1" = "tee" ]; then\n'
                "  cat >/dev/null\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            sudo.chmod(0o755)
            for name in ("lsmod", "dmesg"):
                stub = bin_dir / name
                stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                stub.chmod(0o755)
            env = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "LC_ALL": "C",
                "FAIL_CAT": str(fail_cat),
            }
            result = subprocess.run(
                [
                    make_bin,
                    "-s",
                    "-f",
                    str(makefile),
                    f"KERNEL_DIR={kdir}",
                    "DEVICE_NAME=test_char_device_missing",
                    "test",
                ],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            calls = int(cat_count.read_text(encoding="utf-8"))
            return result, calls

    def test_first_read_failure_fails_make_test(self):
        result, calls = self.run_test_target(fail_cat=1)
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertEqual(calls, 1)
        self.assertIn("Read test failed", output)
        self.assertNotIn("Testing Device Write", output)

    def test_read_back_failure_fails_make_test(self):
        result, calls = self.run_test_target(fail_cat=2)
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertEqual(calls, 2)
        self.assertIn("Read back failed", output)
        self.assertNotIn("Read test failed", output)

    def test_successful_reads_keep_make_test_successful(self):
        result, calls = self.run_test_target(fail_cat=0)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertEqual(calls, 2)
        self.assertNotIn("Read test failed", output)
        self.assertNotIn("Read back failed", output)
        self.assertIn("Testing Device Write", output)


if __name__ == "__main__":
    unittest.main()
