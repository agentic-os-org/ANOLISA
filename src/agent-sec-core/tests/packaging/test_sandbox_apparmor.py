"""Check the optional Debian profile without loading policy on the host."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROFILE = ROOT / "packaging/apparmor/anolisa-linux-sandbox"


class SandboxAppArmorTests(unittest.TestCase):
    def test_stage_system_helper_profile(self) -> None:
        with tempfile.TemporaryDirectory() as stage:
            command = ["make", "stage-sandbox-apparmor", f"DESTDIR={stage}"]
            result = subprocess.run(
                [*command, "PREFIX=/usr/local"],
                cwd=ROOT,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(list(Path(stage).iterdir()))
            subprocess.run([*command, "PREFIX=/usr"], cwd=ROOT, check=True)
            profile = Path(stage) / "etc/apparmor.d/anolisa-linux-sandbox"
            self.assertEqual(profile.stat().st_mode & 0o777, 0o644)
            self.assertEqual(profile.read_bytes(), PROFILE.read_bytes())
            self.assertRegex(
                profile.read_text(),
                r"profile anolisa-linux-sandbox /usr/bin/linux-sandbox "
                r"flags=\(unconfined\)\s*\{\s*userns,\s*\}",
            )

    @unittest.skipUnless(
        shutil.which("apparmor_parser") and Path("/etc/apparmor.d/abi/4.0").exists(),
        "requires the AppArmor 4 parser and policy ABI",
    )
    def test_compile_profile(self) -> None:
        subprocess.run(["apparmor_parser", "-Q", "-T", PROFILE], check=True)
