"""setup.sh, check-env.sh and build-kernel.sh reject an unusable uname -r."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
)

INVALID_RELEASES = (
    "",
    ".",
    "..",
    "-bad",
    "a/b",
    "../escape",
    "has space",
    "6.6.0\nextra",
    "6.6.0@host",
)

VALID_RELEASES = (
    ("6.6.102-5.alnx4.x86_64", "6.6.102-5.alnx4.x86_64"),
    ("6.6.0\r", "6.6.0"),
    ("6.6.0+", "6.6.0+"),
    ("6.6.0_debug", "6.6.0_debug"),
)

# script -> (args, banner that must not appear on rejection, printed kernel prefix)
SCRIPTS = {
    "setup.sh": ((), "Step 1: System Detection", "Kernel:       "),
    "check-env.sh": ((), "System Information:", "Kernel:       "),
    "build-kernel.sh": (("status",), "Current Kernel:", "Current Kernel: "),
}


def run_script(script, release, *args):
    with tempfile.TemporaryDirectory() as tmp:
        bindir = Path(tmp) / "bin"
        bindir.mkdir()
        uname = bindir / "uname"
        uname.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "-m" ]; then echo x86_64; '
            'elif [ "$1" = "-r" ]; then printf "%s\\n" "$FAKE_RELEASE"; '
            "else echo unknown; fi\n",
            encoding="utf-8",
        )
        uname.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        env["FAKE_RELEASE"] = release
        return subprocess.run(
            ["bash", str(SCRIPTS_DIR / script), *args],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )


class KernelReleaseValidationTest(unittest.TestCase):
    def test_invalid_release_exits_before_output_or_paths(self):
        for script, (args, banner, _) in SCRIPTS.items():
            for release in INVALID_RELEASES:
                with self.subTest(script=script, release=release):
                    result = run_script(script, release, *args)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("invalid running kernel version", result.stderr)
                    self.assertNotIn(banner, result.stdout)
                    self.assertNotIn("/lib/modules/", result.stdout)
                    self.assertNotIn("/boot/config-", result.stdout)

    def test_valid_release_is_printed(self):
        for script, (args, _, prefix) in SCRIPTS.items():
            for release, expected in VALID_RELEASES:
                with self.subTest(script=script, release=release):
                    result = run_script(script, release, *args)
                    self.assertNotIn("invalid running kernel version", result.stderr)
                    self.assertIn(prefix + expected, result.stdout)


if __name__ == "__main__":
    unittest.main()
